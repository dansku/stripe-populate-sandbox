# Stripe test-account seeder — convenience targets.
# Usage: `make install`, then `make seed`, `make status`, `make clear`.
# Dependencies are managed with uv (https://docs.astral.sh/uv/).

UV := uv run

.DEFAULT_GOAL := help
.PHONY: help install seed seed-now seed-big webhook-test balance-topup history status cleanup clear reset clean security-check

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

install: ## Create the uv-managed virtualenv and install dependencies
	uv sync

seed: ## Rebuild 4 months of daily activity (1-5 tx/day)
	$(UV) seed_stripe.py seed

seed-now: ## Seed the full mock company dated now (instant-mode)
	$(UV) seed_stripe.py seed-now

seed-big: ## Seed instant-mode plus 25 extra generated customers
	$(UV) seed_stripe.py seed-now --customers 25

webhook-test: ## Create exactly one instant payment for webhook testing
	$(UV) seed_stripe.py webhook-test $(if $(ITEM),--item $(ITEM),) $(if $(CURRENCY),--currency $(CURRENCY),) $(if $(AMOUNT),--amount $(AMOUNT),)

balance-topup: ## Add immediately available test balance (AMOUNT=1234)
	$(UV) seed_stripe.py balance-topup $(if $(CURRENCY),--currency $(CURRENCY),) $(if $(AMOUNT),--amount $(AMOUNT),) $(if $(TARGET),--target $(TARGET),)

history: ## Build monthly PAST-dated subscription history (HISTORY=6)
	$(UV) seed_stripe.py history --months $(or $(HISTORY),6)

status: ## Summarize seeded customers, subscriptions, MRR and balance
	$(UV) seed_stripe.py status

cleanup: ## Delete every object this tool created in the test account
	$(UV) seed_stripe.py cleanup --yes

clear: ## Clear all customers/test clocks/products the API allows
	$(UV) seed_stripe.py clear-all

reset: cleanup seed ## Clean up then rebuild 4 months of daily activity

clean: ## Remove the local virtualenv and Python caches
	rm -rf .venv __pycache__

security-check: ## Check for common public-repo secret mistakes
	@git check-ignore -q .env || (echo "ERROR: .env is not ignored"; exit 1)
	@if git ls-files -- .env '.env.*' | grep -v '^.env.example$$' | grep -q .; then \
		echo "ERROR: a real .env file is tracked"; \
		git ls-files -- .env '.env.*' | grep -v '^.env.example$$'; \
		exit 1; \
	fi
	@if git ls-files --error-unmatch .claude/settings.local.json >/dev/null 2>&1; then \
		echo "ERROR: local Claude settings are tracked"; exit 1; \
	fi
	@if rg -n --hidden --glob '!.git/**' --glob '!.venv/**' --glob '!.env*' '(sk|rk|pk|whsec)_(live|test)_[A-Za-z0-9]{12,}' .; then \
		echo "ERROR: possible Stripe secret found"; exit 1; \
	fi
	@echo "Security check passed."
