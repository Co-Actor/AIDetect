"""Which model rewrites, which rewrite is returned, and what happens on failures."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest

from aidetect import config as cfg
from aidetect.services import rewriter as rewriter_module
from aidetect.services.signals import llm_judge as llm_judge_module

_ORIGINAL = "ORIGINAL text about how the team handles long releases."
_DIMENSIONS = (
    "opening", "closing", "phrases", "structures", "specificity", "voice", "formatting", "tone",
)


@pytest.fixture
def run_rewrite(client, auth_headers, monkeypatch) -> Callable:
    """Run /v1/rewrite where each text's AI-likeness is looked up by its first word."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg.get_settings.cache_clear()
    seen: dict[str, list[str]] = {"judge": [], "rewriter": []}

    async def _run(
        ai_by_text: dict[str, float | None],
        drafts: list[str | None],
        status: int = 201,
        **options,
    ):
        async def fake_judge(settings, model, system_prompt, user_prompt, schema):
            seen["judge"].append(model)
            ai = next(v for k, v in ai_by_text.items() if k in user_prompt)
            if ai is None:
                raise httpx.ConnectError("judge down")
            payload = {
                "scores": {d: {"score": 1.0 - ai, "evidence": ""} for d in _DIMENSIONS},
                "summary": "",
            }
            return {"choices": [{"message": {"content": json.dumps(payload)}}]}

        queue = list(drafts)

        async def fake_rewriter(settings, model, system_prompt, user_prompt):
            seen["rewriter"].append(model)
            draft = queue.pop(0)
            if draft == "HANG":
                await asyncio.sleep(30)
            content = draft
            if draft is not None and draft[0] not in "[{":  # a plain draft, not a raw reply
                changes = [f"made {draft.split()[0]}"]
                content = json.dumps(
                    {"rewritten_text": draft, "changes": changes, "preserved": ""}
                )
            return {"choices": [{"message": {"content": content}}]}

        monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_judge)
        monkeypatch.setattr(rewriter_module, "_call_rewriter", fake_rewriter)
        resp = await client.post(
            "/v1/rewrite",
            headers=auth_headers,
            json={
                "text": _ORIGINAL,
                "mode": "fast",
                "options": {"target_ai_probability": 0.0, **options},
            },
        )
        assert resp.status_code == status, resp.text
        return resp.json(), seen

    return _run


@pytest.mark.asyncio
async def test_returns_best_rewrite_not_the_last(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1, "SECOND": 0.8},
        ["FIRST draft of the post.", "SECOND draft of the post."],
    )
    assert body["rewritten_text"].startswith("FIRST")
    assert body["after"]["ai_probability"] == body["iterations"][1]["ai_probability"]
    assert body["after"]["ai_probability"] < body["iterations"][2]["ai_probability"]
    # Edits made only in the discarded draft must not be reported.
    assert body["changes"] == ["made FIRST"]


@pytest.mark.asyncio
async def test_later_rewrite_wins_when_it_scores_better(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8, "SECOND": 0.1},
        ["FIRST draft of the post.", "SECOND draft of the post."],
    )
    assert body["rewritten_text"].startswith("SECOND")
    assert body["changes"] == ["made FIRST", "made SECOND"]


@pytest.mark.asyncio
async def test_first_rewrite_wins_a_tie(run_rewrite) -> None:
    """Same score with fewer edits is the safer text."""
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1, "SECOND": 0.1},
        ["FIRST draft of the post.", "SECOND draft of the post."],
    )
    assert body["rewritten_text"].startswith("FIRST")


@pytest.mark.asyncio
async def test_rewrite_is_returned_even_if_it_scores_worse(run_rewrite) -> None:
    """The user may have asked for a change of voice, so the original is not substituted."""
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.1, "FIRST": 0.9}, ["FIRST draft of the post."], max_iterations=1
    )
    assert body["rewritten_text"].startswith("FIRST")
    assert body["after"]["ai_probability"] > body["before"]["ai_probability"]


@pytest.mark.asyncio
async def test_failed_check_stops_and_keeps_the_checked_rewrite(run_rewrite) -> None:
    body, seen = await run_rewrite(
        {"ORIGINAL": 0.95, "FIRST": 0.9, "SECOND": None},
        ["FIRST draft of the post.", "SECOND draft of the post.", "THIRD never requested."],
        max_iterations=3,
    )
    assert body["rewritten_text"].startswith("FIRST")
    assert [i["index"] for i in body["iterations"]] == [0, 1]
    assert len(seen["rewriter"]) == 2


@pytest.mark.asyncio
async def test_no_checked_rewrite_is_an_error(run_rewrite) -> None:
    body, seen = await run_rewrite(
        {"ORIGINAL": 0.95, "FIRST": None},
        ["FIRST draft of the post.", "SECOND never requested."],
        status=503,
    )
    assert "try again" in body["detail"]
    assert len(seen["rewriter"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [None, "[]", '{"rewritten_text": ["a"]}', '{"rewritten_text": " "}'])
async def test_failed_first_generation_is_an_error(run_rewrite, reply) -> None:
    """Used to return 201 with the untouched original."""
    body, _ = await run_rewrite({"ORIGINAL": 0.9}, [reply], status=503)
    assert "try again" in body["detail"]


@pytest.mark.asyncio
async def test_failed_initial_check_does_not_pay_for_a_rewrite(run_rewrite) -> None:
    _, seen = await run_rewrite({"ORIGINAL": None}, ["FIRST never requested."], status=503)
    assert seen["rewriter"] == []


@pytest.mark.asyncio
async def test_deadline_returns_the_checked_rewrite(run_rewrite, monkeypatch) -> None:
    monkeypatch.setattr(rewriter_module, "_DEADLINE_SEC", 2.0)
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8}, ["FIRST draft of the post.", "HANG"]
    )
    assert body["rewritten_text"].startswith("FIRST")


@pytest.mark.asyncio
async def test_deadline_without_a_checked_rewrite_is_an_error(run_rewrite, monkeypatch) -> None:
    monkeypatch.setattr(rewriter_module, "_DEADLINE_SEC", 0.2)
    await run_rewrite({"ORIGINAL": 0.9}, ["HANG"], status=503)


@pytest.mark.asyncio
async def test_rewriter_model_is_separate_from_judge(run_rewrite, monkeypatch) -> None:
    monkeypatch.setenv("LLM_JUDGE_MODEL_FAST", "vendor/judge")
    monkeypatch.setenv("LLM_REWRITER_MODEL", "vendor/rewriter")
    cfg.get_settings.cache_clear()
    body, seen = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1}, ["FIRST draft of the post."], max_iterations=1
    )
    assert set(seen["judge"]) == {"vendor/judge"}
    assert seen["rewriter"] == ["vendor/rewriter"]
    assert body["model"] == "vendor/rewriter"


@pytest.mark.asyncio
async def test_empty_model_reply_keeps_previous_text(run_rewrite) -> None:
    """Reasoning models may return content=null when they run out of tokens."""
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8}, ["FIRST draft of the post.", None]
    )
    assert body["rewritten_text"].startswith("FIRST")


@pytest.mark.asyncio
async def test_rechecking_a_rewrite_still_returns_highlights(
    run_rewrite, client, auth_headers
) -> None:
    """The rewriter's own check is cached, so it must be as complete as the UI's."""
    draft = "FIRST draft: let's dive into this game-changer."
    await run_rewrite({"ORIGINAL": 0.9, "FIRST": 0.1}, [draft], max_iterations=1)
    resp = await client.post(
        "/v1/detections",
        headers=auth_headers,
        json={"text": draft, "mode": "fast", "options": {"include_rubric_scores": True}},
    )
    body = resp.json()
    assert body["metadata"]["cached"] is True
    assert body["evidence"]["spans"]
    assert body["rubric_scores"]


@pytest.mark.asyncio
async def test_language_reaches_every_check(client, auth_headers, monkeypatch) -> None:
    seen: list[str] = []
    original_run = rewriter_module.Orchestrator.run

    async def spy(self, req, idempotency_key):
        seen.append(req.language)
        return await original_run(self, req, idempotency_key)

    async def fake_judge(settings, model, system_prompt, user_prompt, schema):
        payload = {"scores": {d: {"score": 0.1, "evidence": ""} for d in _DIMENSIONS}, "summary": ""}
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}

    async def fake_rewriter(settings, model, system_prompt, user_prompt):
        reply = {"rewritten_text": "FIRST draft.", "changes": [], "preserved": ""}
        return {"choices": [{"message": {"content": json.dumps(reply)}}]}

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg.get_settings.cache_clear()
    monkeypatch.setattr(rewriter_module.Orchestrator, "run", spy)
    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_judge)
    monkeypatch.setattr(rewriter_module, "_call_rewriter", fake_rewriter)
    resp = await client.post(
        "/v1/rewrite",
        headers=auth_headers,
        json={
            "text": _ORIGINAL, "mode": "fast", "language": "ru",
            "options": {"max_iterations": 1, "target_ai_probability": 0.0},
        },
    )
    assert resp.status_code == 201, resp.text
    assert seen == ["ru", "ru"]


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "attempts"), [(httpx.ReadTimeout("slow"), 1), (httpx.ConnectError("down"), 2)]
)
async def test_rewriter_retries_connection_errors_but_not_timeouts(
    monkeypatch, error, attempts
) -> None:
    calls = {"n": 0}

    async def fake_post(self, url, *, json, headers):
        calls["n"] += 1
        raise error

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)  # tenacity back-off
    with pytest.raises(type(error)):
        await rewriter_module._call_rewriter(cfg.get_settings(), "m", "s", "u")
    assert calls["n"] == attempts


@pytest.mark.asyncio
async def test_rewriter_request_suits_reasoning_models(monkeypatch) -> None:
    sent: dict = {}

    async def fake_post(self, url, *, json, headers):
        sent.update(json)
        return httpx.Response(200, json={"choices": []}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    settings = cfg.get_settings()
    await rewriter_module._call_rewriter(settings, settings.llm_rewriter_model, "s", "u")
    assert sent["reasoning"] == {"effort": "low"}
    assert sent["max_tokens"] >= 8000
    assert "temperature" not in sent  # rejected or ignored by current Claude models
