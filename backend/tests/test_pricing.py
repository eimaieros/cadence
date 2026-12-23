"""The prices behind the spend limit."""

import pytest

from app.config import Settings
from app.llm.client import PRICES, estimate_cost


def test_the_models_used_by_default_have_a_price():
    defaults = Settings(_env_file=None)
    assert defaults.llm_model_interviewer in PRICES
    assert defaults.llm_model_scorer in PRICES


def test_cost_is_per_million_tokens():
    assert estimate_cost("claude-sonnet-5-5", 1_000_000, 0) == 2.0
    assert estimate_cost("claude-sonnet-5-5", 0, 100_000) == pytest.approx(1.0)


def test_an_unknown_model_is_never_cheaper_than_a_known_one():
    unknown = estimate_cost("claude-next-9", 1_000_000, 1_000_000)
    assert all(unknown >= estimate_cost(model, 1_000_000, 1_000_000) for model in PRICES)
