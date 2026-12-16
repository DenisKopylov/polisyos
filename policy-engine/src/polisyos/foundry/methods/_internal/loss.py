"""Legacy method facade for the named economics loss baseline."""

from polisyos.foundry.plugins.economics.baselines import (
    legacy_normalized_income_and_budget_balance_loss,
)

policy_loss_fn = legacy_normalized_income_and_budget_balance_loss

__all__ = ["policy_loss_fn"]
