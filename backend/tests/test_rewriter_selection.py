"""Which model rewrites, which rewrite is returned, and what happens on failures."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import pytest

from aidetect import config as cfg
from aidetect.services import rewriter as rewriter_module
from aidetect.services.aggregator import _verdict_for
from aidetect.services.signals import llm_judge as llm_judge_module

_ORIGINAL = "ORIGINAL text about how the team handles long releases."
_ORIGINAL_RU = (
    "ORIGINAL текст про то, как наша команда готовит большие релизы "
    "и почему это занимает так много времени."
)
_FROM_NOTES = "Rewritten from notes, with its own order and sentences"
_REFUSED = "REFUSED"  # the rewriting model declines the text


@pytest.fixture
def run_rewrite(client, auth_headers, monkeypatch) -> Callable:
    """Run /v1/rewrite where each text's AI-likeness is looked up by its first word."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg.get_settings.cache_clear()
    seen: dict[str, list[str]] = {"judge": [], "rewriter": [], "notes": [], "prompts": []}

    async def _run(
        ai_by_text: dict[str, float | None],
        drafts: list[str | None],
        status: int = 201,
        custom_voice_instructions: str | None = None,
        text: str = _ORIGINAL,
        **options,
    ):
        async def fake_judge(settings, model, system_prompt, user_prompt, schema, *, effort=None):
            seen["judge"].append(model)
            word, ai = next((k, v) for k, v in ai_by_text.items() if k in user_prompt)
            if ai is None:
                raise httpx.ConnectError("judge down")
            payload = {"ai_probability": round(ai * 100), "reason": f"reason about {word}"}
            return {"choices": [{"message": {"content": json.dumps(payload)}}]}

        queue = list(drafts)

        async def fake_rewriter(settings, model, system_prompt, user_prompt, schema):
            if schema["name"] == "notes" and queue[0] not in ("HANG", _REFUSED):
                seen["notes"].append(user_prompt)
                reply = {"notes": ["a fact from the post"], "register": "plain, no emoji"}
                return {"choices": [{"message": {"content": json.dumps(reply)}}]}
            seen["rewriter"].append(model)
            seen["prompts"].append(user_prompt)
            draft = queue.pop(0)
            if draft == "HANG":
                await asyncio.sleep(30)
            if draft == _REFUSED:
                message = {"content": None, "refusal": "flagged"}
                return {"choices": [{"finish_reason": "content_filter", "message": message}]}
            content = draft
            if draft is not None and draft[0] not in "[{":  # a plain draft, not a raw reply
                reply = (
                    {"edits": [{"i": 1, "text": draft}]}
                    if schema["name"] == "edits"
                    else {"text": draft}
                )
                content = json.dumps(reply)
            return {"choices": [{"message": {"content": content}}]}

        monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake_judge)
        monkeypatch.setattr(rewriter_module, "_call_rewriter", fake_rewriter)
        resp = await client.post(
            "/v1/rewrite",
            headers=auth_headers,
            json={
                "text": text,
                "mode": "fast",
                "options": {"target_ai_probability": 0.0, **options},
                "custom_voice_instructions": custom_voice_instructions,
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
    assert body["changes"] == [_FROM_NOTES]


@pytest.mark.asyncio
async def test_later_rewrite_wins_when_it_scores_better(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8, "SECOND": 0.1},
        ["FIRST draft of the post.", "SECOND draft of the post."],
    )
    assert body["rewritten_text"].startswith("SECOND")
    assert body["changes"] == [_FROM_NOTES, "Reworded 1 sentence that stood out"]


@pytest.mark.asyncio
async def test_the_writing_call_never_sees_the_source(run_rewrite) -> None:
    """When it did, it copied half of the phrases and nearly all of the order."""
    _, seen = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8, "SECOND": 0.1},
        ["FIRST draft of the post.", "SECOND draft of the post."],
    )
    write, fix = seen["prompts"]
    assert _ORIGINAL in seen["notes"][0]
    assert "a fact from the post" in write and "ORIGINAL" not in write
    assert "reason about FIRST" in fix and "1. FIRST draft of the post." in fix
    assert "voice" not in write.lower()  # nothing was asked, so nothing is invented


@pytest.mark.asyncio
async def test_voice_and_author_guidance_reach_the_rewriter(run_rewrite) -> None:
    _, seen = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1},
        ["FIRST draft of the post."],
        custom_voice_instructions="I never use exclamation marks.",
        voice="business_minus_buzzwords",
        max_iterations=1,
    )
    assert "Professional but specific." in seen["prompts"][0]
    assert "I never use exclamation marks." in seen["prompts"][0]


_HOOK = "ORIGINAL hook, isn't it? 🤔"


@pytest.mark.asyncio
async def test_the_hook_is_never_changed(run_rewrite) -> None:
    """Neither the writing call nor the fixing call may touch the first paragraph."""
    body, seen = await run_rewrite(
        {"SECOND": 0.1, "FIRST": 0.8, "ORIGINAL": 0.9},
        [
            "FIRST draft of the rest.",
            '{"edits": [{"i": 1, "text": "Another hook."}, {"i": 2, "text": "SECOND draft."}]}',
        ],
        text=f"{_HOOK}\n\nThe rest of the post with 2024 in it.",
    )
    write, fix = seen["prompts"]
    assert _HOOK in seen["notes"][0] and _HOOK in write
    assert "The rest of the post" not in write
    assert "ORIGINAL" not in fix.split("SENTENCES TO REPLACE:")[1]
    assert body["rewritten_text"] == f"{_HOOK}\n\nSECOND draft."
    assert "The opening is unchanged" in body["changes"]


@pytest.mark.asyncio
async def test_a_hook_repeated_by_the_model_is_not_doubled(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"FIRST": 0.1, "ORIGINAL": 0.9},
        [f"{_HOOK}\n\nFIRST draft of the rest."],
        text=f"{_HOOK}\n\nThe rest of the post.",
        max_iterations=1,
    )
    assert body["rewritten_text"] == f"{_HOOK}\n\nFIRST draft of the rest."


@pytest.mark.asyncio
async def test_inline_code_is_asked_for_once(run_rewrite) -> None:
    """Listed both as a placeholder and by name, it came back twice: `this` (`this`)."""
    _, seen = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1},
        ["FIRST draft about __AIDETECT_INLINE_0__."],
        text="ORIGINAL text about `this` in 2024.",
        max_iterations=1,
    )
    assert "`this`" not in seen["notes"][0]
    assert "__AIDETECT_INLINE_0__; 2024" in seen["notes"][0]


@pytest.mark.asyncio
async def test_a_draft_that_lost_a_number_is_not_preferred(run_rewrite) -> None:
    body, seen = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1, "SECOND": 0.4},
        ["FIRST draft without it.", "SECOND draft: 45% faster."],
        text="ORIGINAL text: the release got 45% faster.",
        target_ai_probability=0.3,
    )
    assert "LOST FACTS: 45" in seen["prompts"][1]  # a good score alone does not end the work
    assert body["rewritten_text"] == "SECOND draft: 45% faster."
    assert "45" not in body["preserved_note"]


@pytest.mark.asyncio
async def test_a_lost_number_is_reported(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.1},
        ["FIRST draft without it."],
        text="ORIGINAL text: the release got 45% faster.",
        max_iterations=1,
    )
    assert "Everything except: 45" in body["preserved_note"]


@pytest.mark.asyncio
async def test_a_draft_with_a_lost_link_is_never_returned(run_rewrite) -> None:
    source = "ORIGINAL text, details at https://example.com/a?b=1."
    drafts = ["FIRST draft without the link.", "SECOND draft, see __AIDETECT_URL_0__."]
    scores = {"ORIGINAL": 0.9, "FIRST": 0.1, "SECOND": 0.6}
    body, _ = await run_rewrite(scores, drafts, text=source)
    assert body["rewritten_text"] == "SECOND draft, see https://example.com/a?b=1."
    await run_rewrite(scores, drafts[:1], text=source, max_iterations=1, status=503)


def test_default_target_matches_the_verdict() -> None:
    """Reaching the default goal and being called human must mean the same thing."""
    target = rewriter_module._default_target("en")
    assert _verdict_for(target) == "likely_human"
    assert _verdict_for(target + 0.01) == "uncertain"
    russian = rewriter_module._default_target("ru")
    assert _verdict_for(russian) == "human"
    assert _verdict_for(russian + 0.01) == "likely_human"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "target", "rounds", "reached"),
    [
        (_ORIGINAL, None, 0, True),  # 0.40 is fine for English
        (_ORIGINAL_RU, None, 2, True),  # Russian goes on until it is under 0.30
        (_ORIGINAL_RU, 0.45, 0, True),  # an explicit goal wins over the language
    ],
)
async def test_default_target_depends_on_the_language(
    run_rewrite, text, target, rounds, reached
) -> None:
    body, seen = await run_rewrite(
        {"ORIGINAL": 0.4, "FIRST": 0.35, "SECOND": 0.2},
        ["FIRST draft of the post.", "SECOND draft of the post."],
        text=text,
        target_ai_probability=target,
    )
    assert len(seen["rewriter"]) == rounds
    assert body["target_reached"] is reached


@pytest.mark.asyncio
async def test_unreached_russian_target_returns_the_best_rewrite(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.8, "FIRST": 0.35, "SECOND": 0.42},
        ["FIRST draft of the post.", "SECOND draft of the post."],
        text=_ORIGINAL_RU,
        target_ai_probability=None,
    )
    assert body["rewritten_text"].startswith("FIRST")
    assert body["target_reached"] is False


@pytest.mark.asyncio
async def test_rewriter_refusal_does_not_ask_to_try_again(run_rewrite) -> None:
    body, _ = await run_rewrite({"ORIGINAL": 0.9}, [_REFUSED], status=422)
    assert "Trying again will not help" in body["detail"]


@pytest.mark.asyncio
async def test_refusal_in_a_later_round_keeps_the_checked_rewrite(run_rewrite) -> None:
    body, _ = await run_rewrite(
        {"ORIGINAL": 0.9, "FIRST": 0.8}, ["FIRST draft of the post.", _REFUSED]
    )
    assert body["rewritten_text"].startswith("FIRST")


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
@pytest.mark.parametrize("reply", [None, "[]", '{"text": ["a"]}', '{"text": " "}'])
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
        json={"text": draft, "mode": "fast"},
    )
    body = resp.json()
    assert body["metadata"]["cached"] is True
    assert body["evidence"]["spans"]


@pytest.mark.asyncio
async def test_language_reaches_every_check(client, auth_headers, monkeypatch) -> None:
    seen: list[str] = []
    original_run = rewriter_module.Orchestrator.run

    async def spy(self, req, idempotency_key):
        seen.append(req.language)
        return await original_run(self, req, idempotency_key)

    async def fake_judge(settings, model, system_prompt, user_prompt, schema, *, effort=None):
        payload = {"ai_probability": 90, "reason": ""}
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}

    async def fake_rewriter(settings, model, system_prompt, user_prompt, schema):
        reply = {"notes": ["a fact"], "register": "", "text": "FIRST draft."}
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
        await rewriter_module._call_rewriter(cfg.get_settings(), "m", "s", "u", {})
    assert calls["n"] == attempts


@pytest.mark.asyncio
async def test_rewriter_request_suits_reasoning_models(monkeypatch) -> None:
    sent: dict = {}

    async def fake_post(self, url, *, json, headers):
        sent.update(json)
        return httpx.Response(200, json={"choices": []}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    settings = cfg.get_settings()
    await rewriter_module._call_rewriter(settings, settings.llm_rewriter_model, "s", "u", {})
    assert sent["reasoning"] == {"effort": "low"}
    assert sent["max_tokens"] >= 8000
    assert "temperature" not in sent  # rejected or ignored by current Claude models
