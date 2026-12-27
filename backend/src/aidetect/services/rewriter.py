"""AI -> human rewriter.

Pipeline:
  1. Run /v1/detections logic to score the input (Layer A + B + C).
  2. If already below target — return as-is.
  3. The hook (first paragraph) is set aside and never changes. One call takes bare
     notes from the rest, a second one writes from the notes alone. Code, commands
     and links travel as placeholders.
  4. Check in code that nothing was lost, then re-run detection on the new text.
  5. If still above target and we have iterations left → reword or remove only the
     sentences that stand out, then repeat step 4.
  6. Return the checked rewrite with the lowest AI-probability, not simply the
     last one. No checked rewrite within the deadline is an error.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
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
from aidetect.services.orchestrator import SENTENCE_FLAG_CUTOFF, Orchestrator
from aidetect.services.rewrite_text import (
    Facts,
    Losses,
    Sentence,
    apply_edits,
    find_facts,
    find_losses,
    locate,
    protect,
    restore,
    split_hook,
)
from aidetect.services.signals.llm_judge import (
    JudgeUnavailableError,
    TextRefusedError,
    _select_sentences,
    _split_sentences,
    is_refusal,
)

logger = logging.getLogger(__name__)

_PROMPTS_PATH_TPL = Path(__file__).resolve().parents[1] / "rubric" / "{ver}" / "prompts.yaml"
_REWRITE_TIMEOUT = 45.0
_DEADLINE_SEC = 80.0  # whole rewrite, checks included; the UI gives up after 90 s
_LENGTH_RATIO = 0.85  # people say the same in fewer words
_MIN_FIXES = 3  # a text can read as AI although few single sentences do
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


def _schema(name: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "strict": True,
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


_NOTES_SCHEMA = _schema(
    "notes",
    {"notes": {"type": "array", "items": {"type": "string"}}, "register": {"type": "string"}},
)
_POST_SCHEMA = _schema("post", {"text": {"type": "string"}})
_EDITS_SCHEMA = _schema(
    "edits",
    {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"i": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["i", "text"],
                "additionalProperties": False,
            },
        }
    },
)


class _StepFailedError(Exception):
    """A rewriter call gave nothing usable."""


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
    schema: dict[str, Any],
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
        "response_format": {"type": "json_schema", "json_schema": schema},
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


def _guidance(req: RewriteRequest, voices: dict[str, str]) -> str:
    parts = []
    if voice := voices.get(req.options.voice or "", "").strip():
        parts.append(f"Target voice:\n{voice}")
    if req.custom_voice_instructions:
        parts.append(f"Guidance from the author:\n{req.custom_voice_instructions.strip()}")
    return "".join(f"{part}\n\n" for part in parts)


def _sentences_to_fix(
    text: str, det: DetectionResponse, hook: str
) -> list[tuple[Sentence, str | None]]:
    """The flagged sentences with reasons, at least three; all of them without highlights.

    Sentences of the hook are never offered.
    """
    judge = det.signals.llm_judge if det.signals else None
    scores = (judge and judge.sentence_scores) or []
    if not scores:  # fast mode, or the highlights failed
        found = locate(text, _select_sentences(_split_sentences(text)))
        return [(s, None) for s in found if s.start >= len(hook)]
    by_index = {s.index: s for s in scores}
    found = [s for s in locate(text, [s.text for s in scores]) if s.start >= len(hook)]
    found.sort(key=lambda s: -by_index[s.index].score)
    flagged = sum(by_index[s.index].score >= SENTENCE_FLAG_CUTOFF for s in found)
    chosen = sorted(found[: max(flagged, _MIN_FIXES)], key=lambda s: s.start)
    return [(s, by_index[s.index].reason) for s in chosen]


@dataclass
class _Draft:
    text: str
    detection: DetectionResponse
    losses: Losses
    changes: list[str]

    @property
    def rank(self) -> tuple[bool, float]:
        """A lost number outweighs any score."""
        return bool(self.losses.numbers), self.detection.result.ai_probability


class _Run:
    """The model calls of one rewrite, sharing the deadline, the trace and the usage."""

    def __init__(
        self, settings: Settings, prompts: dict[str, Any], trace: Any, deadline: float
    ) -> None:
        self.settings = settings
        self.prompts = prompts
        self.trace = trace
        self.deadline = deadline
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    async def ask(self, step: str, user_prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        model = self.settings.llm_rewriter_model
        system_prompt = self.prompts[step].strip()
        generation: Any = None
        with contextlib.suppress(Exception):
            generation = self.trace.generation(
                name=f"rewriter.{step}",
                model=model,
                input={"system": system_prompt, "user": user_prompt},
            )
        try:
            async with asyncio.timeout_at(self.deadline):
                raw = await _call_rewriter(
                    self.settings, model, system_prompt, user_prompt, schema
                )
            if is_refusal(raw):
                raise TextRefusedError("refused by the rewriter model")
            parsed = _parse_content(raw["choices"][0]["message"]["content"])
        except TextRefusedError:
            _end_gen(generation, output=None, level="ERROR", status_message="refused by the model")
            raise
        except (
            httpx.HTTPError, TimeoutError, KeyError, IndexError, TypeError, AttributeError,
            json.JSONDecodeError,
        ) as exc:
            _end_gen(
                generation, output=None, level="ERROR", status_message=exc.__class__.__name__
            )
            raise _StepFailedError(f"{step}: {exc!r}") from exc

        usage = {
            k: v for k in self.usage if isinstance(v := (raw.get("usage") or {}).get(k), int)
        }
        for k, v in usage.items():
            self.usage[k] += v
        _end_gen(generation, output=parsed, usage=usage or None)
        return parsed

    async def write_from_notes(
        self, hook: str, rest: str, facts: Facts, keep: str, guidance: str
    ) -> str:
        """The new text after the hook: two calls, so that the writing one cannot copy it."""
        text, saved = protect(rest)
        opening = f"=== OPENING PARAGRAPH ===\n{hook}\n=== END ===\n\n" if hook else ""
        inline = {content for _, content in saved}  # already listed as placeholders
        listed = [fact for fact in facts.listed if fact not in inline]
        must = "; ".join([*(token for token, _ in saved), *listed]) or "nothing special"
        reply = await self.ask(
            "notes",
            f"Keep: {keep}\nMust be in the notes, each with what it refers to: {must}\n\n"
            f"{opening}=== POST ===\n{text}\n=== END ===",
            _NOTES_SCHEMA,
        )
        notes = [n for n in reply.get("notes") or [] if isinstance(n, str) and n.strip()]
        if not notes:
            raise _StepFailedError("notes: empty")
        lines = "\n".join(f"- {n}" for n in notes)
        reply = await self.ask(
            "write",
            f"{guidance}How the author writes: {reply.get('register') or 'not given'}\n"
            f"Length: about {max(20, round(len(text.split()) * _LENGTH_RATIO))} words, "
            f"shorter is fine.\n\n{opening}=== NOTES ===\n{lines}\n=== END ===",
            _POST_SCHEMA,
        )
        written = reply.get("text")
        if not isinstance(written, str) or not written.strip():
            raise _StepFailedError("write: empty")
        written = written.strip()
        return restore(written.removeprefix(hook) or written, saved)

    async def fix_sentences(
        self, draft: _Draft, hook: str, guidance: str
    ) -> tuple[str, list[str]]:
        """Reword or remove only the sentences that stand out; returns the text and changes."""
        judge = draft.detection.signals.llm_judge if draft.detection.signals else None
        todo = _sentences_to_fix(draft.text, draft.detection, hook)
        if not todo:
            raise _StepFailedError("fix: nothing to change outside the hook")
        listed = "\n".join(
            f"{s.index}. {s.text}" + (f"\n   reason: {reason}" if reason else "")
            for s, reason in todo
        )
        missing = [*draft.losses.numbers, *draft.losses.names]
        lost = f"\n\nLOST FACTS: {'; '.join(missing)}" if missing else ""
        reply = await self.ask(
            "fix",
            f"{guidance}The reader's reason: {(judge and judge.summary) or 'not given'}\n\n"
            f"=== POST ===\n{draft.text}\n=== END ===\n\n"
            f"SENTENCES TO REPLACE:\n{listed}{lost}",
            _EDITS_SCHEMA,
        )
        known = {s.index for s, _ in todo}
        edits = {
            e["i"]: e["text"]
            for e in reply.get("edits") or []
            if isinstance(e, dict) and e.get("i") in known and isinstance(e.get("text"), str)
        }
        text = apply_edits(draft.text, [s for s, _ in todo], edits)
        if not edits or not text:
            raise _StepFailedError("fix: no usable edits")
        removed = sum(not new.strip() for new in edits.values())
        changes = [
            f"{done} {count} sentence{'' if count == 1 else 's'} that {why}"
            for done, count, why in (
                ("Reworded", len(edits) - removed, "stood out"),
                ("Removed", removed, "added nothing"),
            )
            if count
        ]
        return text, changes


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
        if not all(prompts.get(step) for step in ("notes", "write", "fix")):
            raise RuntimeError(
                f"rubric/{self.settings.rubric_version}/prompts.yaml has no 'rewrite' section"
            )

        model = self.settings.llm_rewriter_model
        guidance = _guidance(req, prompts.get("voices") or {})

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

        run = _Run(self.settings, prompts, trace, deadline)
        language = before_det.request.language_detected
        facts = find_facts(req.text, language)
        hook, gap, rest = split_hook(req.text)
        best: _Draft | None = None
        current: _Draft | None = None

        for i in range(1, req.options.max_iterations + 1):
            try:
                if current is None:
                    text = hook + gap + await run.write_from_notes(
                        hook,
                        rest,
                        find_facts(rest, language),
                        ", ".join(req.options.preserve),
                        guidance,
                    )
                    changes = ["Rewritten from notes, with its own order and sentences"]
                    if hook:
                        changes.append("The opening is unchanged")
                else:
                    text, fixes = await run.fix_sentences(current, hook, guidance)
                    changes = [*current.changes, *fixes]
                losses = find_losses(facts, req.text, text)
                if losses.broken:  # never hand out a text with damaged code or links
                    logger.warning("[rewriter] draft %d damaged code or links", i)
                    continue
                async with asyncio.timeout_at(deadline):
                    audit_det = await _detect(self.orchestrator, text, req.mode, req.language)
            except TextRefusedError:
                if best is None:
                    raise
                break
            except (_StepFailedError, JudgeUnavailableError, TimeoutError) as exc:
                logger.warning("[rewriter] draft %d failed: %r", i, exc)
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
            current = _Draft(text, audit_det, losses, changes)
            if best is None or current.rank < best.rank:
                best = current
            if audit_det.result.ai_probability <= target and not losses.numbers:
                break

        if best is None:
            raise RuntimeError("The rewrite could not be completed. Please try again in a minute.")
        after_block: DetectionResultBlock = best.detection.result
        target_reached = after_block.ai_probability <= target
        missing = [*best.losses.numbers, *best.losses.names]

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
                    "total_tokens": run.usage["total_tokens"],
                },
            )

        return RewriteResponse(
            id=uuid.uuid4(),
            created_at=datetime.now(UTC),
            rewritten_text=best.text,
            changes=best.changes,
            preserved_note=(
                f"Everything except: {', '.join(missing)} (not found in the new text, please check)"
                if missing
                else "All names, numbers, links and code found in the source"
            ),
            before=before_block,
            after=after_block,
            iterations=iterations,
            target_reached=target_reached,
            voice=req.options.voice,
            model=model,
            duration_ms=int((time.perf_counter() - started) * 1000),
            usage=RewriteUsage(**run.usage),
            severity=after_block.severity,
        )
