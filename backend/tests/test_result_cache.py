"""What /v1/detections and the share endpoints do with judge failures and cached results."""
from __future__ import annotations

import json

import httpx
import pytest

from aidetect import config as cfg
from aidetect.services.signals import llm_judge as llm_judge_module

_LONG_TEXT = (
    "We moved the build to a bigger runner last week. "
    "It cut the wait from nine minutes to four. "
    "Nobody has complained about the queue since then."
)
_SHORT_TEXT = "We moved the build to a bigger runner last week."
_INTERNAL = {"X-API-Key": "test-token-12345"}


class _FakeJudge:
    """Scores everything as human; `down` kinds raise 503, `refuses` mimics a safety refusal."""

    def __init__(self) -> None:
        self.calls = 0
        self.down: set[str] = set()
        self.refuses = False
        self.human_likeness = [0.9, 0.9, 0.9]  # per sentence

    async def __call__(self, settings, model, system_prompt, user_prompt, schema, *, effort=None):
        self.calls += 1
        kind = "sentence" if "SENTENCES" in user_prompt else "holistic"
        if kind in self.down:
            request = httpx.Request("POST", "https://openrouter.test")
            raise httpx.HTTPStatusError(
                "down", request=request, response=httpx.Response(503, request=request)
            )
        if self.refuses:
            message = {"content": None, "refusal": "Cyber safeguards flagged this message."}
            return {"choices": [{"finish_reason": "content_filter", "message": message}]}
        if kind == "sentence":
            payload: dict = {
                "sentences": [
                    {"i": i, "score": score, "reason": "plain"}
                    for i, score in enumerate(self.human_likeness, start=1)
                ]
            }
        else:
            payload = {"ai_probability": 10, "reason": "reads human"}
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}


@pytest.fixture
def judge(monkeypatch) -> _FakeJudge:
    fake = _FakeJudge()
    monkeypatch.setattr(llm_judge_module, "_call_openrouter", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg.get_settings.cache_clear()
    return fake


async def _detect(client, headers, text: str = _LONG_TEXT, **body) -> dict:
    resp = await client.post(
        "/v1/detections", headers=headers, json={"text": text, "mode": "balanced", **body}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_only_clearly_ai_like_sentences_are_highlighted(client, auth_headers, judge) -> None:
    judge.human_likeness = [0.45, 0.35, 0.1]
    body = await _detect(client, auth_headers)
    spans = [s for s in body["evidence"]["spans"] if s["type"] == "sentence_ai"]
    assert [(_LONG_TEXT[s["start"]:s["end"]][:9], s["severity"]) for s in spans] == [
        ("It cut th", "medium"), ("Nobody ha", "high"),
    ]


# ── Judge failures ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_judge_outage_is_an_error_and_is_retried(client, auth_headers, judge) -> None:
    headers = {**auth_headers, "Idempotency-Key": "retry-me"}
    judge.down = {"holistic"}
    resp = await client.post(
        "/v1/detections", headers=headers, json={"text": _LONG_TEXT, "mode": "balanced"}
    )
    assert resp.status_code == 503
    assert "try again" in resp.json()["detail"]

    judge.down = set()
    assert (await _detect(client, headers))["metadata"]["cached"] is False
    assert (await _detect(client, headers))["metadata"]["cached"] is True


@pytest.mark.asyncio
async def test_judge_outage_creates_no_share_link(client, auth_headers, judge) -> None:
    judge.down = {"holistic"}
    share = await client.post(
        "/v1/share", headers=auth_headers, json={"input_text": _LONG_TEXT, "mode": "balanced"}
    )
    assert share.status_code == 503
    link = await client.post("/v1/share/detect-link", headers=_INTERNAL, json={"text": _LONG_TEXT})
    assert link.status_code == 503


@pytest.mark.asyncio
async def test_judge_outage_refunds_the_trial(client, auth_headers, judge) -> None:
    share = await client.post(
        "/v1/share", headers=auth_headers, json={"input_text": _LONG_TEXT, "mode": "balanced"}
    )
    token = share.json()["token"]
    judge.down = {"holistic"}
    trial = await client.post(f"/v1/share/{token}/trial", json={"text": "Another text. " * 3})
    assert trial.status_code == 503
    assert (await client.get(f"/v1/share/{token}")).json()["trial_used"] == 0


@pytest.mark.asyncio
async def test_refused_text_gets_its_own_message(client, auth_headers, judge) -> None:
    """A retry gives the same answer, so the user must not be told to try again."""
    share = await client.post(
        "/v1/share", headers=auth_headers, json={"input_text": _LONG_TEXT, "mode": "balanced"}
    )
    token = share.json()["token"]
    judge.refuses = True
    text = "Another text. " * 3
    replies = [
        await client.post("/v1/detections", headers=auth_headers, json={"text": text}),
        await client.post("/v1/rewrite", headers=auth_headers, json={"text": text}),
        await client.post("/v1/share/detect-link", headers=_INTERNAL, json={"text": text}),
        await client.post(f"/v1/share/{token}/trial", json={"text": text}),
    ]
    assert [r.status_code for r in replies] == [422] * 4
    assert all("Trying again will not help" in r.json()["detail"] for r in replies)
    assert (await client.get(f"/v1/share/{token}")).json()["trial_used"] == 0


@pytest.mark.asyncio
async def test_partial_result_is_served_but_not_cached(client, auth_headers, judge) -> None:
    judge.down = {"sentence"}
    partial = await _detect(client, auth_headers)
    assert partial["signals"]["llm_judge"]["score"] == pytest.approx(0.1)
    assert "503" in partial["signals"]["llm_judge"]["error"]

    judge.down = set()
    retried = await _detect(client, auth_headers)
    assert retried["metadata"]["cached"] is False
    assert retried["signals"]["llm_judge"]["error"] is None


# ── Cache key ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_short_text_is_cached(client, auth_headers, judge) -> None:
    """Skipping the per-sentence judge on short texts is expected, not a failure."""
    first = await _detect(client, auth_headers, _SHORT_TEXT)
    assert first["signals"]["llm_judge"]["error"] is None
    assert (await _detect(client, auth_headers, _SHORT_TEXT))["metadata"]["cached"] is True


@pytest.mark.asyncio
async def test_changing_judge_model_misses_cache(
    client, auth_headers, judge, monkeypatch
) -> None:
    await _detect(client, auth_headers)
    monkeypatch.setenv("LLM_JUDGE_MODEL_BALANCED", "vendor/new-judge")
    cfg.get_settings.cache_clear()

    second = await _detect(client, auth_headers)
    assert second["metadata"]["cached"] is False
    assert second["signals"]["llm_judge"]["model"] == "vendor/new-judge"


@pytest.mark.asyncio
async def test_result_without_api_key_is_not_reused_once_key_is_set(
    client, auth_headers, judge, monkeypatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    cfg.get_settings.cache_clear()
    assert (await _detect(client, auth_headers))["signals"]["llm_judge"]["model"] == "(disabled)"

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg.get_settings.cache_clear()
    assert (await _detect(client, auth_headers))["metadata"]["cached"] is False


@pytest.mark.asyncio
async def test_language_changes_the_result_so_it_is_part_of_the_key(
    client, auth_headers, judge
) -> None:
    """Pattern rules are filtered by language, so `ru` must not be served for `en`."""
    text = "Let's dive into this game-changer. " + _LONG_TEXT
    as_ru = await _detect(client, auth_headers, text, language="ru")
    as_en = await _detect(client, auth_headers, text, language="en")
    assert as_en["metadata"]["cached"] is False
    assert as_en["request"]["language_detected"] == "en"
    assert len(as_en["signals"]["patterns"]["matches"]) > len(
        as_ru["signals"]["patterns"]["matches"]
    )


# ── Options are a view on one cached result ─────────────────────────

_FULL = {"include_signals": True, "include_evidence": True}
_BARE = {"include_signals": False, "include_evidence": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [(_FULL, _BARE), (_BARE, _FULL)])
@pytest.mark.parametrize("extra", [{}, {"Idempotency-Key": "same"}])
async def test_options_do_not_leak_between_requests(
    client, auth_headers, judge, order, extra
) -> None:
    text = "Let's dive into this game-changer. " + _LONG_TEXT.split(". ")[0] + ". Then we left it."
    for options in order:
        body = await _detect(client, {**auth_headers, **extra}, text, options=options)
        for key in ("signals", "evidence"):
            assert (body[key] is not None) is options["include_signals"], key
    assert judge.calls == 2  # one holistic + one per-sentence call for both requests
