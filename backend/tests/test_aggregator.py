"""The final probability is the judge's own number; the other layers only explain it."""
from __future__ import annotations

import pytest

from aidetect.config import Settings
from aidetect.schemas.detection import LLMJudgeSignal, PatternsSignal, StatisticalSignal
from aidetect.services.aggregator import aggregate


def _defaults() -> Settings:
    """Settings as deployed: a developer's local .env must not change the outcome."""
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        aidetect_internal_token="test-token-12345",
        auth_jwt_secret="test-jwt-secret-0123456789-abcdefghij",
    )


@pytest.mark.parametrize("judge", [0.0, 0.04, 0.29, 0.35, 0.49, 0.5, 0.87, 1.0])
@pytest.mark.parametrize("others", [0.0, 0.2, 1.0])
def test_probability_is_the_judge_score(judge, others) -> None:
    result = aggregate(
        StatisticalSignal(score=others),
        PatternsSignal(score=others),
        LLMJudgeSignal(score=judge, model="m"),
        _defaults(),
    )
    assert result.ai_probability == pytest.approx(judge)


@pytest.mark.parametrize(
    ("judge", "verdict"),
    [(0.29, "human"), (0.49, "likely_human"), (0.5, "uncertain"), (0.65, "likely_ai"), (0.8, "ai")],
)
def test_verdict_bands(judge, verdict) -> None:
    result = aggregate(None, None, LLMJudgeSignal(score=judge, model="m"), _defaults())
    assert result.verdict == verdict


def test_no_judge_means_unknown() -> None:
    result = aggregate(StatisticalSignal(score=0.9), PatternsSignal(score=0.9), None, _defaults())
    assert result.ai_probability == 0.5
