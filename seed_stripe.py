#!/usr/bin/env python3
"""Seed a Stripe TEST account with a full mock company.

Reads the Stripe secret key from `.env` (STRIPE_SECRET_KEY) and populates the
account with a realistic fake business so you can develop and test against
lifelike data: a product catalog, many customers with saved cards, active /
canceled / failed subscriptions, one-time payments, a refund, and a guaranteed
positive account balance.

Commands
--------
    uv run seed_stripe.py seed              # create 4 months of daily activity
    uv run seed_stripe.py seed-now          # create the mock company dated now
    uv run seed_stripe.py status            # summarize what's in the account
    uv run seed_stripe.py clear-all         # clear sandbox data this API can delete

Safety
------
The script refuses to run against a LIVE key (sk_live_/rk_live_). It only ever
operates in Stripe test mode. `cleanup` only touches objects tagged with this
tool's seed marker; `clear-all` removes all customers, test clocks, and active
products it can reach through Stripe's API.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import random
import sys
import time

import stripe
from dotenv import load_dotenv

import company as C

# Pre-built Stripe test payment methods (test mode only). These let us attach
# working cards to customers without handling raw PANs.
#   https://docs.stripe.com/testing#cards
PM_SUCCESS = "pm_card_visa"                 # always succeeds
PM_SUCCESS_ALT = "pm_card_mastercard"       # always succeeds (for variety)
PM_AUTH_REQUIRED = "pm_card_authenticationRequired"  # fails off-session

# Test-only funding token that drops money straight into the AVAILABLE balance,
# bypassing the usual pending period. Used to guarantee a positive balance.
#   https://docs.stripe.com/testing#available-balance
TOK_BYPASS_PENDING = "tok_bypassPending"

DAY_SECONDS = 24 * 3600
DEFAULT_DAILY_MONTHS = 4
DAYS_PER_MONTH = 30
DAILY_MIN_TX = 1
DAILY_MAX_TX = 5
DAILY_WORKERS = 6


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def log(msg=""):
    print(msg, flush=True)


def money(cents, currency=None):
    cur = (currency or C.COMPANY["currency"]).upper()
    return f"{cents / 100:,.2f} {cur}"


def configured_currencies():
    """Return configured Stripe currency codes in deterministic order."""
    raw = C.COMPANY.get("currencies") or [C.COMPANY["currency"]]
    if isinstance(raw, str):
        raw = [raw]

    currencies = []
    for cur in raw:
        cur = str(cur).strip().lower()
        if cur and cur not in currencies:
            currencies.append(cur)

    if not currencies:
        currencies.append(str(C.COMPANY["currency"]).lower())
    return currencies


def amount_for_currency(item, currency):
    """Return an item's amount for a currency, falling back to `amount`.

    company.py can optionally define `amounts = {"usd": 2900, "eur": 2700}` on
    a plan/item. If omitted, the base amount is reused for every currency.
    """
    return int(item.get("amounts", {}).get(currency, item["amount"]))


def seed_metadata(**extra):
    """Metadata stamped on every object we create."""
    md = {"seed": C.SEED_TAG, "company": C.COMPANY["name"]}
    md.update({k: str(v) for k, v in extra.items()})
    return md


def gp(obj, *keys):
    """Safely walk nested keys on a Stripe object or dict.

    Stripe's StripeObject is not a dict subclass and has no .get(), so we use
    item access (obj["k"]) and tolerate missing keys, returning None.
    """
    cur = obj
    for key in keys:
        if cur is None:
            return None
        try:
            cur = cur[key]
        except (KeyError, TypeError, IndexError):
            return None
    return cur


def is_ours(obj):
    return gp(obj, "metadata", "seed") == C.SEED_TAG


# --------------------------------------------------------------------------- #
# Bootstrap: load key, configure SDK, refuse live mode
# --------------------------------------------------------------------------- #
def init_stripe():
    load_dotenv()
    key = (
        os.environ.get("STRIPE_SECRET_KEY")
        or os.environ.get("STRIPE_API_KEY")
        or os.environ.get("SK")          # alias used in some .env setups
        or ""
    ).strip()

    if not key:
        log("ERROR: No Stripe key found.")
        log("  Add your TEST secret key to .env as:")
        log("      STRIPE_SECRET_KEY=sk_test_...")
        log("  (get it from https://dashboard.stripe.com/test/apikeys)")
        sys.exit(1)

    if key.startswith("sk_live_") or key.startswith("rk_live_"):
        log("REFUSING TO RUN: that is a LIVE key.")
        log("  This tool only seeds Stripe TEST mode. Use an sk_test_/rk_test_ key.")
        sys.exit(2)

    if not (key.startswith("sk_test_") or key.startswith("rk_test_")):
        log("REFUSING TO RUN: key does not look like a Stripe test secret key.")
        log("  Expected sk_test_ or rk_test_.")
        sys.exit(2)

    stripe.api_key = key
    # Currency overrides are optional. STRIPE_CURRENCY is kept for backwards
    # compatibility; STRIPE_CURRENCIES accepts a comma-separated list.
    env_currencies = os.environ.get("STRIPE_CURRENCIES")
    env_cur = os.environ.get("STRIPE_CURRENCY")
    if env_currencies:
        currencies = [
            cur.strip().lower() for cur in env_currencies.split(",") if cur.strip()
        ]
        if currencies:
            C.COMPANY["currency"] = currencies[0]
            C.COMPANY["currencies"] = currencies
    elif env_cur:
        C.COMPANY["currency"] = env_cur.lower()
        C.COMPANY["currencies"] = [C.COMPANY["currency"]]

    try:
        acct = stripe.Account.retrieve()
        label = gp(acct, "settings", "dashboard", "display_name") \
            or gp(acct, "business_profile", "name") \
            or acct.id
        log(f"Connected to Stripe test account: {label} ({acct.id})")
    except stripe.error.AuthenticationError:
        log("ERROR: Stripe rejected the key (authentication failed).")
        sys.exit(2)
    except Exception as e:  # noqa: BLE001 - surface anything else clearly
        log(f"ERROR talking to Stripe: {e}")
        sys.exit(2)


# --------------------------------------------------------------------------- #
# Catalog: products + prices (idempotent via price lookup_key)
# --------------------------------------------------------------------------- #
def _lookup_key(item_key, interval=None, currency=None):
    suffix = interval if interval else "once"
    if currency:
        return f"{C.SEED_TAG}_{item_key}_{currency}_{suffix}"
    return f"{C.SEED_TAG}_{item_key}_{suffix}"


def ensure_price(item, recurring_interval=None, currency=None):
    """Return a Price for `item`, creating Product+Price if needed.

    Idempotent: identified by a deterministic price lookup_key, so re-running
    reuses the existing catalog instead of duplicating it.
    """
    currency = (currency or C.COMPANY["currency"]).lower()
    amount = amount_for_currency(item, currency)
    lk = _lookup_key(item["key"], recurring_interval, currency)
    existing = stripe.Price.list(lookup_keys=[lk], expand=["data.product"], limit=1)
    if existing.data:
        return existing.data[0]

    product = stripe.Product.create(
        name=item["name"],
        description=item.get("description"),
        metadata=seed_metadata(item_key=item["key"], currency=currency),
    )
    price_args = dict(
        product=product.id,
        unit_amount=amount,
        currency=currency,
        lookup_key=lk,
        metadata=seed_metadata(item_key=item["key"], currency=currency),
    )
    if recurring_interval:
        price_args["recurring"] = {"interval": recurring_interval}
    price = stripe.Price.create(**price_args)
    kind = f"{recurring_interval}ly" if recurring_interval else "one-time"
    log(f"  + catalog: {item['name']} ({money(amount, currency)}, {kind})")
    return price


def ensure_catalog():
    log("\nBuilding product catalog...")
    plan_prices = {}
    item_prices = {}
    for currency in configured_currencies():
        plan_prices[currency] = {}
        item_prices[currency] = {}
        for plan in C.PLANS:
            plan_prices[currency][plan["key"]] = ensure_price(
                plan, plan["interval"], currency)
        for item in C.ONE_TIME_ITEMS:
            item_prices[currency][item["key"]] = ensure_price(item, None, currency)
    return plan_prices, item_prices


# --------------------------------------------------------------------------- #
# Customers + payment methods (idempotent by email)
# --------------------------------------------------------------------------- #
def find_customer(email):
    res = stripe.Customer.list(email=email, limit=100)
    for cust in res.auto_paging_iter():
        if is_ours(cust):
            return cust
    return None


def ensure_customer(spec, index=0):
    """Create (or fetch) a customer and ensure a WORKING default card.

    The default card always succeeds, so it can be reused for one-time orders.
    Subscriptions that should fail get their own failing card (see cmd_seed).
    """
    cust = find_customer(spec["email"])
    if cust is None:
        cust = stripe.Customer.create(
            name=spec["name"],
            email=spec["email"],
            description=f"{spec['company']} — seeded mock customer",
            metadata=seed_metadata(
                company_name=spec["company"], currency=spec["currency"]),
        )

    # Attach a default payment method if the customer doesn't have one yet.
    if not gp(cust, "invoice_settings", "default_payment_method"):
        token = PM_SUCCESS_ALT if index % 3 == 0 else PM_SUCCESS  # a little variety
        pm = stripe.PaymentMethod.attach(token, customer=cust.id)
        stripe.Customer.modify(
            cust.id, invoice_settings={"default_payment_method": pm.id}
        )
        cust = stripe.Customer.retrieve(cust.id)
    return cust


def default_pm_id(cust):
    return gp(cust, "invoice_settings", "default_payment_method")


def assign_customer_currencies(roster):
    """Return customer specs with a deterministic currency assigned."""
    currencies = configured_currencies()
    out = []
    for index, spec in enumerate(roster):
        currency = str(spec.get("currency") or currencies[index % len(currencies)])
        out.append({**spec, "currency": currency.lower()})
    return out


# --------------------------------------------------------------------------- #
# Subscriptions
# --------------------------------------------------------------------------- #
def customer_has_sub_for_price(cust_id, price_id):
    """True if the customer already has ANY subscription (any status, including
    canceled) for this price. We only ever want one per customer+price, so this
    keeps re-runs from stacking duplicates."""
    subs = stripe.Subscription.list(customer=cust_id, status="all", limit=100)
    for s in subs.auto_paging_iter():
        for it in s["items"]["data"]:
            if it["price"]["id"] == price_id:
                return True
    return False


def create_subscription(cust, price, spec):
    if customer_has_sub_for_price(cust.id, price.id):
        log(f"    = subscription already exists for {spec['email']}, skipping")
        return None

    # "failed" subscriptions are billed to a separate auth-required card so the
    # invoice fails while the customer's default card stays usable for orders.
    # Done here (after the skip check) so re-runs don't pile up payment methods.
    if spec["sub_status"] == "failed":
        sub_pm = stripe.PaymentMethod.attach(PM_AUTH_REQUIRED, customer=cust.id).id
    else:
        sub_pm = default_pm_id(cust)

    sub = stripe.Subscription.create(
        customer=cust.id,
        items=[{"price": price.id}],
        default_payment_method=sub_pm,
        payment_settings={"payment_method_types": ["card"]},
        metadata=seed_metadata(
            plan=spec["plan"], intent=spec["sub_status"], currency=spec["currency"]),
    )

    if spec["sub_status"] == "canceled":
        sub = stripe.Subscription.cancel(sub.id)
        log(f"    ~ {spec['email']}: {spec['plan']} subscription created then "
            f"canceled (status={sub.status})")
    else:
        log(f"    + {spec['email']}: {spec['plan']} subscription (status={sub.status})")
    return sub


# --------------------------------------------------------------------------- #
# One-time payments + refunds
# --------------------------------------------------------------------------- #
def customer_has_order(cust_id, *order_keys):
    order_keys = set(order_keys)
    charges = stripe.Charge.list(customer=cust_id, limit=100)
    for ch in charges.auto_paging_iter():
        if gp(ch, "metadata", "order_key") in order_keys:
            return ch
    return None


def create_one_time_payment(cust, item, spec):
    currency = spec["currency"]
    amount = amount_for_currency(item, currency)
    order_key = f"{spec['email']}:{item['key']}:{currency}"
    existing = customer_has_order(cust.id, order_key)
    if existing:
        log(f"    = order {item['key']} already charged for {spec['email']} "
            f"in {currency.upper()}, skipping")
        return existing, None

    try:
        pi = stripe.PaymentIntent.create(
            amount=amount,
            currency=currency,
            customer=cust.id,
            payment_method=default_pm_id(cust),
            payment_method_types=["card"],
            off_session=True,
            confirm=True,
            description=f"{item['name']} — {spec['company']}",
            metadata=seed_metadata(
                order_key=order_key, item_key=item["key"], currency=currency),
        )
    except stripe.error.CardError as e:
        log(f"    ! card error charging {spec['email']} for {item['key']}: {e.user_message}")
        return None, None

    log(f"    + {spec['email']}: paid {money(amount, currency)} for {item['name']} "
        f"({pi.status})")

    refund = None
    if spec.get("refund") == item["key"] and pi.status == "succeeded":
        refund = stripe.Refund.create(
            payment_intent=pi.id,
            metadata=seed_metadata(
                order_key=order_key, reason="seed-demo-refund", currency=currency),
        )
        log(f"      ↩ refunded {money(amount, currency)} ({refund.status})")
    return pi, refund


def cmd_webhook_test(args):
    init_stripe()
    currency = (args.currency or configured_currencies()[0]).lower()
    items_by_key = {it["key"]: it for it in C.ONE_TIME_ITEMS}
    item = items_by_key.get(args.item)
    if item is None:
        valid = ", ".join(sorted(items_by_key))
        raise SystemExit(f"Unknown item '{args.item}'. Choose one of: {valid}")

    amount = args.amount if args.amount is not None else amount_for_currency(item, currency)
    if amount < 1:
        raise SystemExit("--amount must be in the smallest currency unit and >= 1")

    spec = {
        "name": "Webhook Test Customer",
        "email": args.email,
        "company": "Webhook Test",
        "currency": currency,
    }
    cust = ensure_customer(spec, 0)
    order_key = f"webhook-test:{int(time.time())}:{item['key']}:{currency}:{amount}"
    metadata = seed_metadata(
        order_key=order_key,
        item_key=item["key"],
        currency=currency,
        purpose="webhook-test",
    )

    pi = stripe.PaymentIntent.create(
        amount=amount,
        currency=currency,
        customer=cust.id,
        payment_method=default_pm_id(cust),
        payment_method_types=["card"],
        off_session=True,
        confirm=True,
        description=f"Webhook test: {item['name']}",
        metadata=metadata,
    )

    log("\nCreated one webhook test payment.")
    log(f"  payment_intent : {pi.id}")
    log(f"  customer       : {cust.id}")
    log(f"  amount         : {money(amount, currency)}")
    log(f"  status         : {pi.status}")
    log("Expected events include payment_intent.succeeded and charge.succeeded.")


# --------------------------------------------------------------------------- #
# Balance top-up (guarantee positive available balance)
# --------------------------------------------------------------------------- #
def available_balance(currency):
    bal = stripe.Balance.retrieve()
    total = 0
    for entry in bal.available:
        if entry.currency == currency:
            total += entry.amount
    return total


def ensure_positive_balance(target_cents, currency=None):
    cur = currency or C.COMPANY["currency"]
    current = available_balance(cur)
    log(f"\nAvailable balance is {money(current, cur)} "
        f"(target at least {money(target_cents, cur)}).")
    if current >= target_cents:
        log("  = balance already above target, no top-up needed.")
        return current

    # Charges net ~minus fees into the balance, so add a small buffer.
    need = int((target_cents - current) * 1.05) + 100
    stripe.Charge.create(
        amount=need,
        currency=cur,
        source=TOK_BYPASS_PENDING,
        description="Seed: available-balance top-up",
        metadata=seed_metadata(purpose="balance-topup"),
    )
    new_balance = available_balance(cur)
    log(f"  + topped up; available balance is now {money(new_balance, cur)}.")
    return new_balance


def add_available_balance(amount, currency=None):
    cur = (currency or C.COMPANY["currency"]).lower()
    if amount < 1:
        raise SystemExit("--amount must be in the smallest currency unit and >= 1")

    current = available_balance(cur)
    log(f"\nAvailable balance is {money(current, cur)}.")
    stripe.Charge.create(
        amount=amount,
        currency=cur,
        source=TOK_BYPASS_PENDING,
        description="Seed: available-balance top-up",
        metadata=seed_metadata(purpose="balance-topup", currency=cur),
    )
    new_balance = available_balance(cur)
    log(f"  + added {money(amount, cur)}; available balance is now {money(new_balance, cur)}.")
    return new_balance


def cmd_balance_topup(args):
    init_stripe()
    currency = (args.currency or configured_currencies()[0]).lower()
    if args.amount is not None:
        add_available_balance(args.amount, currency)
    else:
        ensure_positive_balance(args.target, currency)


# --------------------------------------------------------------------------- #
# Extra generated customers (optional, for scale testing)
# --------------------------------------------------------------------------- #
_FIRST = ["Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Quinn",
          "Avery", "Parker", "Reese", "Skyler", "Drew", "Cameron", "Hayden"]
_LAST = ["Nguyen", "Silva", "Kovac", "Haddad", "Okoro", "Andersson", "Rios",
         "Tan", "Petrov", "Singh", "Murphy", "Bauer", "Costa", "Walsh"]
_PLAN_KEYS = ["starter", "pro", "scale", "enterprise"]


def generate_customers(n):
    """Deterministically generate N extra customer specs (stable across runs)."""
    rng = random.Random(42)  # fixed seed => same emails => idempotent
    out = []
    for i in range(n):
        first = rng.choice(_FIRST)
        last = rng.choice(_LAST)
        slug = f"{first}.{last}.{i}".lower()
        plan = rng.choice(_PLAN_KEYS)
        status = rng.choices(
            ["active", "canceled", "failed"], weights=[80, 12, 8]
        )[0]
        orders = []
        if rng.random() < 0.4:
            orders.append(rng.choice([it["key"] for it in C.ONE_TIME_ITEMS]))
        out.append({
            "name": f"{first} {last}",
            "email": f"{slug}@generated.test",
            "company": f"{last} {rng.choice(['Inc', 'LLC', 'Group', 'Labs'])}",
            "plan": plan,
            "sub_status": status,
            "orders": orders,
            "refund": None,
        })
    return out


# --------------------------------------------------------------------------- #
# Command: seed
# --------------------------------------------------------------------------- #
def cmd_seed(args):
    init_stripe()
    currencies = configured_currencies()
    log(f"\nSeeding mock company: {C.COMPANY['name']} "
        f"(currencies {', '.join(cur.upper() for cur in currencies)})")

    # Builds Products + Prices for both plans and one-time items (the latter
    # show up in the catalog; charges reference the item amounts directly).
    plan_prices, _item_prices = ensure_catalog()

    roster = list(C.CUSTOMERS)
    if args.customers:
        roster += generate_customers(args.customers)
    roster = assign_customer_currencies(roster)
    log(f"\nSeeding {len(roster)} customers...")

    items_by_key = {it["key"]: it for it in C.ONE_TIME_ITEMS}
    created = {"customers": 0, "subs": 0, "payments": 0, "refunds": 0, "errors": 0}
    for index, spec in enumerate(roster):
        try:
            # Every customer gets a working default card (used for one-time orders
            # and for normal subscriptions).
            cust = ensure_customer(spec, index)
            created["customers"] += 1

            if spec.get("plan"):
                sub = create_subscription(
                    cust, plan_prices[spec["currency"]][spec["plan"]], spec)
                if sub:
                    created["subs"] += 1

            for item_key in spec.get("orders", []):
                pi, refund = create_one_time_payment(cust, items_by_key[item_key], spec)
                if pi:
                    created["payments"] += 1
                if refund:
                    created["refunds"] += 1
        except stripe.error.StripeError as e:
            created["errors"] += 1
            log(f"    ! Stripe error for {spec.get('email')}: {e}")
        except Exception as e:  # noqa: BLE001
            created["errors"] += 1
            log(f"    ! Unexpected error for {spec.get('email')}: {e}")

    for currency in currencies:
        ensure_positive_balance(C.MIN_AVAILABLE_BALANCE, currency)

    log("\nDone seeding.")
    log(f"  customers touched : {created['customers']}")
    log(f"  subscriptions     : {created['subs']}")
    log(f"  one-time payments : {created['payments']}")
    log(f"  refunds           : {created['refunds']}")
    if created["errors"]:
        log(f"  errors            : {created['errors']} (see lines above)")
    log("\nOpen the dashboard: https://dashboard.stripe.com/test/dashboard")


# --------------------------------------------------------------------------- #
# Historical seeding via Stripe Test Clocks
#
# A charge's `created` timestamp is set server-side and cannot be backdated.
# Test Clocks are Stripe's supported way to get genuinely past-dated data: we
# anchor a clock N months in the past, create customers on it, then advance it
# forward month by month — each advance generates that period's invoices/charges
# stamped at the (past) clock time. Customers are BOUND to the clock and are
# removed if the clock is deleted.
#   https://docs.stripe.com/billing/testing/test-clocks
# --------------------------------------------------------------------------- #
STEP_DAYS = 31      # > a calendar month, so each advance always crosses one renewal
MAX_PER_CLOCK = 3   # Stripe's hard limit of customers per test clock


def now_ts():
    return int(time.time())


def fmt_date(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def delete_test_clocks(seed_only=True):
    """Delete test clocks, optionally limited to clocks this tool created."""
    deleted = 0
    for clk in stripe.test_helpers.TestClock.list(limit=100).auto_paging_iter():
        if not seed_only or (gp(clk, "name") or "") == C.SEED_TAG:
            stripe.test_helpers.TestClock.delete(clk.id)
            deleted += 1
    return deleted


def delete_history_clocks():
    """Delete the test clock(s) this tool created (cascades their customers)."""
    return delete_test_clocks(seed_only=True)


def clear_deletable_data(seed_only=True):
    """Delete data Stripe allows this script to remove through the API.

    Stripe does not expose an API for deleting historical charges,
    PaymentIntents, or balance transactions. Deleting test clocks removes the
    resources attached to those clocks; instant-mode payment rows may remain in
    the Dashboard until you use Stripe's "Delete all test data" control.
    """
    stats = {"clocks": 0, "customers": 0, "products": 0}

    stats["clocks"] = delete_test_clocks(seed_only=seed_only)

    for c in list(stripe.Customer.list(limit=100).auto_paging_iter()):
        if gp(c, "test_clock"):
            continue
        if seed_only and not is_ours(c):
            continue
        stripe.Customer.delete(c.id)  # also cancels their subscriptions
        stats["customers"] += 1

    for p in list(stripe.Product.list(limit=100, active=True).auto_paging_iter()):
        if seed_only and not is_ours(p):
            continue
        for pr in stripe.Price.list(product=p.id, limit=100).auto_paging_iter():
            if pr.active:
                stripe.Price.modify(pr.id, active=False)
        stripe.Product.modify(p.id, active=False)
        stats["products"] += 1

    return stats


def iter_seeded_customers():
    """Yield every seeded customer — both instant-mode and clock-bound.

    Test-clock customers are excluded from a normal Customer.list, so we also
    walk each of our test clocks explicitly.
    """
    seen = set()
    for c in stripe.Customer.list(limit=100).auto_paging_iter():
        if is_ours(c) and c.id not in seen:
            seen.add(c.id)
            yield c
    for clk in stripe.test_helpers.TestClock.list(limit=100).auto_paging_iter():
        if (gp(clk, "name") or "") == C.SEED_TAG:
            for c in stripe.Customer.list(
                    test_clock=clk.id, limit=100).auto_paging_iter():
                if c.id not in seen:
                    seen.add(c.id)
                    yield c


def advance_clock(clock_id, to_ts):
    """Advance a test clock and block until it has finished processing."""
    stripe.test_helpers.TestClock.advance(clock_id, frozen_time=to_ts)
    for _ in range(90):
        clk = stripe.test_helpers.TestClock.retrieve(clock_id)
        if clk.status == "ready":
            return clk
        if clk.status == "internal_failure":
            raise RuntimeError("test clock advance failed (internal_failure)")
        time.sleep(2)
    raise RuntimeError("timed out waiting for the test clock to advance")


def history_schedule(roster, months):
    """Assign each customer a join month (and churn month for churned ones).

    Honors explicit `join_month` / `churn_month` on a spec if present, otherwise
    spreads signups evenly across the window so MRR grows over time.
    """
    n = max(len(roster), 1)
    out = []
    for i, spec in enumerate(roster):
        join = spec.get("join_month")
        if join is None:
            join = min(int(i * months / n), months - 1) if months > 0 else 0
        churn = spec.get("churn_month")
        if churn is None and spec.get("sub_status") == "canceled":
            churn = min(join + 2, months)  # churns ~2 months after joining
        out.append({**spec, "join_month": join, "churn_month": churn})
    return out


def create_clocked_customer(spec, clock_id, alt_card):
    cust = stripe.Customer.create(
        name=spec["name"],
        email=spec["email"],
        description=f"{spec['company']} — seeded mock customer",
        test_clock=clock_id,
        metadata=seed_metadata(company_name=spec["company"], currency=spec["currency"]),
    )
    token = PM_SUCCESS_ALT if alt_card else PM_SUCCESS
    pm = stripe.PaymentMethod.attach(token, customer=cust.id)
    stripe.Customer.modify(
        cust.id, invoice_settings={"default_payment_method": pm.id})
    return stripe.Customer.retrieve(cust.id)


def create_clocked_subscription(cust, price, spec):
    if spec["sub_status"] == "failed":
        sub_pm = stripe.PaymentMethod.attach(PM_AUTH_REQUIRED, customer=cust.id).id
    else:
        sub_pm = default_pm_id(cust)
    return stripe.Subscription.create(
        customer=cust.id,
        items=[{"price": price.id}],
        default_payment_method=sub_pm,
        payment_settings={"payment_method_types": ["card"]},
        metadata=seed_metadata(
            plan=spec["plan"], intent=spec["sub_status"], currency=spec["currency"]),
    )


def create_clocked_payment(cust, item, spec):
    currency = spec["currency"]
    amount = amount_for_currency(item, currency)
    pi = stripe.PaymentIntent.create(
        amount=amount,
        currency=currency,
        customer=cust.id,
        payment_method=default_pm_id(cust),
        payment_method_types=["card"],
        off_session=True,
        confirm=True,
        description=f"{item['name']} — {spec['company']}",
        metadata=seed_metadata(order_key=f"{spec['email']}:{item['key']}:{currency}",
                               item_key=item["key"], currency=currency),
    )
    refund = None
    if spec.get("refund") == item["key"] and pi.status == "succeeded":
        refund = stripe.Refund.create(
            payment_intent=pi.id,
            metadata=seed_metadata(
                order_key=f"{spec['email']}:{item['key']}:{currency}",
                reason="seed-demo-refund",
                currency=currency))
    return pi, refund


def daily_transaction_counts(days, min_tx=DAILY_MIN_TX, max_tx=DAILY_MAX_TX):
    rng = random.Random(42)
    return [rng.randint(min_tx, max_tx) for _ in range(days)]


def daily_customer_spec(day_index, currency):
    return {
        "name": f"Daily Buyer {day_index + 1:03d}",
        "email": f"daily-buyer-{day_index + 1:03d}@northwind-cloud.test",
        "company": f"Daily Account {day_index + 1:03d}",
        "currency": currency,
    }


def create_clocked_invoice_payment(cust, item, spec, day_index, tx_index):
    currency = spec["currency"]
    amount = amount_for_currency(item, currency)
    order_key = f"daily:{day_index}:{tx_index}:{spec['email']}:{item['key']}:{currency}"
    metadata = seed_metadata(
        order_key=order_key,
        item_key=item["key"],
        currency=currency,
        day_index=day_index,
        tx_index=tx_index,
    )

    stripe.InvoiceItem.create(
        customer=cust.id,
        amount=amount,
        currency=currency,
        description=f"{item['name']} - {spec['company']}",
        metadata=metadata,
    )
    invoice = stripe.Invoice.create(
        customer=cust.id,
        collection_method="charge_automatically",
        auto_advance=False,
        metadata=metadata,
    )
    invoice = stripe.Invoice.finalize_invoice(invoice.id)
    if gp(invoice, "paid") is not True and gp(invoice, "status") != "paid":
        invoice = stripe.Invoice.pay(invoice.id)
    return invoice


def create_daily_activity_day(day_index, count, clock_time, currencies, items):
    clock_id = stripe.test_helpers.TestClock.create(
        frozen_time=clock_time, name=C.SEED_TAG).id
    base_spec = daily_customer_spec(
        day_index, currencies[day_index % len(currencies)])
    cust = create_clocked_customer(
        base_spec, clock_id, day_index % 3 == 0)

    for tx_index in range(count):
        spec = {
            **base_spec,
            "currency": currencies[(day_index + tx_index) % len(currencies)],
        }
        item = items[(day_index + tx_index) % len(items)]
        create_clocked_invoice_payment(cust, item, spec, day_index, tx_index)

    return day_index, count, fmt_date(clock_time)


def cmd_daily(args):
    init_stripe()
    currencies = configured_currencies()
    days = max(1, args.months * DAYS_PER_MONTH)
    min_tx = max(1, args.min_tx)
    max_tx = max(min_tx, args.max_tx)

    log(f"\nRebuilding daily sandbox data for {C.COMPANY['name']}")
    log(f"  window     : {args.months} months ({days} days)")
    log(f"  volume     : {min_tx}-{max_tx} transactions/day")
    log(f"  currencies : {', '.join(cur.upper() for cur in currencies)}")

    log("\nClearing previous seeded data first...")
    stats = clear_deletable_data(seed_only=True)
    log(f"  deleted {stats['clocks']} seeded test clock(s)")
    log(f"  deleted {stats['customers']} seeded instant customer(s)")
    log(f"  archived {stats['products']} seeded active product(s)")

    items = list(C.ONE_TIME_ITEMS)
    schedule = daily_transaction_counts(days, min_tx, max_tx)
    t0 = now_ts() - (days - 1) * DAY_SECONDS
    log(f"\nGenerating payments from {fmt_date(t0)} to "
        f"{fmt_date(t0 + (days - 1) * DAY_SECONDS)}...")

    total = 0
    workers = min(DAILY_WORKERS, days)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                create_daily_activity_day,
                day_index,
                count,
                t0 + day_index * DAY_SECONDS,
                currencies,
                items,
            )
            for day_index, count in enumerate(schedule)
        ]
        for future in as_completed(futures):
            _day_index, count, date = future.result()
            total += count
            log(f"  [{date}] {count} transaction(s)")

    log("\nDone building daily activity.")
    log(f"  days         : {days}")
    log(f"  transactions : {total}")
    log(f"  per day      : min={min(schedule)}, max={max(schedule)}")
    log("Dashboard: https://dashboard.stripe.com/test/test-clocks")


def cmd_history(args):
    init_stripe()
    currencies = configured_currencies()
    months = args.months
    log(f"\nBuilding a {months}-month HISTORICAL mock company: {C.COMPANY['name']} "
        f"(currencies {', '.join(cur.upper() for cur in currencies)})")

    plan_prices, _ = ensure_catalog()
    items_by_key = {it["key"]: it for it in C.ONE_TIME_ITEMS}

    log("\nRemoving any previous history clocks for a clean rebuild...")
    n_clocks = delete_history_clocks()
    log(f"  removed {n_clocks} prior history clock(s) "
        f"(instant-mode `seed` customers are left untouched)")

    roster = list(C.CUSTOMERS)
    if args.customers:
        roster += generate_customers(args.customers)
    roster = history_schedule(assign_customer_currencies(roster), months)

    # Stripe caps a test clock at 3 customers, so we shard the roster across
    # several clocks and advance them all in lockstep.
    t0 = now_ts() - months * STEP_DAYS * 24 * 3600
    n_clocks = (len(roster) + MAX_PER_CLOCK - 1) // MAX_PER_CLOCK
    clock_ids = []
    for _ in range(n_clocks):
        clock_ids.append(
            stripe.test_helpers.TestClock.create(frozen_time=t0, name=C.SEED_TAG).id)
    for i, spec in enumerate(roster):
        spec["_clock_id"] = clock_ids[i // MAX_PER_CLOCK]
    log(f"\nCreated {n_clocks} test clock(s) anchored at {fmt_date(t0)}")
    log(f"Simulating {len(roster)} customers across {months} months...\n")

    customers = {}
    stats = {"customers": 0, "subs": 0, "payments": 0, "refunds": 0,
             "canceled": 0, "errors": 0}

    for step in range(months + 1):
        clock_time = t0 + step * STEP_DAYS * 24 * 3600

        for spec in [s for s in roster if s["join_month"] == step]:
            try:
                cust = create_clocked_customer(
                    spec, spec["_clock_id"], len(customers) % 3 == 0)
                customers[spec["email"]] = cust
                stats["customers"] += 1
                tag = spec.get("plan") or "one-time only"
                if spec.get("plan"):
                    create_clocked_subscription(
                        cust, plan_prices[spec["currency"]][spec["plan"]], spec)
                    stats["subs"] += 1
                for ik in spec.get("orders", []):
                    pi, refund = create_clocked_payment(cust, items_by_key[ik], spec)
                    if pi:
                        stats["payments"] += 1
                    if refund:
                        stats["refunds"] += 1
                log(f"  [{fmt_date(clock_time)}] + {spec['email']} joined ({tag})")
            except stripe.error.StripeError as e:
                stats["errors"] += 1
                log(f"    ! Stripe error for {spec.get('email')}: {e}")

        for spec in [s for s in roster if s.get("churn_month") == step]:
            cust = customers.get(spec["email"])
            if not cust:
                continue
            try:
                for s in stripe.Subscription.list(
                        customer=cust.id, status="active", limit=10).auto_paging_iter():
                    stripe.Subscription.cancel(s.id)
                    stats["canceled"] += 1
                    log(f"  [{fmt_date(clock_time)}] ~ {spec['email']} churned")
            except stripe.error.StripeError as e:
                stats["errors"] += 1
                log(f"    ! cancel error for {spec.get('email')}: {e}")

        if step < months:
            nxt = t0 + (step + 1) * STEP_DAYS * 24 * 3600
            for cid in clock_ids:               # sequential: avoids concurrent-advance cap
                advance_clock(cid, nxt)
            log(f"  ...advanced clocks to {fmt_date(nxt)}, generating invoices")

    # Bring the clocks up to real "now" so active subscriptions look current.
    final = now_ts()
    for cid in clock_ids:
        clk = stripe.test_helpers.TestClock.retrieve(cid)
        if final - clk.frozen_time > 60:
            advance_clock(cid, final)
    log(f"  ...advanced clocks to today ({fmt_date(final)})")

    for currency in currencies:
        ensure_positive_balance(C.MIN_AVAILABLE_BALANCE, currency)

    log("\nDone building history.")
    log(f"  customers          : {stats['customers']}")
    log(f"  subscriptions      : {stats['subs']}")
    log(f"  churned (canceled) : {stats['canceled']}")
    log(f"  one-time payments  : {stats['payments']}")
    log(f"  refunds            : {stats['refunds']}")
    if stats["errors"]:
        log(f"  errors             : {stats['errors']} (see lines above)")
    log("\nThese customers are bound to a test clock (visible in the dashboard). "
        "Run `cleanup` or `history` again to rebuild.")
    log("Dashboard: https://dashboard.stripe.com/test/dashboard")


# --------------------------------------------------------------------------- #
# Command: status
# --------------------------------------------------------------------------- #
def cmd_status(args):
    init_stripe()
    currencies = configured_currencies()

    customers = list(iter_seeded_customers())
    n_clocked = sum(1 for c in customers if gp(c, "test_clock"))

    sub_counts = {}
    mrr_by_currency = {}
    for c in customers:
        subs = stripe.Subscription.list(customer=c.id, status="all", limit=100)
        for s in subs.auto_paging_iter():
            if not is_ours(s):
                continue
            sub_counts[s.status] = sub_counts.get(s.status, 0) + 1
            if s.status in ("active", "trialing"):
                for it in s["items"]["data"]:
                    price = it["price"]
                    currency = price["currency"]
                    amt = price["unit_amount"] * it["quantity"]
                    interval = price["recurring"]["interval"]
                    mrr_by_currency[currency] = mrr_by_currency.get(currency, 0)
                    mrr_by_currency[currency] += amt / 12 if interval == "year" else amt

    products = [p for p in stripe.Product.list(limit=100, active=True).auto_paging_iter()
                if is_ours(p)]

    log("\n=== Seeded account status ===")
    log(f"Company           : {C.COMPANY['name']}")
    log(f"Currencies        : {', '.join(cur.upper() for cur in currencies)}")
    log(f"Seeded customers  : {len(customers)} "
        f"({n_clocked} on test clocks, {len(customers) - n_clocked} instant)")
    log(f"Seeded products   : {len(products)}")
    if sub_counts:
        log("Subscriptions     :")
        for status, n in sorted(sub_counts.items()):
            log(f"    {status:<18} {n}")

    bal = stripe.Balance.retrieve()
    currencies_seen = set(currencies)
    currencies_seen.update(mrr_by_currency.keys())

    log("Estimated MRR     :")
    for cur in sorted(currencies_seen):
        log(f"    {money(int(mrr_by_currency.get(cur, 0)), cur)}")

    log("Available balance :")
    for cur in sorted(currencies_seen):
        log(f"    {money(available_balance(cur), cur)}")

    pending_by_currency = {}
    for entry in bal.pending:
        pending_by_currency[entry.currency] = pending_by_currency.get(
            entry.currency, 0)
        pending_by_currency[entry.currency] += entry.amount

    log("Pending balance   :")
    for cur in sorted(currencies_seen):
        log(f"    {money(pending_by_currency.get(cur, 0), cur)}")


# --------------------------------------------------------------------------- #
# Command: cleanup
# --------------------------------------------------------------------------- #
def cmd_cleanup(args):
    init_stripe()
    if not args.yes:
        log("This will DELETE every customer this tool created (and cancel their "
            "subscriptions) and archive the seeded products.")
        log("Re-run with --yes to confirm:  uv run seed_stripe.py cleanup --yes")
        return

    log("\nCleaning up seeded data...")
    stats = clear_deletable_data(seed_only=True)
    log(f"  deleted {stats['clocks']} test clock(s) (their customers removed too)")
    log(f"  deleted {stats['customers']} customers (subscriptions canceled with them)")
    log(f"  archived {stats['products']} products (and deactivated their prices)")
    log("\nNote: balance added via test top-ups cannot be removed via API; it is "
        "harmless test-mode money. Use the dashboard to fully reset test data if "
        "you need a blank slate.")


def cmd_clear_all(args):
    init_stripe()
    log("\nClearing sandbox data this script can delete through Stripe's API...")
    stats = clear_deletable_data(seed_only=False)
    log(f"  deleted {stats['clocks']} test clock(s)")
    log(f"  deleted {stats['customers']} customer(s)")
    log(f"  archived {stats['products']} active product(s)")
    log("\nStripe does not expose an API to delete historical charges, "
        "PaymentIntents, balance transactions, or top-ups. For a completely "
        "blank Payments ledger, use Dashboard -> Developers -> Delete all test data.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main():
    parser = argparse.ArgumentParser(
        description="Seed a Stripe TEST account with a mock company.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser(
        "seed",
        help="rebuild 4 months of daily test-clock activity")
    p_seed.add_argument("--months", type=int, default=DEFAULT_DAILY_MONTHS,
                        help=f"months of daily activity (default {DEFAULT_DAILY_MONTHS})")
    p_seed.add_argument("--min-tx", type=int, default=DAILY_MIN_TX,
                        help=f"minimum transactions per day (default {DAILY_MIN_TX})")
    p_seed.add_argument("--max-tx", type=int, default=DAILY_MAX_TX,
                        help=f"maximum transactions per day (default {DAILY_MAX_TX})")
    p_seed.set_defaults(func=cmd_daily)

    p_seed_now = sub.add_parser(
        "seed-now", help="create / refresh the mock company dated now")
    p_seed_now.add_argument("--customers", type=int, default=0,
                            help="append N extra generated customers (default 0)")
    p_seed_now.set_defaults(func=cmd_seed)

    p_webhook = sub.add_parser(
        "webhook-test",
        help="create exactly one instant payment for webhook testing")
    p_webhook.add_argument("--item", default="storage_pack",
                           help="one-time item key to charge (default storage_pack)")
    p_webhook.add_argument("--currency", default=None,
                           help="currency to charge (default first configured currency)")
    p_webhook.add_argument("--amount", type=int, default=None,
                           help="override amount in smallest currency unit")
    p_webhook.add_argument("--email", default="webhook-test@northwind-cloud.test",
                           help="customer email to reuse/create")
    p_webhook.set_defaults(func=cmd_webhook_test)

    p_balance = sub.add_parser(
        "balance-topup",
        help="add or guarantee available balance using Stripe test funding")
    p_balance.add_argument("--currency", default=None,
                           help="currency to top up (default first configured currency)")
    p_balance.add_argument("--amount", type=int, default=None,
                           help="amount to add in smallest currency unit")
    p_balance.add_argument("--target", type=int, default=C.MIN_AVAILABLE_BALANCE,
                           help="minimum available balance if --amount is omitted")
    p_balance.set_defaults(func=cmd_balance_topup)

    p_hist = sub.add_parser(
        "history",
        help="rebuild the company with N months of PAST-dated history (test clock)")
    p_hist.add_argument("--months", type=int, default=6,
                        help="months of history to generate (default 6)")
    p_hist.add_argument("--customers", type=int, default=0,
                        help="append N extra generated customers (default 0)")
    p_hist.set_defaults(func=cmd_history)

    p_status = sub.add_parser("status", help="summarize seeded data + balance")
    p_status.set_defaults(func=cmd_status)

    p_cleanup = sub.add_parser("cleanup", help="delete everything this tool created")
    p_cleanup.add_argument("--yes", action="store_true", help="confirm deletion")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_clear = sub.add_parser(
        "clear-all",
        help="clear all customers/test clocks/products deletable through the API")
    p_clear.set_defaults(func=cmd_clear_all)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
