"""Layer C: LLM judge via OpenRouter.

Asks one direct question, "who wrote this text?", and returns the answer as an
AI-likeness score (0..1). A second, cheaper call scores single sentences; those
scores only drive highlights, never the overall score. Without an
OpenRouter key the judge returns a neutral 0.5 with an explanatory error message.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import tenacity
import yaml

from aidetect.config import Settings
from aidetect.schemas.detection import LLMJudgeSignal, SentenceScore
from aidetect.services.signals.statistical import _SENT_SPLIT_RE

logger = logging.getLogger(__name__)

_PROMPTS_PATH_TPL = Path(__file__).resolve().parents[2] / "rubric" / "{ver}" / "prompts.yaml"
_TRUNCATE_TO = 6000  # ~1500 tokens
_DEADLINE_SEC = 25.0  # whole judge step, retries included; the UI gives up after 30 s
_NEUTRAL_SCORE = 0.5
_MAX_SENTENCES = 25
_MIN_SENT_CHARS = 12
_MAX_OUTPUT_TOKENS = 4000  # reasoning models also spend this on thinking; 1500 cut the JSON
_JUDGE_EFFORT = "low"  # the level the judge prompt was measured at
# Highlights need "high": at "low" the same prompt cannot tell the two apart (December 2026).
_SENTENCE_EFFORT = "high"
_SENTENCE_DEADLINE_SEC = 20.0  # inside _DEADLINE_SEC: slow highlights must not cost the score
_REFUSED = "refused by the model"


class JudgeUnavailableError(Exception):
    """The holistic judge gave no usable answer, so there is no score to report."""


class TextRefusedError(JudgeUnavailableError):
    """The model's safety rules block this text; a retry gives the same answer."""


def is_refusal(raw: dict[str, Any]) -> bool:
    """OpenRouter reports a safety refusal as HTTP 200 without any content."""
    choice = raw["choices"][0]
    return choice.get("finish_reason") == "content_filter" or bool(
        choice["message"].get("refusal")
    )


def _judge_error(error: str) -> JudgeUnavailableError:
    return TextRefusedError(error) if error == _REFUSED else JudgeUnavailableError(error)


@lru_cache(maxsize=4)
def _load_prompts(version: str) -> dict[str, Any]:
    path = Path(str(_PROMPTS_PATH_TPL).format(ver=version))
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _truncate(text: str, limit: int = _TRUNCATE_TO) -> str:
    if len(text) <= limit:
        return text
    half = (limit - 60) // 2
    return f"{text[:half]}\n[... truncated {len(text) - 2 * half} chars ...]\n{text[-half:]}"


_JUDGE_SCHEMA: dict[str, Any] = {
    "name": "authorship_verdict",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "ai_probability": {"type": "integer"},
            "reason": {"type": "string"},
        },
        "required": ["ai_probability", "reason"],
        "additionalProperties": False,
    },
}


def _parse_content(content: str) -> dict[str, Any]:
    """Parse JSON from message content; tolerate ```json fences."""
    s = content.strip()
    if s.startswith("```"):
        s = s.split("```", 2)[1]
        if s.startswith("json"):
            s = s[4:]
        s = s.strip()
        if s.endswith("```"):
            s = s[:-3].strip()
    parsed = json.loads(s)
    if not isinstance(parsed, dict):
        raise TypeError("reply is not a JSON object")
    return parsed


@tenacity.retry(
    wait=tenacity.wait_exponential(multiplier=1, min=1, max=4),
    stop=tenacity.stop_after_attempt(2),
    retry=tenacity.retry_if_exception_type(httpx.NetworkError),
    reraise=True,
)
async def _call_openrouter(
    settings: Settings,
    model: str,
    system_prompt: str,
    user_prompt: str,
    schema: dict[str, Any],
    *,
    effort: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": _MAX_OUTPUT_TOKENS,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_schema", "json_schema": schema},
        # Current models reject a custom temperature; effort is their control.
        "reasoning": {"effort": effort},
    }
    headers = {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://aidetect.local",
        "X-Title": "AIDetect",
    }
    async with httpx.AsyncClient(timeout=settings.llm_judge_timeout_sec) as client:
        resp = await client.post(
            f"{settings.openrouter_base_url.rstrip('/')}/chat/completions",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()


def _ai_probability(parsed: dict[str, Any]) -> float | None:
    """The 0..100 integer from the reply as 0..1, or None when it is unusable.

    Anything but an integer is refused: 0.87 could mean 87% or 0.87%.
    """
    value = parsed.get("ai_probability")
    if type(value) is not int or not 0 <= value <= 100:
        return None
    return value / 100


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT_RE.split(text) if s.strip()]


def _select_sentences(sentences: list[str], limit: int = _MAX_SENTENCES) -> list[str]:
    """Return up to `limit` sentences, dropping noise and fitting middle-out if too many."""
    cleaned = [s for s in sentences if len(s) >= _MIN_SENT_CHARS]
    if len(cleaned) <= limit:
        return cleaned
    half = limit // 2
    return cleaned[:half] + cleaned[-(limit - half):]


def _build_sentence_user_message(sentences: list[str], instructions: str) -> str:
    numbered = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(sentences))
    return f"{instructions.strip()}\n\nSENTENCES:\n{numbered}"


def _build_sentence_schema(num_sentences: int) -> dict[str, Any]:
    # NOTE: Bedrock-routed providers reject minItems/maxItems > 1 on arrays —
    # length is enforced post-parse in `_aggregate_sentence_scores`.
    return {
        "name": "sentence_judge",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "sentences": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "i": {"type": "integer"},
                            "score": {"type": "number"},
                            "reason": {"type": "string"},
                        },
                        "required": ["i", "score", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["sentences"],
            "additionalProperties": False,
        },
    }


def _aggregate_sentence_scores(
    parsed: dict[str, Any], sentences: list[str]
) -> tuple[list[SentenceScore], dict[str, float]] | None:
    items = parsed.get("sentences")
    if not isinstance(items, list):
        return None
    by_idx: dict[int, dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            idx = int(it.get("i"))
            score = float(it.get("score"))
        except (TypeError, ValueError):
            continue
        if 1 <= idx <= len(sentences):
            by_idx[idx] = {"score": score, "reason": it.get("reason")}

    import statistics as _stats

    out: list[SentenceScore] = []
    ai_scores: list[float] = []
    for i, text in enumerate(sentences, start=1):
        item = by_idx.get(i)
        if item is None:
            continue
        # The prompt asks for human-likeness; everything downstream uses AI-likeness.
        ai = max(0.0, min(1.0, 1.0 - item["score"]))
        out.append(
            SentenceScore(
                index=i,
                text=text,
                score=round(ai, 4),
                reason=item.get("reason"),
            )
        )
        ai_scores.append(ai)
    if len(ai_scores) != len(sentences):
        return None  # the prompt asks for every sentence; a partial median would mislead
    aggregate = {
        "count": len(ai_scores),
        "mean": round(sum(ai_scores) / len(ai_scores), 4),
        "median": round(_stats.median(ai_scores), 4),
        "max": round(max(ai_scores), 4),
        "fraction_ai_like": round(sum(1 for x in ai_scores if x >= 0.5) / len(ai_scores), 4),
    }
    return out, aggregate


async def _run_holistic(
    settings: Settings, text: str, mode: str, trace: Any | None = None
) -> tuple[float, str | None, str | None, dict[str, int] | None]:
    model = settings.model_for_mode(mode)
    prompts = _load_prompts(settings.rubric_version)
    system_prompt = (prompts.get("judge") or "").strip()
    if not system_prompt:
        return _NEUTRAL_SCORE, None, "judge prompt missing", None

    user_prompt = f"<text>\n{_truncate(text)}\n</text>"

    # Open a Langfuse generation for this OpenRouter call so the
    # provider, prompt, output and token usage show up under the
    # detection trace. When tracing is disabled `trace` is a _NoopTrace
    # and .generation()/.end() are cheap no-ops.
    generation = None
    if trace is not None:
        try:
            generation = trace.generation(
                name="llm_judge.holistic",
                model=model,
                input={"system": system_prompt, "user": user_prompt},
                metadata={"mode": mode, "rubric_version": settings.rubric_version},
            )
        except Exception:  # observability never breaks the request
            generation = None

    try:
        raw = await _call_openrouter(
            settings, model, system_prompt, user_prompt, _JUDGE_SCHEMA, effort=_JUDGE_EFFORT
        )
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "[llm_judge:holistic] HTTP %s: %s", exc.response.status_code, exc.response.text[:300]
        )
        _end_generation(generation, output=None, level="ERROR",
                        status_message=f"HTTP {exc.response.status_code}")
        return _NEUTRAL_SCORE, None, f"OpenRouter HTTP {exc.response.status_code}", None
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        logger.warning("[llm_judge:holistic] %s", exc)
        _end_generation(generation, output=None, level="ERROR",
                        status_message=exc.__class__.__name__)
        return _NEUTRAL_SCORE, None, f"network: {exc.__class__.__name__}", None
    try:
        if is_refusal(raw):
            _end_generation(generation, output=None, level="ERROR", status_message=_REFUSED)
            return _NEUTRAL_SCORE, None, _REFUSED, None
        content = raw["choices"][0]["message"]["content"]
        parsed = _parse_content(content)
    except (KeyError, IndexError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        _end_generation(generation, output=None, level="ERROR",
                        status_message=f"unparsable: {exc.__class__.__name__}")
        return _NEUTRAL_SCORE, None, f"unparsable: {exc.__class__.__name__}", None

    ai_score = _ai_probability(parsed)
    if ai_score is None:
        _end_generation(
            generation, output=parsed, level="WARNING", status_message="no ai_probability"
        )
        return _NEUTRAL_SCORE, None, "no ai_probability", None
    summary = parsed.get("reason") if isinstance(parsed.get("reason"), str) else None
    usage = _extract_usage(raw.get("usage"))
    _end_generation(generation, output=parsed, usage=usage)
    return ai_score, summary, None, usage


def _extract_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = raw.get(k)
        if isinstance(v, int):
            out[k] = v
    return out or None


def _end_generation(
    generation: Any | None,
    *,
    output: Any | None,
    usage: dict[str, int] | None = None,
    level: str | None = None,
    status_message: str | None = None,
) -> None:
    """Finalise a Langfuse generation, ignoring all errors.

    Maps OpenRouter usage keys to Langfuse's `usage_details` (input/output/total)
    so cost dashboards work out of the box.
    """
    if generation is None:
        return
    kwargs: dict[str, Any] = {"output": output}
    if usage:
        usage_details: dict[str, int] = {}
        if "prompt_tokens" in usage:
            usage_details["input"] = usage["prompt_tokens"]
        if "completion_tokens" in usage:
            usage_details["output"] = usage["completion_tokens"]
        if "total_tokens" in usage:
            usage_details["total"] = usage["total_tokens"]
        if usage_details:
            kwargs["usage_details"] = usage_details
    if level is not None:
        kwargs["level"] = level
    if status_message is not None:
        kwargs["status_message"] = status_message
    with contextlib.suppress(Exception):
        generation.end(**kwargs)


async def _run_sentence(
    settings: Settings, text: str, mode: str, trace: Any | None = None
) -> tuple[
    list[SentenceScore] | None, dict[str, float] | None, str | None, dict[str, int] | None
]:
    model = settings.llm_sentence_model
    prompts = _load_prompts(settings.rubric_version)
    sect = prompts.get("sentence_judge") or {}
    system_prompt = (sect.get("system") or "").strip()
    instructions = (sect.get("instructions") or "").strip()
    if not system_prompt or not instructions:
        return None, None, "sentence_judge prompt missing", None

    sentences = _select_sentences(_split_sentences(text))
    if len(sentences) < 3:
        return None, None, None, None  # expected for short texts, not a failure

    user_prompt = _build_sentence_user_message(sentences, instructions)
    schema = _build_sentence_schema(len(sentences))

    generation = None
    if trace is not None:
        try:
            generation = trace.generation(
                name="llm_judge.sentence",
                model=model,
                input={"system": system_prompt, "user": user_prompt},
                metadata={
                    "mode": mode,
                    "rubric_version": settings.rubric_version,
                    "sentence_count": len(sentences),
                },
            )
        except Exception:
            generation = None

    try:
        async with asyncio.timeout(_SENTENCE_DEADLINE_SEC):
            raw = await _call_openrouter(
                settings, model, system_prompt, user_prompt, schema, effort=_SENTENCE_EFFORT
            )
    except TimeoutError:
        _end_generation(generation, output=None, level="ERROR", status_message="timed out")
        return None, None, "sentence: timed out", None
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "[llm_judge:sent] HTTP %s: %s", exc.response.status_code, exc.response.text[:300]
        )
        _end_generation(generation, output=None, level="ERROR",
                        status_message=f"HTTP {exc.response.status_code}")
        return None, None, f"sentence: OpenRouter HTTP {exc.response.status_code}", None
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        logger.warning("[llm_judge:sent] %s", exc)
        _end_generation(generation, output=None, level="ERROR",
                        status_message=exc.__class__.__name__)
        return None, None, f"sentence: network: {exc.__class__.__name__}", None
    try:
        content = raw["choices"][0]["message"]["content"]
        parsed = _parse_content(content)
    except (KeyError, IndexError, json.JSONDecodeError, TypeError, AttributeError) as exc:
        _end_generation(generation, output=None, level="ERROR",
                        status_message=f"unparsable: {exc.__class__.__name__}")
        return None, None, f"sentence: unparsable: {exc.__class__.__name__}", None

    res = _aggregate_sentence_scores(parsed, sentences)
    if res is None:
        _end_generation(generation, output=parsed, level="WARNING",
                        status_message="incomplete reply")
        return None, None, "sentence: incomplete reply", None
    sentence_scores, aggregate = res
    usage = _extract_usage(raw.get("usage"))
    _end_generation(generation, output={"aggregate": aggregate}, usage=usage)
    return sentence_scores, aggregate, None, usage


async def compute_llm_judge(
    text: str, mode: str, settings: Settings, trace: Any | None = None
) -> LLMJudgeSignal:
    model = settings.model_for_mode(mode)

    if not settings.openrouter_api_key:
        return LLMJudgeSignal(
            score=_NEUTRAL_SCORE,
            model="(disabled)",
            summary=None,
            error="OPENROUTER_API_KEY not configured — LLM judge skipped",
        )

    if not text or not text.strip():
        return LLMJudgeSignal(
            score=_NEUTRAL_SCORE, model=model, summary=None, error="empty text"
        )

    if mode == "fast":
        try:
            async with asyncio.timeout(_DEADLINE_SEC):
                ai_score, summary, error, usage = await _run_holistic(
                    settings, text, mode, trace=trace
                )
        except TimeoutError as exc:
            raise JudgeUnavailableError("timed out") from exc
        if error:
            raise _judge_error(error)
        return LLMJudgeSignal(
            score=round(ai_score, 4),
            model=model,
            summary=summary,
            usage=usage,
        )

    try:
        async with asyncio.timeout(_DEADLINE_SEC):
            holistic_result, sentence_result = await asyncio.gather(
                _run_holistic(settings, text, mode, trace=trace),
                _run_sentence(settings, text, mode, trace=trace),
            )
    except TimeoutError as exc:
        raise JudgeUnavailableError("timed out") from exc

    ai_score, summary, h_error, h_usage = holistic_result
    sentence_scores, aggregate, s_error, s_usage = sentence_result
    if h_error:
        raise _judge_error(h_error)

    combined_usage: dict[str, int] | None = None
    for u in (h_usage, s_usage):
        if not u:
            continue
        combined_usage = combined_usage or {}
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            v = u.get(k)
            if isinstance(v, int):
                combined_usage[k] = combined_usage.get(k, 0) + v

    return LLMJudgeSignal(
        score=round(ai_score, 4),
        model=model,
        summary=summary,
        error=s_error,
        sentence_scores=sentence_scores,
        sentence_aggregate=aggregate,
        usage=combined_usage,
    )
