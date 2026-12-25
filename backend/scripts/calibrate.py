"""Calibrate aggregator weights on the ground-truth dataset.

Pipeline:
  1. Load human + ai parquets, dedupe by text_hash.
  2. Run each sample through the live detector (POST /v1/detections) to get
     (statistical, patterns, llm_judge) sub-scores.
  3. Compare judge-only, the former linear weights and a logistic-regression fit on the
     same sub-scores. Rows with split='test' never take part in fitting or in
     choosing a cut-off; they only get the final numbers.
  4. Write models/aggregator_v1.json with the learned coefficients + metrics. It is
     written switched off: set `use_logistic` to true only if the fit beats
     judge_only on the test rows.

Optional dataset columns: `split` ('train' / 'test'), `group` (rows about the same
topic, kept in one fold) and `weight`.

Usage:
    uv run python scripts/calibrate.py
    uv run python scripts/calibrate.py --api http://localhost:8010 --concurrency 5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import polars as pl
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedGroupKFold

FEATURES = ["statistical", "patterns", "llm_judge"]
LINEAR_W = [0.25, 0.35, 0.40]  # weights used before the judge alone decided; a baseline
JUDGE_ONLY_W = [0.0, 0.0, 1.0]

# C=0.3: stronger L2 regularization keeps coefficients modest, so a mid-range layer
# score cannot single-handedly decide the outcome.
LR_KWARGS = {"C": 0.3, "class_weight": "balanced", "max_iter": 1000}
MAX_FALSE_POSITIVE_RATE = 0.05


def _load_dataset(human_paths: list[Path], ai_paths: list[Path]) -> pl.DataFrame:
    parts: list[pl.DataFrame] = []
    for p in human_paths:
        if p.exists():
            parts.append(pl.read_parquet(p).with_columns(pl.lit("human").alias("label")))
    for p in ai_paths:
        if p.exists():
            parts.append(pl.read_parquet(p).with_columns(pl.lit("ai").alias("label")))
    if not parts:
        raise SystemExit("no datasets found; run build_ground_truth.py and synth_ai_posts.py first")
    df = pl.concat(parts, how="diagonal_relaxed")
    df = df.unique(subset=["text_hash"], keep="first", maintain_order=True)
    return df


async def _detect_one(
    client: httpx.AsyncClient, api: str, token: str, text: str, mode: str
) -> dict[str, float] | None:
    body = {
        "text": text,
        "mode": mode,
        "options": {"include_signals": True, "include_evidence": False, "include_rubric_scores": False},
    }
    try:
        resp = await client.post(
            f"{api}/v1/detections",
            json=body,
            headers={"X-API-Key": token, "Content-Type": "application/json"},
            timeout=45.0,
        )
        resp.raise_for_status()
        r = resp.json()
        sig = r.get("signals") or {}
        stat = (sig.get("statistical") or {}).get("score")
        pat = (sig.get("patterns") or {}).get("score")
        llm = (sig.get("llm_judge") or {}).get("score")
        if stat is None or pat is None or llm is None:
            return None
        if (sig.get("llm_judge") or {}).get("error"):
            return None  # only half of the judge answered, so the score is on another scale
        return {
            "statistical": float(stat),
            "patterns": float(pat),
            "llm_judge": float(llm),
        }
    except Exception as exc:
        print(f"  ! detect failed: {type(exc).__name__}: {str(exc)[:100]}", file=sys.stderr)
        return None


async def _run_detections(
    df: pl.DataFrame, api: str, token: str, concurrency: int, mode: str
) -> pl.DataFrame:
    sem = asyncio.Semaphore(concurrency)
    rows: list[dict[str, Any]] = []
    lock = asyncio.Lock()

    async def worker(client: httpx.AsyncClient, idx: int, item: dict[str, Any]) -> None:
        async with sem:
            features = await _detect_one(client, api, token, item["text"], mode)
        if features is None:
            return
        async with lock:
            rows.append(
                {
                    "text_hash": item["text_hash"],
                    "label": item["label"],
                    "language": item.get("language"),
                    "source": item.get("source"),
                    "weight": item.get("weight"),
                    "split": item.get("split"),
                    "group": item.get("group"),
                    **features,
                }
            )
            if len(rows) % 25 == 0:
                print(f"  {len(rows)}/{len(df)} samples scored")

    items = df.to_dicts()
    async with httpx.AsyncClient(timeout=60.0) as client:
        await asyncio.gather(*(worker(client, i, item) for i, item in enumerate(items)))
    return pl.DataFrame(rows, infer_schema_length=None)


def _ece(y_true: np.ndarray, y_prob: np.ndarray, n_bins: int = 10) -> float:
    """Expected Calibration Error."""
    bin_edges = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = len(y_true)
    for i in range(n_bins):
        lo, hi = bin_edges[i], bin_edges[i + 1]
        mask = (y_prob >= lo) & (y_prob < hi if i < n_bins - 1 else y_prob <= hi)
        if mask.sum() == 0:
            continue
        bin_acc = float(y_true[mask].mean())
        bin_conf = float(y_prob[mask].mean())
        ece += abs(bin_acc - bin_conf) * mask.sum() / n
    return float(ece)


def _print_metrics(label: str, m: dict[str, float]) -> None:
    print(
        f"  {label:22s} AUROC={m['auroc']:.3f}  ECE={m['ece']:.3f}  "
        f"cut={m['cut']:.2f}: catches {m['recall']:.0%} of AI, "
        f"flags {m['false_positive_rate']:.0%} of human"
    )


def _cut_for(y: np.ndarray, prob: np.ndarray) -> float:
    """Lowest cut-off that keeps false positives within MAX_FALSE_POSITIVE_RATE."""
    human = np.sort(prob[y == 0])[::-1]
    return float(human[int(len(human) * MAX_FALSE_POSITIVE_RATE)])


def _evaluate(y: np.ndarray, prob: np.ndarray, cut: float) -> dict[str, float]:
    flagged = prob > cut
    return {
        "auroc": float(roc_auc_score(y, prob)),
        "ece": _ece(y, prob),
        "cut": cut,
        "recall": float(flagged[y == 1].mean()),
        "false_positive_rate": float(flagged[y == 0].mean()),
    }


def _fit(x: np.ndarray, y: np.ndarray, weight: np.ndarray) -> LogisticRegression:
    return LogisticRegression(**LR_KWARGS).fit(x, y, sample_weight=weight)


def compare(feats: pl.DataFrame) -> dict[str, Any]:
    """Fit on the train rows, pick each cut-off there, report on the test rows.

    Without a test split the reported numbers are cross-validated on train.
    """
    x = feats.select(FEATURES).to_numpy()
    y = (feats["label"] == "ai").cast(pl.Int64).to_numpy()
    weight = feats["weight"].cast(pl.Float64).fill_null(1.0).to_numpy()
    groups = feats.select(pl.coalesce("group", "text_hash")).to_series().to_numpy()
    test = (feats["split"].fill_null("train") == "test").to_numpy()
    train = ~test

    cv = np.zeros(len(y))
    folds = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)
    train_idx = np.flatnonzero(train)
    for fit_i, eval_i in folds.split(x[train], y[train], groups[train]):
        fit_idx, eval_idx = train_idx[fit_i], train_idx[eval_i]
        model = _fit(x[fit_idx], y[fit_idx], weight[fit_idx])
        cv[eval_idx] = model.predict_proba(x[eval_idx])[:, 1]
    final = _fit(x[train], y[train], weight[train])

    on_train = {"judge_only": x @ JUDGE_ONLY_W, "linear": x @ LINEAR_W, "logistic": cv}
    on_test = {**on_train, "logistic": final.predict_proba(x)[:, 1]}
    metrics: dict[str, dict[str, dict[str, float]]] = {"train": {}, "test": {}}
    for name, prob in on_train.items():
        cut = _cut_for(y[train], prob[train])
        metrics["train"][name] = _evaluate(y[train], prob[train], cut)
        if test.any():
            metrics["test"][name] = _evaluate(y[test], on_test[name][test], cut)
    return {
        "coefficients": dict(zip(FEATURES, final.coef_[0].tolist(), strict=True)),
        "intercept": float(final.intercept_[0]),
        "metrics": metrics,
    }


async def main_async(args: argparse.Namespace) -> int:
    human_paths = [Path(p.strip()) for p in args.human.split(",") if p.strip()]
    ai_paths = [Path(p.strip()) for p in args.ai.split(",") if p.strip()]
    print("Loading datasets:")
    print(f"  human: {[str(p) for p in human_paths]}")
    print(f"  ai:    {[str(p) for p in ai_paths]}")
    df = _load_dataset(human_paths, ai_paths)
    print(f"Total samples: {len(df)}  (human={int((df['label']=='human').sum())}  ai={int((df['label']=='ai').sum())})")

    print(
        f"\nScoring through detector at {args.api} (mode={args.mode}, "
        f"concurrency={args.concurrency})..."
    )
    feats = await _run_detections(df, args.api, args.token, args.concurrency, args.mode)
    if feats.is_empty():
        print("ERROR: no detections produced", file=sys.stderr)
        return 1

    n_human = int((feats["label"] == "human").sum())
    n_ai = len(feats) - n_human
    print(f"\nUsable samples: {len(feats)} of {len(df)}  (human={n_human}  ai={n_ai})")

    result = compare(feats)
    for split, rows in result["metrics"].items():
        if rows:
            print(f"\n=== {split} ===")
            for name, m in rows.items():
                _print_metrics(name, m)
    print(f"\nLogistic: {result['coefficients']}  bias={result['intercept']:+.3f}")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": "v1",
        "fitted_on": {
            "human": [str(p) for p in human_paths],
            "ai": [str(p) for p in ai_paths],
            "mode": args.mode,
            "samples_total": len(feats),
            "samples_human": n_human,
            "samples_ai": n_ai,
        },
        "features": FEATURES,
        "use_logistic": False,
        **result,
    }
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"\nWrote {output}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--human", default="data/ground_truth/v1.parquet")
    parser.add_argument("--ai", default="data/ground_truth/synthetic_ai_v1.parquet")
    parser.add_argument("--api", default="http://127.0.0.1:8010")
    parser.add_argument("--token", default=os.environ.get("AIDETECT_INTERNAL_TOKEN", "dev-token-change-me"))
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument(
        "--mode",
        default="balanced",
        choices=["fast", "balanced", "thorough"],
        help="Detection mode used during calibration; must match what production serves.",
    )
    parser.add_argument("--output", default="models/aggregator_v1.json")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
