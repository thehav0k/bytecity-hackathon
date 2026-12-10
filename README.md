# Night Watch — Real-Time Fraud Rule Engine

Byte City AI Hackathon (Mission 01 — RUET CSE Fest 2K27).  
A single-process FastAPI service implementing the Night Watch API contract (`GET /health`, `POST /decide`), out-of-order event sequencing, spoken-English fraud rule compilation, historical feature computation, and banking ledger mechanics.

## Architecture

- **[app/main.py](app/main.py)**: FastAPI HTTP layer (`GET /health`, `POST /decide`), request JSON parsing, session creation locking, and idle-session cleanup.
- **[app/validate.py](app/validate.py)**: Schema, type, enum, timestamp (`+06:00`), and account membership validation (`400` error responses that never mutate state or consume `seq`).
- **[app/session.py](app/session.py)**: Per-session `asyncio.Lock` sequencer (`next_seq`, out-of-order buffer, `gap_timeout_ms` skip timer, `409 STALE_SEQ`, `409 PAYLOAD_MISMATCH`, idempotent response cache) and the 7-step banking decision pipeline.
- **[app/features.py](app/features.py)**: Dotted `event.*` accessors, all 8 built-in facts, and all 49 Keyword Table (`f.*`) historical features computed in `seq` order using event `ts`.
- **[app/rules/parser.py](app/rules/parser.py)** & **[app/rules/compiler.py](app/rules/compiler.py)**: Deterministic English-to-JSON rule compiler with SHA-256 text cache, parallel compilation, and optional Claude fallback in **[app/rules/llm.py](app/rules/llm.py)**.
- **[app/rules/evaluator.py](app/rules/evaluator.py)**: Strict-type condition evaluator (`all`, `any`, `not`, `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any`, `is_missing`).

## Rule Compiler

1. **Deterministic parser first**: Normalizes typography/quotes, protects quoted strings and inline value/event lists, extracts the outcome (`decision`, `reason`, `freeze`, `stop`), parses nested spoken grouping (`both ... and`, `either ... or`, `all of these`, `any one of these`, `it is not the case that ...`, `on top of ...`), and resolves every leaf against the Keyword Table.
2. **Optional LLM fallback**: When `ANTHROPIC_API_KEY` or `GROQ_API_KEY` is configured and `RULE_MODE != "parser"`, low-confidence rules try Anthropic (`RULE_MODEL`, e.g. `claude-haiku-5-5`) first and automatically fall back to Groq (`GROQ_MODEL`, default `qwen/qwen3.8-27b`) on error/timeout. Unknown/unsupported concepts map to `unknown.<name>`, which evaluates as missing (`null`) per spec.
3. **Rule evaluation & updates**: Enabled rules are sorted by `(priority, id)`. Successful `RULES_UPDATE` replaces the ruleset while keeping full night history; failed compilation (`422 COMPILATION_FAILED`) consumes `seq`, keeps `default`-only on `SESSION_START`, or retains the previous ruleset on `RULES_UPDATE`.

## Feature Engine

- Maintains `seq`-ordered history of all valid, non-duplicate events (including declined events).
- Computes inclusive `[t - W, t]` windows in `ts` chronology (never `received_at`), Dhaka (`UTC+06:00`) calendar days/hours, rounded-down whole minutes, JSON-type-aware distinct counts, and exact per-feature current-event inclusion rules.
- Only enabled-rule built-in facts and `f.*` features are echoed in `facts` (missing values as `null`).

## Ledger & Decision Pipeline

Every valid new money event follows:
1. **Money in** (`SALARY_CREDIT`, `REMITTANCE_IN`): immediately credits `account_id` (even if frozen) and returns `APPROVE`.
2. **Frozen check**: declines money-out with `ACCOUNT_FROZEN`.
3. **Funds check**: declines money-out when available balance `< amount` with `INSUFFICIENT_FUNDS`.
4. **Rule engine**: evaluates active rules in `(priority, id)` order, honoring `stop` and `default`.
5. **Hold capacity**: tracks holds per `(dhaka_date, dhaka_hour)`; if `>= hold_capacity_per_hour`, converts `HOLD` to `APPROVE` with `HOLD_CAPACITY_EXCEEDED`.
6. **Freeze**: adds `FREEZE` action and freezes `account_id` when final decision is `DECLINE` and any matched `DECLINE` rule sets `freeze: true`.
7. **Apply & store**: debits `APPROVE` (and credits `INTERNAL` receiver), reserves `HOLD` (released on `FRAUD` verdict; captured and credited to `INTERNAL` receiver on `LEGIT` verdict), marks `counterparty.confirmed_fraud` on `FRAUD` verdicts for `TRANSFER`, and stores responses for duplicate replay.

## Dependencies & Setup

Requirements are listed in [`requirements.txt`](requirements.txt) (`fastapi`, `uvicorn[standard]`, `anthropic`, `python-dotenv`, `httpx`, `pytest`, `pytest-asyncio`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # optional: set ANTHROPIC_API_KEY for LLM fallback
```

### Local Run

Run with a **single worker** (session state is held in memory):

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

### Docker Run

```bash
docker build -t nightwatch .
docker run -p 8000:8000 -e PORT=8000 nightwatch
```

## Verification & Replay

```bash
# Run full unit & adversarial test suite
.venv/bin/pytest -v

# Replay official Night 0 fixture
.venv/bin/python scripts/replay.py tests/fixtures/night0.json -v

# Replay against a deployed HTTPS URL
.venv/bin/python scripts/replay.py tests/fixtures/night0.json --url https://your-service.example.com -v
```

## Sample API Requests

```bash
# Health check
curl -s http://localhost:8000/health
# -> {"status":"ok"}

# Session start
curl -s -X POST http://localhost:8000/decide \
  -H "Content-Type: application/json" \
  -d '{"session_id":"S-1","seq":1,"type":"SESSION_START","ts":"2026-12-10T22:00:00+06:00","received_at":"2026-12-10T22:00:00+06:00","config":{"night_start":"2026-12-10T22:00:00+06:00","night_end":"2026-12-11T04:00:00+06:00","hold_capacity_per_hour":5,"gap_timeout_ms":1500,"accounts":[{"account_id":"A-1","customer_id":"C-1","balance":50000}],"rules":{"version":"R-1","default":{"decision":"APPROVE","reason":"NONE"},"rules":[]}}}'
# -> {"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}
```

## Known Limitations

- **Single-process in-memory state**: Sessions, balances, holds, and history are kept in process memory (`SESSIONS` dict) with a 6-hour idle janitor (`SESSION_TTL_S`). Must be deployed with `--workers 1` and a single replica; a container restart clears active in-flight sessions.
- **LLM fallback optionality**: Without `ANTHROPIC_API_KEY`, compilation relies purely on the deterministic English parser; unusual phrasings outside §1.7 conventions benefit from setting `ANTHROPIC_API_KEY`.
- **Feature scan complexity**: Historical features scan the session's `seq`-ordered event list linearly; verified fast (< 3s for 300+ events), though very long nights (tens of thousands of events per session) would benefit from per-key indices.
