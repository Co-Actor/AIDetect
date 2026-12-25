from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from aidetect.config import Settings
from aidetect.services.signals import llm_judge as llm_judge_module
from aidetect.services.signals.llm_judge import JudgeUnavailableError, compute_llm_judge


def _settings(**overrides: Any) -> Settings:
    base = dict(
        environment="development",
        api_host="0.0.0.0",
        api_port=8010,
        api_cors_origins="http://localhost:9000",
        aidetect_internal_token="test-token-12345",
        coactor_database_url=None,
        redis_url=None,
        openrouter_api_key=None,
        openrouter_base_url="https://openrouter.ai/api/v1",
        llm_judge_model_fast="anthropic/claude-haiku-4-5",
        llm_judge_model_balanced="anthropic/claude-haiku-4-5",
        llm_judge_model_thorough="anthropic/claude-sonnet-4-6",
        llm_judge_timeout_sec=20.0,
        max_text_length=100_000,
        default_mode="balanced",
        agg_weight_statistical=0.25,
        agg_weight_patterns=0.35,
        agg_weight_llm_judge=0.40,
        rubric_version="v1",
        model_version="aidetect-0.1.0",
        cache_ttl_result=604800,
        cache_ttl_idempotency=86400,
        data_dir="data",
        feedback_log_path="data/feedback.jsonl",
    )
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_disabled_when_no_key() -> None:
    sig = await compute_llm_judge("Some text.", mode="balanced", settings=_settings())
    assert sig.score == 0.5
    assert sig.error and "OPENROUTER_API_KEY" in sig.error
    assert sig.rubric_scores is None


@pytest.mark.asyncio
async def test_calls_openrouter_and_aggregates(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_call(settings, model, system_prompt, user_prompt, schema):
        captured["model"] = model
        captured["schema_keys"] = list(schema["schema"]["properties"]["scores"]["properties"])
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "scores": {
                                    "opening": {"score": 0.1, "evidence": "Mirror opener."},
                                    "closing": {"score": 0.2, "evidence": "Bookend summary."},
                                    "phrases": {"score": 0.0, "evidence": "Banned cliches."},
                                    "structures": {"score": 0.3, "evidence": "Three-point sermon."},
                                    "specificity": {"score": 0.2, "evidence": "Vague."},
                                    "voice": {"score": 0.4, "evidence": "Robotic."},
                                    "formatting": {"score": 0.5, "evidence": "Mixed."},
                                    "tone": {"score": 0.4, "evidence": "Inspirational close."},
                                },
                                "summary": "Strong AI tells on opener and phrases.",
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)

    settings = _settings(openrouter_api_key="test-key")
    sig = await compute_llm_judge("Some test text", mode="fast", settings=settings)

    assert captured["model"] == settings.llm_judge_model_fast
    assert "opening" in captured["schema_keys"]
    assert sig.error is None
    assert sig.score > 0.6  # human_score < 0.4 → ai_score > 0.6
    assert sig.summary == "Strong AI tells on opener and phrases."
    assert sig.rubric_scores is not None
    assert "opening" in sig.rubric_scores
    assert sig.rubric_scores["opening"].score == 0.1


@pytest.mark.asyncio
async def test_handles_http_error(monkeypatch) -> None:
    async def fake_call(*_args, **_kwargs):
        request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
        response = httpx.Response(429, request=request, text="rate limit")
        raise httpx.HTTPStatusError("rate limit", request=request, response=response)

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)
    with pytest.raises(JudgeUnavailableError, match="429"):
        await compute_llm_judge(
            "Some test text", mode="balanced", settings=_settings(openrouter_api_key="test-key")
        )


@pytest.mark.asyncio
async def test_sentence_level_blends_with_holistic(monkeypatch) -> None:
    holistic_payload = {
        "scores": {
            "opening": {"score": 0.9, "evidence": "Specific scene."},
            "closing": {"score": 0.9, "evidence": "Forward."},
            "phrases": {"score": 0.95, "evidence": "No cliches."},
            "structures": {"score": 0.85, "evidence": "Varied."},
            "specificity": {"score": 0.9, "evidence": "Concrete."},
            "voice": {"score": 0.85, "evidence": "Conversational."},
            "formatting": {"score": 0.95, "evidence": "Clean."},
            "tone": {"score": 0.9, "evidence": "Direct."},
        },
        "summary": "Reads human.",
    }
    sentence_payload = {
        "sentences": [
            {"i": 1, "score": 0.1, "reason": "AI cliche"},
            {"i": 2, "score": 0.1, "reason": "AI signposting"},
            {"i": 3, "score": 0.2, "reason": "AI list pattern"},
            {"i": 4, "score": 0.1, "reason": "Bookend close"},
        ],
    }
    call_count = {"n": 0}

    async def fake_call(settings, model, system_prompt, user_prompt, schema):
        call_count["n"] += 1
        # First call is holistic, second is sentence-level (per orchestrator order).
        payload = holistic_payload if call_count["n"] == 1 else sentence_payload
        return {
            "choices": [{"message": {"content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 200, "total_tokens": 700},
        }

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)

    text = (
        "Wrap it in @media (prefers-color-scheme: dark) and the browser handles the rest. "
        "Here's how it works: a single CSS line, applied uniformly. "
        "The result is fewer assets, faster pages, and zero designer churn. "
        "Do you reach for CSS filters for practical stuff like this?"
    )
    sig = await compute_llm_judge(text, mode="balanced", settings=_settings(openrouter_api_key="k"))

    assert sig.error is None
    assert sig.sentence_scores is not None and len(sig.sentence_scores) == 4
    assert sig.sentence_aggregate is not None
    assert sig.sentence_aggregate["mean"] > 0.7  # 1 - mean(human_scores)
    # Holistic AI 0.10, sentence mean ≈ 0.875, blend ≈ 0.49
    assert 0.4 < sig.score < 0.6
    assert sig.usage and sig.usage["total_tokens"] == 1400  # 700 × 2 calls


_THREE_SENTENCES = (
    "One plain sentence here. Another plain sentence here. A third plain sentence here."
)
_DIMENSIONS = (
    "opening", "closing", "phrases", "structures", "specificity", "voice", "formatting", "tone",
)


def _reply(content: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


def _holistic(ai: float) -> str:
    scores = {d: {"score": 1.0 - ai, "evidence": ""} for d in _DIMENSIONS}
    return json.dumps({"scores": scores, "summary": "ok"})


def _patch_judges(monkeypatch, *, holistic: Any, sentence: Any) -> None:
    """Route each judge call to a canned reply; an exception instance is raised."""

    async def fake_call(settings, model, system_prompt, user_prompt, schema):
        reply = sentence if "SENTENCES" in user_prompt else holistic
        if isinstance(reply, Exception):
            raise reply
        return _reply(reply)

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fast", "balanced"])
@pytest.mark.parametrize(
    "content",
    [None, "", "not json at all", "null", "[]", "{}", '{"scores": {}}', '{"scores": "high"}'],
)
async def test_unusable_holistic_reply_is_not_a_score(monkeypatch, mode, content) -> None:
    complete = json.dumps({"sentences": [{"i": i, "score": 0.9, "reason": ""} for i in (1, 2, 3)]})
    _patch_judges(monkeypatch, holistic=content, sentence=complete)
    with pytest.raises(JudgeUnavailableError):
        await compute_llm_judge(
            _THREE_SENTENCES, mode=mode, settings=_settings(openrouter_api_key="k")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sentence",
    [
        httpx.ConnectError("down"),
        None,
        "[]",
        json.dumps({"sentences": []}),
        json.dumps({"sentences": [{"i": 1, "score": 0.0, "reason": ""}]}),
    ],
)
async def test_sentence_judge_failure_falls_back_to_holistic(monkeypatch, sentence) -> None:
    _patch_judges(monkeypatch, holistic=_holistic(0.2), sentence=sentence)
    sig = await compute_llm_judge(
        _THREE_SENTENCES, mode="balanced", settings=_settings(openrouter_api_key="k")
    )
    assert sig.score == pytest.approx(0.2)
    assert sig.sentence_scores is None
    assert sig.error and sig.error.startswith("sentence:")


@pytest.mark.asyncio
async def test_short_text_is_not_an_error(monkeypatch) -> None:
    _patch_judges(monkeypatch, holistic=_holistic(0.2), sentence=AssertionError("not expected"))
    sig = await compute_llm_judge(
        "One plain sentence here.", mode="balanced", settings=_settings(openrouter_api_key="k")
    )
    assert sig.score == pytest.approx(0.2)
    assert sig.error is None


@pytest.mark.asyncio
async def test_judge_has_an_overall_deadline(monkeypatch) -> None:
    async def hang(*_args, **_kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", hang)
    monkeypatch.setattr(llm_judge_module, "_DEADLINE_SEC", 0.05)
    with pytest.raises(JudgeUnavailableError, match="timed out"):
        await compute_llm_judge(
            _THREE_SENTENCES, mode="balanced", settings=_settings(openrouter_api_key="k")
        )


def _patch_post(monkeypatch, outcome: Any) -> dict[str, Any]:
    """Replace the HTTP POST; record the request, client timeout and number of attempts."""
    seen: dict[str, Any] = {"attempts": 0}

    async def fake_post(self, url, *, json, headers):
        seen.update(json, timeout=self.timeout.read)
        seen["attempts"] += 1
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(200, text=outcome, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)  # tenacity back-off
    return seen


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_judge_request_limits(monkeypatch) -> None:
    sent = _patch_post(monkeypatch, "{}")
    settings = _settings(openrouter_api_key="k", llm_judge_timeout_sec=7.0)
    await llm_judge_module._call_openrouter(settings, "m", "s", "u", {})
    assert sent["max_tokens"] >= 4000
    assert sent["timeout"] == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "attempts"), [(httpx.ReadTimeout("slow"), 1), (httpx.ConnectError("down"), 2)]
)
async def test_judge_retries_connection_errors_but_not_timeouts(
    monkeypatch, error, attempts
) -> None:
    sent = _patch_post(monkeypatch, error)
    with pytest.raises(JudgeUnavailableError):
        await compute_llm_judge(
            "One plain sentence here.", mode="fast", settings=_settings(openrouter_api_key="k")
        )
    assert sent["attempts"] == attempts


@pytest.mark.asyncio
async def test_non_json_http_body_is_a_judge_failure(monkeypatch) -> None:
    _patch_post(monkeypatch, "<html>bad gateway</html>")
    with pytest.raises(JudgeUnavailableError):
        await compute_llm_judge(
            "One plain sentence here.", mode="fast", settings=_settings(openrouter_api_key="k")
        )
