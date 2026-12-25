from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from aidetect.config import Settings
from aidetect.services.signals import llm_judge as llm_judge_module
from aidetect.services.signals.llm_judge import (
    JudgeUnavailableError,
    TextRefusedError,
    compute_llm_judge,
)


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
        llm_judge_model_fast="vendor/judge",
        llm_judge_model_balanced="vendor/judge",
        llm_judge_model_thorough="vendor/judge",
        llm_sentence_model="vendor/sentences",
        llm_judge_timeout_sec=20.0,
        max_text_length=100_000,
        default_mode="balanced",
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
async def test_asks_who_wrote_the_text(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_call(settings, model, system_prompt, user_prompt, schema, *, effort=None):
        captured.update(
            model=model, system=system_prompt, user=user_prompt, schema=schema, effort=effort
        )
        return _reply(json.dumps({"ai_probability": 87, "reason": "Staged anecdote."}))

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)
    sig = await compute_llm_judge(
        "Some test text", mode="fast", settings=_settings(openrouter_api_key="test-key")
    )

    assert captured["model"] == "vendor/judge"
    assert captured["effort"] == "low"
    assert "Judge authorship, not quality." in captured["system"]
    assert captured["user"] == "<text>\nSome test text\n</text>"
    assert captured["schema"]["schema"]["required"] == ["ai_probability", "reason"]
    assert sig.score == pytest.approx(0.87)
    assert sig.summary == "Staged anecdote."
    assert sig.error is None
    assert sig.rubric_scores is None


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
@pytest.mark.parametrize("mode", ["fast", "balanced"])
@pytest.mark.parametrize(
    "choice",
    [
        {"finish_reason": "content_filter", "message": {"content": None}},
        {"finish_reason": "stop", "message": {"content": None, "refusal": "flagged"}},
    ],
)
async def test_safety_refusal_is_told_apart_from_an_outage(monkeypatch, mode, choice) -> None:
    async def fake_call(*_args, **_kwargs):
        return {"choices": [choice]}

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)
    with pytest.raises(TextRefusedError):
        await compute_llm_judge(
            _THREE_SENTENCES, mode=mode, settings=_settings(openrouter_api_key="k")
        )


_THREE_SENTENCES = (
    "One plain sentence here. Another plain sentence here. A third plain sentence here."
)


def _reply(content: Any) -> dict[str, Any]:
    return {"choices": [{"message": {"content": content}}]}


def _holistic(ai: float) -> str:
    return json.dumps({"ai_probability": round(ai * 100), "reason": "ok"})


def _patch_judges(monkeypatch, *, holistic: Any, sentence: Any) -> None:
    """Route each judge call to a canned reply; an exception instance is raised."""

    async def fake_call(settings, model, system_prompt, user_prompt, schema, *, effort=None):
        reply = sentence if "SENTENCES" in user_prompt else holistic
        if isinstance(reply, Exception):
            raise reply
        return _reply(reply)

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fast", "balanced"])
@pytest.mark.parametrize(
    "content",
    [None, "", "not json at all", "null", "[]", "{}"]
    + [
        json.dumps({"ai_probability": value, "reason": "ok"})
        for value in (None, "high", True, 101, -1, 0.87)
    ],
)
async def test_unusable_holistic_reply_is_not_a_score(monkeypatch, mode, content) -> None:
    complete = json.dumps({"sentences": [{"i": i, "score": 0.9, "reason": ""} for i in (1, 2, 3)]})
    _patch_judges(monkeypatch, holistic=content, sentence=complete)
    with pytest.raises(JudgeUnavailableError):
        await compute_llm_judge(
            _THREE_SENTENCES, mode=mode, settings=_settings(openrouter_api_key="k")
        )


@pytest.mark.asyncio
async def test_sentences_are_highlights_and_do_not_move_the_score(monkeypatch) -> None:
    models: dict[str, tuple[str, str]] = {}
    sentences = {"sentences": [{"i": i, "score": 0.0, "reason": "cliche"} for i in (1, 2, 3)]}

    async def fake_call(settings, model, system_prompt, user_prompt, schema, *, effort=None):
        is_sentence = "SENTENCES" in user_prompt
        models["sentence" if is_sentence else "holistic"] = (model, effort)
        return {
            **_reply(json.dumps(sentences) if is_sentence else _holistic(0.1)),
            "usage": {"prompt_tokens": 500, "completion_tokens": 200, "total_tokens": 700},
        }

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)
    sig = await compute_llm_judge(
        _THREE_SENTENCES, mode="balanced", settings=_settings(openrouter_api_key="k")
    )
    assert sig.score == pytest.approx(0.1)
    assert [s.score for s in sig.sentence_scores or []] == [1.0, 1.0, 1.0]
    # Each prompt was measured at its own effort; the sentence one is a coin toss at "low".
    assert models == {
        "holistic": ("vendor/judge", "low"), "sentence": ("vendor/sentences", "high")
    }
    assert sig.model == "vendor/judge"
    assert sig.usage and sig.usage["total_tokens"] == 1400  # both calls are counted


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
async def test_slow_highlights_do_not_cost_the_score(monkeypatch) -> None:
    async def fake_call(settings, model, system_prompt, user_prompt, schema, *, effort=None):
        if "SENTENCES" in user_prompt:
            await asyncio.sleep(30)
        return _reply(_holistic(0.2))

    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_call)
    monkeypatch.setattr(llm_judge_module, "_SENTENCE_DEADLINE_SEC", 0.05)
    sig = await compute_llm_judge(
        _THREE_SENTENCES, mode="balanced", settings=_settings(openrouter_api_key="k")
    )
    assert sig.score == pytest.approx(0.2)
    assert sig.sentence_scores is None
    assert sig.error == "sentence: timed out"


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
    await llm_judge_module._call_openrouter(settings, "m", "s", "u", {}, effort="low")
    assert sent["max_tokens"] >= 4000
    assert sent["timeout"] == 7.0
    assert sent["reasoning"] == {"effort": "low"}
    assert "temperature" not in sent  # current models reject it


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
