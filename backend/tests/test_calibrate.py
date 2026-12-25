from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

pl = pytest.importorskip("polars", reason="needs the calibration extra")
pytest.importorskip("sklearn", reason="needs the calibration extra")

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "calibrate.py"
_spec = importlib.util.spec_from_file_location("calibrate", _SCRIPT)
assert _spec and _spec.loader
calibrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(calibrate)


def _row(i: int, label: str, judge: float, **extra: object) -> dict[str, object]:
    return {
        "text_hash": f"h{i}", "label": label, "weight": None, "split": None, "group": None,
        "statistical": 0.5, "patterns": 0.0, "llm_judge": judge, **extra,
    }


def _rows(n: int = 40, **extra: object) -> list[dict[str, object]]:
    """Humans score 0.00-0.38 and AI 0.30-0.68, so the classes overlap a little."""
    return [
        _row(i, "ai" if i % 2 else "human", (i // 2) * 0.02 + (0.3 if i % 2 else 0.0), **extra)
        for i in range(n)
    ]


def _frame(rows: list[dict[str, object]]) -> pl.DataFrame:
    return pl.DataFrame(rows, infer_schema_length=None)


def test_test_rows_do_not_influence_fit_or_cutoffs() -> None:
    train = _rows()
    swapped = [
        _row(100 + i, "human" if i % 2 else "ai", 0.9 if i % 2 else 0.1, split="test")
        for i in range(20)
    ]
    alone, mixed = calibrate.compare(_frame(train)), calibrate.compare(_frame(train + swapped))

    assert mixed["coefficients"] == alone["coefficients"]
    assert mixed["metrics"]["train"] == alone["metrics"]["train"]
    assert alone["metrics"]["test"] == {}
    judge = mixed["metrics"]["test"]["judge_only"]
    assert judge["cut"] == alone["metrics"]["train"]["judge_only"]["cut"]
    assert judge["auroc"] == 0.0


def test_cutoff_respects_the_false_positive_limit() -> None:
    for metrics in calibrate.compare(_frame(_rows(200)))["metrics"]["train"].values():
        assert metrics["false_positive_rate"] <= calibrate.MAX_FALSE_POSITIVE_RATE


def test_sample_weight_changes_the_fit() -> None:
    plain = _rows()
    weighted = [{**r, "weight": 5.0 if r["text_hash"] == "h38" else 1.0} for r in plain]
    a, b = calibrate.compare(_frame(plain)), calibrate.compare(_frame(weighted))
    assert a["coefficients"] != b["coefficients"]


def test_linear_is_computed_from_sub_scores() -> None:
    """It used to be the live API result, i.e. the old calibration when one was loaded."""
    rows = [{**r, "patterns": 1.0 if r["label"] == "human" else 0.0} for r in _rows()]
    metrics = calibrate.compare(_frame(rows))["metrics"]["train"]
    assert metrics["linear"]["auroc"] < 0.5 < metrics["judge_only"]["auroc"]


@pytest.mark.asyncio
async def test_detections_keep_dataset_columns_and_skip_partial_scores(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["text"]
        judge = {"score": 0.4, "error": "sentence: incomplete reply" if text == "partial" else None}
        signals = {"statistical": {"score": 0.1}, "patterns": {"score": 0.2}, "llm_judge": judge}
        return httpx.Response(200, json={"signals": signals, "result": {"ai_probability": 0.99}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        calibrate.httpx, "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    rows = [
        {"text_hash": t, "text": t, "label": "ai", "weight": 5.0, "split": "test", "group": "g1"}
        for t in ("ok", "partial")
    ]
    out = await calibrate._run_detections(_frame(rows), "http://api", "token", 2, "balanced")

    assert out["text_hash"].to_list() == ["ok"]
    assert out.select("weight", "split", "group", "llm_judge").row(0) == (5.0, "test", "g1", 0.4)
