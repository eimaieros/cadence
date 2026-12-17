"""The local spend estimate follows the configured model catalogue."""

import pytest

from app.llm.client import estimate_cost


def test_sonnet_5_uses_the_current_standard_rate():
    assert estimate_cost("claude-sonnet-5", 1_000_000, 1_000_000) == pytest.approx(12.0)


def test_sonnet_5_5_keeps_the_sonnet_5_rate():
    assert estimate_cost("claude-sonnet-5-5", 1_000_000, 1_000_000) == pytest.approx(12.0)


def test_haiku_5_5_is_estimated_at_its_long_prompt_rate():
    # The cheaper short-prompt rate would undercount any request past 100k.
    assert estimate_cost("claude-haiku-5-5", 1_000_000, 1_000_000) == pytest.approx(3.0)


def test_an_unknown_model_uses_a_conservative_fallback():
    assert estimate_cost("future-unpriced-model", 1_000_000, 1_000_000) == pytest.approx(30.0)
