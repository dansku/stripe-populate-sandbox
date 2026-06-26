# Stripe test-account seeder

Populates a **Stripe test account** with a full mock company so you have
lifelike data to develop and test your app against — a multi-currency product
catalog, many customers with saved cards, active / canceled / failed
subscriptions, one-time payments, a refund, and a **guaranteed positive account
balance**.

The mock company ("Northwind Cloud") is just data in [`company.py`](company.py)
— edit it to reshape the business, then re-run.

> Uses the **Stripe Python SDK** (not the `stripe` CLI) because bulk seeding —
> creating customers, attaching cards, subscriptions, confirming PaymentIntents,
> topping up balance — is far cleaner programmatically. The CLI is a thin wrapper
> over the same API and is best for webhooks/events (see [below](#stripe-cli)).
> This tool reads the test secret key from `.env`.

## 1. Configure credentials

Copy `.env.example` to `.env`, then add your **test secret key**:

```
STRIPE_SECRET_KEY=sk_test_...
```

Get it from <https://dashboard.stripe.com/test/apikeys>.
The tool **refuses to run with a live key** (`sk_live_`/`rk_live_`) — it only
ever touches test mode. Aliases `SK` and `STRIPE_API_KEY` are also accepted for
the secret key.

Never commit `.env`. This repo's `.gitignore` excludes it, but if a real key is
ever committed by mistake, rotate that key in Stripe before publishing.

By default the seed creates USD, EUR, and GBP data. To override that without
editing code:

```
STRIPE_CURRENCIES=usd,eur,gbp
```

The older single-currency override still works:

```
STRIPE_CURRENCY=usd
```

## 2. Run it

Dependencies are managed with [uv](https://docs.astral.sh/uv/). Install it once
(`curl -LsSf https://astral.sh/uv/install.sh | sh`, or `brew install uv`); uv
provisions the right Python and a local `.venv` for you — no manual venv needed.

Using the Makefile (recommended):

```bash
make install     # uv sync — create .venv and install stripe + python-dotenv
make seed        # rebuild 4 months of daily activity (1-5 tx/day)
make history     # build 6 months of PAST-dated history (test clocks)
make status      # show customers, subscriptions, MRR and balance
make seed-now    # build the mock company dated NOW (app-visible list endpoints)
make seed-big    # seed-now + 25 extra generated customers (for scale testing)
make webhook-test # create exactly one instant payment for webhook testing
make balance-topup # add immediately available test balance
make cleanup     # delete everything this tool created
make clear       # clear all customers/test clocks/products the API allows
make reset       # cleanup + 4-month daily seed from scratch
make security-check # check for common public-repo secret mistakes
make help        # list targets
```

Or call the script directly with `uv run` (no venv activation needed):

```bash
uv run seed_stripe.py seed
uv run seed_stripe.py seed --months 4 --min-tx 1 --max-tx 5
uv run seed_stripe.py seed-now
uv run seed_stripe.py seed-now --customers 25
uv run seed_stripe.py webhook-test --amount 1234 --currency usd
uv run seed_stripe.py balance-topup --amount 1234 --currency usd
uv run seed_stripe.py history --months 6
uv run seed_stripe.py status
uv run seed_stripe.py cleanup --yes
uv run seed_stripe.py clear-all
```

## Modes: daily `seed`, `seed-now`, and `history`

A charge's `created` timestamp is set by Stripe server-side and **can't be
backdated** through direct PaymentIntent/Charge APIs. The default `seed` command
therefore uses Stripe test clocks and paid invoices to create spread-out
activity.

| | `seed` (daily) | `seed-now` (instant) | `history` (monthly subscriptions) |
| --- | --- | --- | --- |
| Transaction dates | 1-5 paid invoices/day over 4 months | all **now** | monthly invoice trail over N months |
| Backdating mechanism | test clocks | none | test clocks |
| Visible to normal API list calls (`Customer.list`, `Invoice.list`)? | **No** — pass `test_clock` or fetch by ID | **Yes** | **No** — pass `test_clock` or fetch by ID |
| Good for | realistic test-clock invoice history | app tests using standard list endpoints | subscription renewal/churn charts |

`seed` rebuilds its own seeded data before generating the four-month daily
window. Run `seed-now` as well if you want app-visible "current" customers in
standard list endpoints.

> **Important:** if your app lists customers/charges/invoices with the standard
> endpoints, it will **not** see test-clock data unless it passes the
> `test_clock` parameter. For that common app-testing case, use `seed-now`.
> The regular Dashboard Payments page also keeps old instant-mode payments and
> top-ups; use Dashboard test clocks or the API with `test_clock` to inspect the
> daily seed data.

### Webhook smoke test

Use `webhook-test` when you want exactly one new payment event:

```bash
make webhook-test
make webhook-test AMOUNT=1234 CURRENCY=usd
# or
uv run seed_stripe.py webhook-test --item storage_pack --amount 1234 --currency usd
```

`AMOUNT` / `--amount` is in the smallest currency unit, so `1234` means
`$12.34` for USD. The command reuses one customer and creates one confirmed
PaymentIntent, so expected events include `payment_intent.succeeded` and
`charge.succeeded`.

### Balance smoke test

Card payments can remain pending before they affect available balance. To create
an immediately available test balance, use:

```bash
make balance-topup AMOUNT=1234 CURRENCY=usd
# or
uv run seed_stripe.py balance-topup --amount 1234 --currency usd
```

If `AMOUNT` is omitted, the command tops up to
`company.MIN_AVAILABLE_BALANCE`.

### How daily `seed` works

The daily seed creates one test-clock customer per day and charges that customer
through paid invoices. Each day gets a deterministic random count between 1 and
5 paid invoices, spread across USD, EUR, and GBP. The default is four months:

```bash
make seed
# or
uv run seed_stripe.py seed --months 4 --min-tx 1 --max-tx 5
```

### How `history` works

It anchors Stripe **test clocks** N months in the past, creates customers on
them (staggered signups so MRR grows), then advances the clocks forward month by
month — each advance generates that period's invoices/charges at the past clock
time. Customers churn on real past dates. Because Stripe caps a clock at **3
customers**, the roster is sharded across several clocks advanced in lockstep.
Re-running `history` deletes the previous clocks and rebuilds cleanly.

## What gets created

A representative run produces:

| Thing                | Detail                                                        |
| -------------------- | ------------------------------------------------------------- |
| **Customers**        | one test-clock customer per generated day, each with a saved card |
| **Payments**         | 1-5 paid invoices per day over 4 months                        |
| **Currencies**       | USD, EUR, and GBP by default                                   |
| **Products/Prices**  | Created by `seed-now` / `history`, not needed for daily seed   |

Every object is tagged with `metadata.seed = "stripe-seed-sandbox"` so `status`
and `cleanup` can find exactly what this tool made without touching anything
else in the account.

### How the "tricky" bits work (test mode only)

- **Saved cards** — pre-built test payment methods (`pm_card_visa`,
  `pm_card_mastercard`) are attached to each customer as their default.
- **Failed subscriptions** — billed to `pm_card_authenticationRequired`, which
  fails off-session, leaving an `incomplete` subscription + unpaid invoice
  (handy for testing dunning / failed-payment handling). The customer keeps a
  *working* default card so their other charges still succeed.
- **Positive balance** — `seed-now` and `history` top up available balance with
  Stripe's test-only `tok_bypassPending` token. Daily `seed` avoids top-ups so
  it does not add extra same-day payment rows.

## Idempotency

`seed` starts by deleting this tool's previous seeded clocks/customers/products,
then rebuilds the four-month daily activity window. `seed-now` is idempotent:
it skips customers (by email), subscriptions (one per customer+price), and
one-time orders (tagged by order key + currency) that already exist.

## Customizing the company

Open [`company.py`](company.py) and edit:

- `PLANS` — recurring products/prices
- `ONE_TIME_ITEMS` — one-off products/prices
- `CUSTOMERS` — the roster (plan, subscription outcome, orders, refunds)
- `COMPANY["currencies"]` — which currencies to seed, e.g. `["usd", "eur", "gbp"]`
- `MIN_AVAILABLE_BALANCE` — the floor for the available balance

Plans and one-time items can optionally set per-currency amounts:

```python
"amounts": {"usd": 2900, "eur": 2700, "gbp": 2400}
```

If `amounts` is omitted, the base `amount` is reused for every currency.

Then `make seed` again.

## Cleanup

```bash
make cleanup           # deletes test clocks + seeded customers (cancels subs) + archives products
make clear             # clears all customers/test clocks/products the API can delete
```

`cleanup` deletes our test clocks first (which removes the clock-bound history
customers), then the instant customers, then archives the products.

Test-mode balance added via top-ups can't be removed through the API; it's
harmless. Stripe also does not expose an API to delete historical charges,
PaymentIntents, or balance transactions. `clear-all` removes customers, test
clocks, and active products, but for a totally blank Payments ledger use
**Developers → Delete all test data** in the Stripe dashboard.

## Public repo safety check

Before pushing to a public remote, run:

```bash
make security-check
git status --ignored --short
```

Confirm `.env`, `.venv/`, and `.claude/settings.local.json` are ignored, and
only commit `.env.example`, not your real `.env`.

## <a name="stripe-cli"></a>Using the Stripe CLI alongside this

The Stripe CLI (already installed) is great for the event side of testing:

```bash
stripe login
stripe listen --forward-to localhost:3000/webhook   # forward webhooks locally
stripe trigger payment_intent.succeeded              # fire a test event
```

## Files

| File              | Purpose                                              |
| ----------------- | ---------------------------------------------------- |
| `seed_stripe.py`  | CLI engine: `seed` / `seed-now` / `status` / `cleanup` |
| `company.py`      | The mock company definition (edit this)              |
| `Makefile`        | Convenience targets                                  |
| `.env`            | Your Stripe test keys (gitignored)                   |
| `pyproject.toml`  | Project metadata + dependencies (`stripe`, `python-dotenv`) |
| `uv.lock`         | Pinned, resolved dependency lockfile (committed)     |
