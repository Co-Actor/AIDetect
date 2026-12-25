# AIDetect

Multi-signal AI text detector. Hybrid scoring: statistical signals + pattern matching + LLM-as-judge with calibrated rubric.

> Working title. Public/commercial name TBD.

## Layout

```
AIDetect/
├── backend/          # FastAPI service: detection API, scoring engine, rubric
├── frontend/         # Quasar 2 SPA: web UI for the detector
├── docker-compose.yml
└── Makefile          # convenience commands
```

Each subproject has its own README with setup instructions.

## Quick start (local dev)

```bash
# backend (terminal 1) — serves on http://localhost:8010
cd backend
cp .env.example .env        # set AIDETECT_INTERNAL_TOKEN and OPENROUTER_API_KEY
uv sync                     # or: pip install -e ".[dev]"
uv run uvicorn aidetect.main:app --reload --port 8010

# frontend (terminal 2) — serves on http://localhost:9000
cd frontend
cp .env.example .env
pnpm install                # or: npm install
pnpm dev
```

Default ports: backend `8010`, frontend `9000`, redis `6380` (Redis is optional —
the cache falls back to in-memory if unreachable).

Or use Docker Compose:

```bash
docker compose up --build
```

## Architecture

Three signal layers. The LLM judge alone sets the score; the other two explain it:

- **Layer A — Statistical** (sync, ~5ms): burstiness, TTR, sentence-CV, formatting density.
- **Layer B — Pattern matching** (sync, ~10ms): banned phrases, structural patterns, formatting habits. Driven by `backend/src/aidetect/rubric/v1/`.
- **Layer C — LLM-as-judge** (async): asks "who wrote this text?" via OpenRouter (default `claude-sonnet-5-6`, low effort); per-sentence highlights use `claude-haiku-4-5`.

The judge prompt and its 0.5 cut-off were measured on the December 2026 benchmark, see `backend/data/ground_truth/benchmark_2026_12.parquet.meta.json`.

## Status

Phase 0: skeleton. Phase 1 (MVP): in progress.
