# Night Watch — Operational Runbook

Operational guide for running, monitoring, and troubleshooting the Night Watch service during the 48-hour evaluation window (`10 Dec 10:00 PM` → `12 Dec 10:00 PM` BST).

---

## 1. Critical Service Invariants

| Invariant | Setting / Limit | Why It Matters |
|---|---|---|
| **State model** | Cloudflare DO SQLite / `--workers 1` | On Cloudflare, each `session_id` is isolated in its own `NightWatchSession` SQLite Durable Object. Locally/Render, `--workers 1` keeps in-memory `SESSIONS` single-process. |
| **Health SLA** | `GET /health` → `200 {"status":"ok"}` within `90s` | Grader checks readiness before starting the first night. |
| **Request SLA** | `POST /decide` ≤ `8s` | Includes gap waits (`1500 ms`) and rule compilation (`SESSION_START`, `RULES_UPDATE`). |
| **LLM mode** | `RULE_MODE=hybrid` (default) or `parser` | Deterministic parser runs in `<1 ms`; Anthropic/Groq run only for low-confidence rules. |
| **Session TTL** | `SESSION_TTL_S=21600` (6h) | Background janitor reclaims idle sessions every 10 minutes to bound memory over 48h. |

---

## 2. Standard Operations

### Start Locally
```bash
./run.sh serve
# equivalent: uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
```

### Start via Docker
```bash
./run.sh docker
```

### Pre-Flight Verification (Local or Live URL)
```bash
# 1. Full unit, parser, adversarial & 48h simulation tests + Night 0 replay
./run.sh test

# 2. Live endpoint readiness & 51-case functional/latency sweep
./run.sh verify https://nightwatch.20240659140mdkaif.workers.dev

# 3. Official Night 0 replay against live URL
./run.sh replay https://nightwatch.20240659140mdkaif.workers.dev
```

---

## 3. Hosting Operations

### Primary: Cloudflare Python Workers + Durable Objects
- **Live URL**: `https://nightwatch.20240659140mdkaif.workers.dev`
- **Config**: [`cloudflare/wrangler.jsonc`](cloudflare/wrangler.jsonc) (`name: "nightwatch"`, Durable Object `NightWatchSession` with SQLite migration `v1`, `RULE_MODE=hybrid`, `RULE_MODEL=claude-haiku-5-5`, `GROQ_MODEL=qwen/qwen3.8-27b`).
- **Deploy / Update**:
  ```bash
  .venv/bin/python cloudflare/sync_app.py
  cd cloudflare && uvx --from workers-py pywrangler deploy
  ```
- **Secrets** (stored via Wrangler only, never in `wrangler.jsonc` or git):
  ```bash
  cd cloudflare
  npx wrangler secret put GROQ_API_KEY
  npx wrangler secret put ANTHROPIC_API_KEY   # optional primary fallback
  ```
- **Cold start & persistence**: Unlike free containers, Cloudflare Workers do not sleep for 15-minute spin-down penalties (~500 ms cold `/health`), and SQLite Durable Objects survive isolate evictions.
- **Note on test clients**: Cloudflare's edge filters raw `Python-urllib` user-agents (`403 error code: 1010`); use `httpx`, `requests`, or `curl`.

### Secondary / Container Option: Render Free Tier
- **Start command on Render**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` (also defined in [`Procfile`](Procfile) and [`Dockerfile`](Dockerfile)).
- **Required Environment Variables** (configure in Dashboard → *Environment*, never in git):
  - `RULE_MODE=hybrid` (or `parser` for zero external API dependency)
  - `ANTHROPIC_API_KEY=<your-anthropic-key>` (optional primary fallback)
  - `RULE_MODEL=claude-haiku-5-5`
  - `GROQ_API_KEY=<your-groq-key>` (optional secondary fallback)
  - `GROQ_MODEL=qwen/qwen3.8-27b`
  - `LOG_LEVEL=INFO`
- **Idle spin-down behavior**: Free instances sleep after ~15 min of inactivity (`<90s` cold `/health`), and restarting clears in-memory sessions.

---

## 4. Incident Playbooks

### A. `POST /decide` Latency Approaching 8s or `422 COMPILATION_FAILED`
**Symptoms**: `RULES_UPDATE` or `SESSION_START` exceeds `7s` or logs `anthropic compilation error` / `groq compilation error`.  
**Immediate Mitigation**:
1. Check whether `ANTHROPIC_API_KEY` or `GROQ_API_KEY` is invalid/rate-limited (`401` / `429` in Render logs).
2. Emergency circuit breaker (no code change needed): set `RULE_MODE=parser` in hosting env vars to bypass all external LLM calls (`<1 ms` compilation, 100% deterministic coverage on §1.7 rules).
3. Verify recovery:
   ```bash
   ./run.sh verify https://nightwatch.20240659140mdkaif.workers.dev
   ```

### B. `400 UNKNOWN_SESSION` on Valid Subsequent Events
**Symptoms**: `SESSION_START` returns `200`, then `seq=2` immediately gets `400 UNKNOWN_SESSION`.  
**Root Causes & Fixes**:
1. **Local / Render multi-worker deployment**: Confirm the process is launched with `--workers 1` and only **1 instance/replica** is active.
2. **Cloudflare DO sync mismatch**: Confirm `NightWatchSession` binding and migration `v1` in [`cloudflare/wrangler.jsonc`](cloudflare/wrangler.jsonc) are deployed intact.

### C. Elevated `409 STALE_SEQ` or `409 PAYLOAD_MISMATCH`
**Diagnosis**:
- `STALE_SEQ`: Expected when an event arrives >`gap_timeout_ms` (1500 ms) after a subsequent event was already processed, or after a dropped sequence is abandoned. Confirm `gap_timeout_ms` in `SESSION_START` wasn't overridden unexpectedly.
- `PAYLOAD_MISMATCH`: Expected when a duplicate `seq` arrives with mutated fields (other than `received_at`, which [`fingerprint()`](app/session.py#L30) intentionally excludes).

### D. Emergency Rollback
1. On Cloudflare: `cd cloudflare && npx wrangler rollback` (or revert on `main` and redeploy via `uvx --from workers-py pywrangler deploy`).
2. Confirm health and Night 0 pass immediately after rollback:
   ```bash
   curl -sf https://nightwatch.20240659140mdkaif.workers.dev/health
   ./run.sh replay https://nightwatch.20240659140mdkaif.workers.dev
   ```

---

## 5. Pre-Submission Security Checklist

Before making the repository public:
- Confirm `.env` and `cloudflare/.dev.vars` / `cloudflare/.wrangler/` are ignored (`git status --ignored -s`).
- Confirm `.env.example` has empty `ANTHROPIC_API_KEY=` and `GROQ_API_KEY=`.
- Confirm zero secrets exist in git history (`git rev-list --all`).
- Rotate any API key immediately in the provider console if it was ever pasted into a tracked file before cleanup.
