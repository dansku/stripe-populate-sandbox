"""Definition of the fake company that gets seeded into a Stripe TEST account.

Everything in this file is just data. Edit these structures to reshape the
mock business (more plans, different prices, more customers, etc.) and re-run
`uv run seed_stripe.py seed`. The engine in seed_stripe.py reads from here.

Money is expressed in the smallest currency unit for each configured currency.
For USD/EUR/GBP that means cents/pence.
"""

# Marker written into the `metadata.seed` of every object we create, so the
# `status` and `cleanup` commands can find exactly what this tool produced
# without touching anything else in the account.
SEED_TAG = "stripe-seed-sandbox"

COMPANY = {
    "name": "Northwind Cloud",
    # Shows up on customer card statements. Stripe caps this at 22 chars.
    "statement_descriptor": "NORTHWIND CLOUD",
    # Primary/default currency. Kept for backwards compatibility with older
    # single-currency configs and STRIPE_CURRENCY overrides.
    "currency": "usd",
    # Currencies to seed across customers, subscriptions, payments, and balance.
    "currencies": ["usd", "eur", "gbp"],
}

# Recurring subscription plans. Each entry becomes one Product + one recurring
# Price per configured currency. `key` must be unique and stable (it is used for
# idempotency).
PLANS = [
    {
        "key": "starter",
        "name": "Northwind Starter",
        "amount": 2900,            # $29.00 / month
        "interval": "month",
        "description": "For solo builders and small teams getting started.",
    },
    {
        "key": "pro",
        "name": "Northwind Pro",
        "amount": 9900,            # $99.00 / month
        "interval": "month",
        "description": "For growing teams that need automation and analytics.",
    },
    {
        "key": "scale",
        "name": "Northwind Scale",
        "amount": 29900,           # $299.00 / month
        "interval": "month",
        "description": "For high-volume teams with advanced needs.",
    },
    {
        "key": "enterprise",
        "name": "Northwind Enterprise",
        "amount": 499900,          # $4,999.00 / year
        "interval": "year",
        "description": "Annual enterprise agreement with SSO, SLA and SAML.",
    },
]

# One-time purchasable items. Daily seed bills these through invoices; instant
# commands (`seed-now`, `webhook-test`) charge them through PaymentIntents.
ONE_TIME_ITEMS = [
    {
        "key": "onboarding",
        "name": "Onboarding & Migration",
        "amount": 25000,           # $250.00
        "description": "White-glove onboarding and data migration.",
    },
    {
        "key": "training",
        "name": "Team Training Workshop",
        "amount": 75000,           # $750.00
        "description": "Live half-day training session for your team.",
    },
    {
        "key": "storage_pack",
        "name": "Extra Storage Pack (1TB)",
        "amount": 4900,            # $49.00
        "description": "Add-on 1TB storage block.",
    },
    {
        "key": "priority_support",
        "name": "Priority Support Incident",
        "amount": 15000,           # $150.00
        "description": "A single priority support incident credit.",
    },
]

# The customer roster. Each customer drives what gets created:
#   plan        -> subscription plan key from PLANS (or None for no subscription)
#   sub_status  -> "active"   : subscription is created and paid (real revenue)
#                  "canceled" : created + paid, then canceled (churned customer)
#                  "failed"   : payment fails -> incomplete sub + unpaid invoice
#                               (great for testing dunning / failed-payment flows)
#   orders      -> list of one-time item keys to charge
#   refund      -> an item key from `orders` to refund (or None)
CUSTOMERS = [
    {
        "name": "Ava Thompson", "email": "ava@brightlytics.test",
        "company": "Brightlytics",
        "plan": "pro", "sub_status": "active",
        "orders": ["onboarding"], "refund": None,
    },
    {
        "name": "Marcus Lee", "email": "marcus@finchpay.test",
        "company": "FinchPay",
        "plan": "scale", "sub_status": "active",
        "orders": ["onboarding", "training"], "refund": None,
    },
    {
        "name": "Sofia Garcia", "email": "sofia@meridianlabs.test",
        "company": "Meridian Labs",
        "plan": "enterprise", "sub_status": "active",
        "orders": ["onboarding", "training"], "refund": None,
    },
    {
        "name": "Liam O'Brien", "email": "liam@nimbusforge.test",
        "company": "NimbusForge",
        "plan": "starter", "sub_status": "active",
        "orders": [], "refund": None,
    },
    {
        "name": "Priya Patel", "email": "priya@quanta.test",
        "company": "Quanta Health",
        "plan": "pro", "sub_status": "active",
        "orders": ["storage_pack"], "refund": None,
    },
    {
        "name": "Noah Williams", "email": "noah@driftwood.test",
        "company": "Driftwood Studio",
        "plan": "starter", "sub_status": "active",
        "orders": ["priority_support"], "refund": "priority_support",
    },
    {
        "name": "Emma Schmidt", "email": "emma@vergeai.test",
        "company": "Verge AI",
        "plan": "scale", "sub_status": "active",
        "orders": ["training"], "refund": None,
    },
    {
        "name": "Daniel Kim", "email": "daniel@harborstack.test",
        "company": "HarborStack",
        "plan": "pro", "sub_status": "canceled",   # churned mid-life
        "orders": ["onboarding"], "refund": None,
    },
    {
        "name": "Olivia Rossi", "email": "olivia@lumenworks.test",
        "company": "Lumenworks",
        "plan": "starter", "sub_status": "canceled",
        "orders": [], "refund": None,
    },
    {
        "name": "James Carter", "email": "james@pinecrest.test",
        "company": "Pinecrest Co",
        "plan": "pro", "sub_status": "failed",      # payment problem
        "orders": [], "refund": None,
    },
    {
        "name": "Hannah Mueller", "email": "hannah@solstice.test",
        "company": "Solstice",
        "plan": "scale", "sub_status": "failed",
        "orders": ["storage_pack"], "refund": None,
    },
    {
        "name": "Ethan Brooks", "email": "ethan@tidalwave.test",
        "company": "Tidalwave",
        "plan": None, "sub_status": None,           # one-time buyer only
        "orders": ["training", "priority_support"], "refund": None,
    },
]

# Minimum AVAILABLE balance (in cents) the seeder guarantees on the account.
# After seeding, the available balance will be topped up to at least this much
# using Stripe's test-mode `tok_bypassPending` funding token.
MIN_AVAILABLE_BALANCE = 5_000_00  # $5,000.00
