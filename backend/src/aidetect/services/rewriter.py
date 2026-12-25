"""AI -> human rewriter.

Pipeline:
  1. Run /v1/detections logic to score the input (Layer A + B + C).
  2. If already below target — return as-is.
  3. Build a rewrite prompt that bundles:
       - the original text
       - the matched banned phrases + their suggestions
       - the top-N AI-like sentences with reasons (from sentence-level judge)
       - the requested voice preset
       - the "preserve" list (facts / numbers / code / urls)
  4. Call OpenRouter, parse strict-JSON output.
  5. Audit: re-run detection on the rewritten text.
  6. If still above target and we have iterations left → repeat step 3.
  7. Return the checked rewrite with the lowest AI-probability, not simply the
     last one. No checked rewrite within the deadline is an error.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import tenacity
import yaml

from aidetect.config import Settings
from aidetect.schemas.detection import (
    DetectionRequest,
    DetectionResponse,
    DetectionResultBlock,
)
from aidetect.schemas.rewrite import (
    IterationDiagnostic,
    RewriteRequest,
    RewriteResponse,
    RewriteUsage,
)
from aidetect.services.observability import get_observer
from aidetect.services.orchestrator import Orchestrator
from aidetect.services.signals.llm_judge import (
    JudgeUnavailableError,
    TextRefusedError,
    is_refusal,
)

logger = logging.getLogger(__name__)

_PROMPTS_PATH_TPL = Path(__file__).resolve().parents[1] / "rubric" / "{ver}" / "prompts.yaml"
_REWRITE_TIMEOUT = 45.0
_DEADLINE_SEC = 80.0  # whole rewrite, checks included; the UI gives up after 90 s
_DEFAULT_TARGET = 0.49  # just under the 0.5 verdict cut-off
# Russian AI texts score lower: from 0.27, while 74 texts by people stayed at 0.10 or less
# (December 2026). The page offers a rewrite from the same 0.30.
_DEFAULT_TARGET_RU = 0.29


def _default_target(language: str | None) -> float:
    return _DEFAULT_TARGET_RU if language == "ru" else _DEFAULT_TARGET


def _load_rewrite_prompts(version: str) -> dict[str, Any]:
    path = Path(str(_PROMPTS_PATH_TPL).format(ver=version))
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("rewrite") or {}


def _rewrite_schema() -> dict[str, Any]:
    return {
        "name": "rewriter",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                # Generated in this order: the text is written from the notes.
                "notes": {"type": "array", "items": {"type": "string"}},
                "rewritten_text": {"type": "string"},
                "changes": {"type": "array", "items": {"type": "string"}},
                "preserved": {"type": "string"},
            },
            "required": ["notes", "rewritten_text", "changes", "preserved"],
            "additionalProperties": False,
        },
    }


def _strip_code_blocks_placeholders(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace fenced code, inline code and URLs with placeholders.

    The LLM is told to keep placeholders verbatim, and we restore them
    after the rewrite. This guarantees code / links survive untouched.
    """
    saved: list[tuple[str, str]] = []

    def _save(prefix: str, content: str) -> str:
        token = f"__AIDETECT_{prefix}_{len(saved)}__"
        saved.append((token, content))
        return token

    s = text
    s = re.sub(r"```[\s\S]*?```", lambda m: _save("CODE", m.group(0)), s)
    s = re.sub(r"`[^`\n]+`", lambda m: _save("INLINE", m.group(0)), s)
    s = re.sub(r"https?://\S+", lambda m: _save("URL", m.group(0)), s)
    return s, saved


def _restore_placeholders(text: str, saved: list[tuple[str, str]]) -> str:
    out = text
    for token, content in saved:
        out = out.replace(token, content)
    return out


def _build_user_prompt(
    text_with_placeholders: str,
    detection: DetectionResponse,
    voice_block: str,
    preserve_note: str,
    custom_voice: str | None,
) -> str:
    judge = detection.signals.llm_judge if detection.signals else None
    parts = [
        f"The reader's reason: {(judge and judge.summary) or 'not given'}",
        f"Keep unchanged: {preserve_note}",
    ]
    if voice_block:
        parts.append(f"Target voice:\n{voice_block.strip()}")
    if custom_voice:
        parts.append(f"Guidance from the author:\n{custom_voice.strip()}")
    parts.append(f"=== SOURCE ===\n{text_with_placeholders}\n=== END ===")
    return "\n\n".join(parts)


@tenacity.retry(
    wait=tenacity.wait_exponential(multiplier=1, min=1, max=4),
    stop=tenacity.stop_after_attempt(2),
    retry=tenacity.retry_if_exception_type(httpx.NetworkError),
    reraise=True,
)
async def _call_rewriter(
    settings: Settings,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> dict[str, Any]:
    body = {
        "model": model,
        # Reasoning tokens count towards max_tokens, so keep effort low and leave room.
        "max_tokens": 8000,
        "reasoning": {"effort": "low"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_schema", "json_schema": _rewrite_schema()},
    }
    headers = {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://aidetect.local",
        "X-Title": "AIDetect-rewriter",
    }
    async with httpx.AsyncClient(timeout=_REWRITE_TIMEOUT) as client:
        resp = await client.post(
            f"{settings.openrouter_base_url.rstrip('/')}/chat/completions",
            json=body,
            headers=headers,
        )
        resp.raise_for_status()
        return resp.json()


def _parse_content(content: str) -> dict[str, Any]:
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


def _verdict_from_detection(det: DetectionResponse) -> str:
    return det.result.verdict


def _end_gen(
    generation: Any | None,
    *,
    output: Any | None,
    usage: dict[str, int] | None = None,
    level: str | None = None,
    status_message: str | None = None,
) -> None:
    """Finalise a Langfuse generation; safe to call with None or on errors."""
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


async def _detect(
    orchestrator: Orchestrator, text: str, mode: str, language: str
) -> DetectionResponse:
    req = DetectionRequest(
        text=text,
        mode=mode,  # type: ignore[arg-type]
        language=language,
        options={  # type: ignore[arg-type]
            "include_signals": True,
            "include_evidence": False,
            "include_rubric_scores": False,
            "chunk_strategy": "auto",
        },
    )
    return await orchestrator.run(req, idempotency_key=None)


class Rewriter:
    def __init__(self, settings: Settings, orchestrator: Orchestrator) -> None:
        self.settings = settings
        self.orchestrator = orchestrator

    async def rewrite(self, req: RewriteRequest) -> RewriteResponse:
        started = time.perf_counter()
        deadline = asyncio.get_running_loop().time() + _DEADLINE_SEC
        if not self.settings.openrouter_api_key:
            raise RuntimeError("OPENROUTER_API_KEY is not configured")

        prompts = _load_rewrite_prompts(self.settings.rubric_version)
        system_prompt: str = (prompts.get("system") or "").strip()
        voices: dict[str, str] = prompts.get("voices") or {}
        if not system_prompt:
            raise RuntimeError(
                f"rubric/{self.settings.rubric_version}/prompts.yaml has no 'rewrite' section"
            )

        model = self.settings.llm_rewriter_model
        voice_block = voices.get(req.options.voice or "", "") if req.options.voice else ""
        preserve_note = ", ".join(req.options.preserve)

        # Single Langfuse trace per /v1/rewrite — every iteration's OpenRouter
        # call attaches a nested generation, and we record before/after
        # ai_probability in the final trace.update().
        observer = get_observer()
        text_hash = hashlib.sha256(req.text.encode("utf-8")).hexdigest()
        trace = observer.start_rewrite_trace(
            text_hash=text_hash,
            mode=req.mode,
            voice=req.options.voice,
            target_ai=req.options.target_ai_probability,
            max_iterations=req.options.max_iterations,
        )

        before_det = await _detect(self.orchestrator, req.text, req.mode, req.language)
        iterations: list[IterationDiagnostic] = [
            IterationDiagnostic(
                index=0,
                ai_probability=before_det.result.ai_probability,
                verdict=_verdict_from_detection(before_det),
                summary="initial",
            )
        ]
        before_block = before_det.result
        target = req.options.target_ai_probability
        if target is None:
            target = _default_target(before_det.request.language_detected)

        # Already good enough — no work needed.
        if before_det.result.ai_probability <= target:
            return RewriteResponse(
                id=uuid.uuid4(),
                created_at=datetime.now(UTC),
                rewritten_text=req.text,
                changes=[],
                preserved_note="No rewrite needed — text already below target AI-probability.",
                before=before_block,
                after=before_block,
                iterations=iterations,
                target_reached=True,
                voice=req.options.voice,
                model=model,
                duration_ms=int((time.perf_counter() - started) * 1000),
                usage=RewriteUsage(),
                severity=before_block.severity,
            )

        current_text = req.text
        current_det = before_det
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        all_changes: list[str] = []
        preserved_note_out: str | None = None
        best_text = req.text
        best_det: DetectionResponse | None = None
        best_changes: list[str] = []
        best_preserved_note: str | None = None

        for i in range(1, req.options.max_iterations + 1):
            placeholders_text, saved = _strip_code_blocks_placeholders(current_text)
            user_prompt = _build_user_prompt(
                placeholders_text,
                current_det,
                voice_block,
                preserve_note,
                req.custom_voice_instructions,
            )

            generation: Any = None
            try:
                generation = trace.generation(
                    name=f"rewriter.iter_{i}",
                    model=model,
                    input={"system": system_prompt, "user": user_prompt},
                    metadata={
                        "iteration": i,
                        "current_ai_probability": current_det.result.ai_probability,
                        "target": target,
                    },
                )
            except Exception:
                generation = None

            try:
                async with asyncio.timeout_at(deadline):
                    raw = await _call_rewriter(self.settings, model, system_prompt, user_prompt)
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "[rewriter] HTTP %s: %s",
                    exc.response.status_code,
                    exc.response.text[:300],
                )
                _end_gen(generation, output=None, level="ERROR",
                         status_message=f"HTTP {exc.response.status_code}")
                break
            except (httpx.HTTPError, json.JSONDecodeError, TimeoutError) as exc:
                logger.warning("[rewriter] network error: %r", exc)
                _end_gen(generation, output=None, level="ERROR",
                         status_message=exc.__class__.__name__)
                break

            try:
                if is_refusal(raw):
                    _end_gen(generation, output=None, level="ERROR",
                             status_message="refused by the model")
                    if best_det is None:
                        raise TextRefusedError("refused by the rewriter model")
                    break
                content = raw["choices"][0]["message"]["content"]
                parsed = _parse_content(content)
            except (KeyError, IndexError, json.JSONDecodeError, TypeError, AttributeError) as exc:
                logger.warning("[rewriter] unparsable: %s", exc)
                _end_gen(generation, output=None, level="ERROR",
                         status_message=f"unparsable: {exc.__class__.__name__}")
                break

            new_with_placeholders = parsed.get("rewritten_text")
            if not isinstance(new_with_placeholders, str) or not new_with_placeholders.strip():
                _end_gen(generation, output=parsed, level="WARNING",
                         status_message="empty rewritten_text")
                break
            new_text = _restore_placeholders(new_with_placeholders, saved)

            ch = parsed.get("changes")
            if isinstance(ch, list):
                all_changes.extend(str(c) for c in ch[:6])
            preserved_note_out = parsed.get("preserved") or preserved_note_out

            usage = raw.get("usage") or {}
            iter_usage: dict[str, int] = {}
            for k in usage_total:
                v = usage.get(k)
                if isinstance(v, int):
                    usage_total[k] += v
                    iter_usage[k] = v
            _end_gen(generation, output=parsed, usage=iter_usage or None)

            try:
                async with asyncio.timeout_at(deadline):
                    audit_det = await _detect(
                        self.orchestrator, new_text, req.mode, req.language
                    )
            except (JudgeUnavailableError, TimeoutError) as exc:
                logger.warning("[rewriter] rewrite %d could not be checked: %r", i, exc)
                break
            iterations.append(
                IterationDiagnostic(
                    index=i,
                    ai_probability=audit_det.result.ai_probability,
                    verdict=_verdict_from_detection(audit_det),
                    summary=(audit_det.signals.llm_judge.summary
                            if audit_det.signals and audit_det.signals.llm_judge
                            else None),
                )
            )

            current_text = new_text
            current_det = audit_det
            if (
                best_det is None
                or audit_det.result.ai_probability < best_det.result.ai_probability
            ):
                best_text, best_det = new_text, audit_det
                best_changes = list(all_changes)
                best_preserved_note = preserved_note_out

            if audit_det.result.ai_probability <= target:
                break

        if best_det is None:
            raise RuntimeError("The rewrite could not be completed. Please try again in a minute.")
        after_block: DetectionResultBlock = best_det.result
        target_reached = after_block.ai_probability <= target

        # Finalise the rewrite trace with before/after metrics. The Langfuse UI
        # surfaces this on the trace card so we can scan effectiveness across
        # sessions without opening each one.
        with contextlib.suppress(Exception):
            trace.update(
                output={
                    "target_reached": target_reached,
                    "iterations": len(iterations) - 1,
                    "ai_probability_before": before_block.ai_probability,
                    "ai_probability_after": after_block.ai_probability,
                    "verdict_before": before_block.verdict,
                    "verdict_after": after_block.verdict,
                },
                metadata={
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "total_tokens": usage_total.get("total_tokens", 0),
                },
            )

        return RewriteResponse(
            id=uuid.uuid4(),
            created_at=datetime.now(UTC),
            rewritten_text=best_text,
            changes=best_changes,
            preserved_note=best_preserved_note,
            before=before_block,
            after=after_block,
            iterations=iterations,
            target_reached=target_reached,
            voice=req.options.voice,
            model=model,
            duration_ms=int((time.perf_counter() - started) * 1000),
            usage=RewriteUsage(**usage_total),
            severity=after_block.severity,
        )
