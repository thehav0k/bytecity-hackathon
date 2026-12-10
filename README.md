# Night Watch — Real-Time Fraud Rule Engine

Byte City AI Hackathon (Mission 01 — RUET CSE Fest 2K27).  
A single-process FastAPI service implementing the Night Watch API contract (`GET /health`, `POST /decide`), out-of-order event sequencing, spoken-English fraud rule compilation, historical feature computation, and banking ledger mechanics.

---

## Architecture

```
POST /decide
  ├── JSON parse & schema validation (app/validate.py) ──► 400 (no state change, seq untouched)
  └── Per-session asyncio.Lock sequencer (app/session.py)
        ├── Duplicate seq (same payload, ignoring received_at) ──► cached response
        ├── Duplicate seq (different payload) ──────────────────► 409 PAYLOAD_MISMATCH
        ├── seq < next_seq or abandoned after gap_timeout_ms ───► 409 STALE_SEQ
        ├── seq > next_seq ──► buffer & arm gap timer (1500 ms)
        └── seq == next_seq ──► 7-step decision pipeline & drain buffer
              ├── SESSION_START / RULES_UPDATE ──► compiler (parser ─► Anthropic ─► Groq)
              ├── ANALYST_VERDICT ──► release/capture holds, mark confirmed_fraud
              ├── Money-in ─────────► immediate credit, APPROVE
              └── Money-out ────────► frozen ─► funds ─► rules ─► hold capacity ─► freeze ─► apply
```

### Module Map
- **[app/main.py](app/main.py)**: FastAPI endpoints (`GET /health`, `POST /decide`), `SESSION_START` lock coordination, and background idle-session cleanup (`_janitor`).
- **[app/validate.py](app/validate.py)**: Request envelope, field types, enums, `+06:00` timestamps, and `config.accounts` membership checks.
- **[app/session.py](app/session.py)**: Per-session sequencer (`next_seq`, out-of-order buffer, `gap_timeout_ms` abandonment, idempotent cache) and the 7-step decision pipeline.
- **[app/features.py](app/features.py)**: Dotted `event.*` accessors, all 8 built-in facts, and all 49 Keyword Table (`f.*`) historical features computed in `seq` order using `ts`.
- **[app/rules/parser.py](app/rules/parser.py)**: Deterministic English-to-JSON rule compiler covering §1.7 conventions and §2 keywords.
- **[app/rules/llm.py](app/rules/llm.py)** & **[app/rules/compiler.py](app/rules/compiler.py)**: SHA-256 compilation cache, parallel ruleset compilation, and optional `Anthropic → Groq` fallback.
- **[app/rules/evaluator.py](app/rules/evaluator.py)**: Strict-type evaluator (`all`, `any`, `not`, `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any`, `is_missing`, Unicode NFC lowercase substring matching).

### Documentation Index
- **[RUNBOOK.md](RUNBOOK.md)**: Operations, Render deployment/keep-alive, incident playbooks, and rollback steps.
- **[IMPLEMENTATION_CHECKLIST.md](IMPLEMENTATION_CHECKLIST.md)**: Verified specification & adversarial test checklist.
- **[PLAN.md](PLAN.md)**: Original hackathon architecture and implementation plan.

---

## Quick Start

### 1. Setup
Dependencies are pinned in [`requirements.txt`](requirements.txt) (`fastapi`, `uvicorn[standard]`, `anthropic`, `python-dotenv`, `httpx`, `pytest`, `pytest-asyncio`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # optional: configure ANTHROPIC_API_KEY / GROQ_API_KEY
```

### 2. Run Locally (Single Worker)
Use [`run.sh`](run.sh) (always enforces `--workers 1` so in-memory session state stays consistent):

```bash
./run.sh serve
```

### 3. Run via Docker
```bash
./run.sh docker
```

---

## Configuration Reference

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | HTTP bind port |
| `RULE_MODE` | `hybrid` | `hybrid` (parser first, LLM fallback on low confidence) or `parser` (fully offline) |
| `ANTHROPIC_API_KEY` | unset | Primary LLM fallback credential |
| `RULE_MODEL` | `claude-opus-5-5` | Anthropic model (`.env.example` uses `claude-haiku-5-5`) |
| `RULE_LLM_TIMEOUT` | `3.8` / `5.5` | Seconds before Anthropic falls back (`3.8` when Groq is set, `5.5` otherwise) |
| `GROQ_API_KEY` | unset | Secondary LLM fallback credential (also reads `groq_api_key`) |
| `GROQ_MODEL` | `qwen/qwen3.8-27b` | Groq chat model used on Anthropic failure/timeout |
| `GROQ_TIMEOUT` | `2.5` | Seconds for Groq fallback request |
| `DECISION_MODE` | `severity` | Multi-match decision tie rule (`severity` = `DECLINE > HOLD > APPROVE`, or `first`) |
| `REASON_MODE` | `all` | Multi-match reason aggregation (`all` or `final`) |
| `SESSION_TTL_S` | `21600` | Idle session eviction interval in seconds (6 hours) |
| `LOG_LEVEL` | `INFO` | Python logging level |

---

## Scripts & Verification

| Command | Purpose |
|---|---|
| `./run.sh test` | Runs full pytest suite (91 tests) + official Night 0 replay |
| `./run.sh replay [URL]` | Replays [`tests/fixtures/night0.json`](tests/fixtures/night0.json) (in-process or against deployed `URL`) |
| `./run.sh verify [URL]` | Runs 51-case functional & response-time suite via [`scripts/verify_live.py`](scripts/verify_live.py) |
| `./run.sh sim [URL]` | Runs 48-hour continuous simulation (2,881+ events) via [`scripts/simulate_48h.py`](scripts/simulate_48h.py) |
| `.venv/bin/python scripts/try_parse.py` | Prints compiled ASTs for Night 0 rules |

---

## Sample API Requests

```bash
# Health check
curl -s http://localhost:8000/health
# -> {"status":"ok"}

# Start session
curl -s -X POST http://localhost:8000/decide \
  -H "Content-Type: application/json" \
  -d '{"session_id":"S-1","seq":1,"type":"SESSION_START","ts":"2026-12-10T22:00:00+06:00","received_at":"2026-12-10T22:00:00+06:00","config":{"night_start":"2026-12-10T22:00:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":5,"gap_timeout_ms":1500,"accounts":[{"account_id":"A-1","customer_id":"C-1","balance":50000}],"rules":{"version":"R-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}}}'
# -> {"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

---

## Known Limitations

- **Single-process in-memory state**: Sessions, balances, holds, and history live in process memory (`SESSIONS` dict) with a 6-hour idle janitor (`SESSION_TTL_S`). Must run with `--workers 1` and a single replica; a container restart clears active sessions.
- **LLM fallback optionality**: Without `ANTHROPIC_API_KEY` or `GROQ_API_KEY`, compilation runs purely via the deterministic English parser (`RULE_MODE=parser` mode).
- **Feature scan complexity**: Historical features scan the session's `seq`-ordered event list linearly; verified fast (`< 3s` for 300+ events and `< 1.5s` for 48h 2,881-minute simulation), though tens of thousands of events per single session would benefit from per-key indexes.
