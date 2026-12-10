# Night Watch — Operational Runbook

Operational guide for running, monitoring, and troubleshooting the Night Watch service during the 48-hour evaluation window (`10 Dec 10:00 PM` → `12 Dec 10:00 PM` BST).

---

## 1. Critical Service Invariants

| Invariant | Setting / Limit | Why It Matters |
|---|---|---|
| **Process count** | `--workers 1` | All session state (`SESSIONS` dict) lives in process memory; multiple workers cause `UNKNOWN_SESSION` and balance drift. |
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
./run.sh verify https://bytecity-hackathon.onrender.com

# 3. Official Night 0 replay against live URL
./run.sh replay https://bytecity-hackathon.onrender.com
```

---

## 3. Hosting & Keep-Alive (Render Free Tier)

- **Start command on Render**: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` (also defined in [`Procfile`](Procfile) and [`Dockerfile`](Dockerfile)).
- **Required Render Environment Variables** (configure in Dashboard → *Environment*, never in git):
  - `RULE_MODE=hybrid` (or `parser` for zero external API dependency)
  - `ANTHROPIC_API_KEY=<your-anthropic-key>` (optional primary fallback)
  - `RULE_MODEL=claude-haiku-5-5`
  - `GROQ_API_KEY=<your-groq-key>` (optional secondary fallback)
  - `GROQ_MODEL=qwen/qwen3.8-27b`
  - `LOG_LEVEL=INFO`
- **Idle spin-down behavior**: Free instances sleep after ~15 min of inactivity. Cold start wakes up within the grader's `90s` `/health` budget, **but restarting clears in-memory sessions**. Avoid redeploying or restarting while active nights are running.
- **Optional keep-alive check**: Ping `GET /health` every 5–10 minutes during the evaluation window if you want to prevent idle spin-down:
  ```bash
  curl -sf https://bytecity-hackathon.onrender.com/health
  ```

---

## 4. Incident Playbooks

### A. `POST /decide` Latency Approaching 8s or `422 COMPILATION_FAILED`
**Symptoms**: `RULES_UPDATE` or `SESSION_START` exceeds `7s` or logs `anthropic compilation error` / `groq compilation error`.  
**Immediate Mitigation**:
1. Check whether `ANTHROPIC_API_KEY` or `GROQ_API_KEY` is invalid/rate-limited (`401` / `429` in Render logs).
2. Emergency circuit breaker (no code change needed): set `RULE_MODE=parser` in hosting env vars to bypass all external LLM calls (`<1 ms` compilation, 100% deterministic coverage on §1.7 rules).
3. Verify recovery:
   ```bash
   ./run.sh verify https://bytecity-hackathon.onrender.com
   ```

### B. `400 UNKNOWN_SESSION` on Valid Subsequent Events
**Symptoms**: `SESSION_START` returns `200`, then `seq=2` immediately gets `400 UNKNOWN_SESSION`.  
**Root Causes & Fixes**:
1. **Multi-worker deployment**: Confirm the process is launched with `--workers 1` and only **1 instance/replica** is active.
2. **Container restart mid-night**: Check platform deploy/crash logs for OOM or rolling restart; free-tier memory pressure is unlikely unless `SESSION_TTL_S` is too high (reduce `SESSION_TTL_S=7200` if needed).

### C. Elevated `409 STALE_SEQ` or `409 PAYLOAD_MISMATCH`
**Diagnosis**:
- `STALE_SEQ`: Expected when an event arrives >`gap_timeout_ms` (1500 ms) after a subsequent event was already processed, or after a dropped sequence is abandoned. Confirm `gap_timeout_ms` in `SESSION_START` wasn't overridden unexpectedly.
- `PAYLOAD_MISMATCH`: Expected when a duplicate `seq` arrives with mutated fields (other than `received_at`, which [`fingerprint()`](app/session.py#L29) intentionally excludes).

### D. Emergency Rollback
1. Revert the breaking commit on `main` (`git revert <sha>`) or redeploy the last verified commit (`d050506` / `24d686f`) from the Render dashboard.
2. Confirm health and Night 0 pass immediately after rollback:
   ```bash
   curl -sf https://bytecity-hackathon.onrender.com/health
   ./run.sh replay https://bytecity-hackathon.onrender.com
   ```

---

## 5. Pre-Submission Security Checklist

Before making the repository public:
- Confirm `.env` is ignored (`git status --ignored -s` shows `!! .env`).
- Confirm `.env.example` has empty `ANTHROPIC_API_KEY=` and `GROQ_API_KEY=`.
- Confirm zero secrets exist in git history (`git rev-list --all`).
- Rotate any API key immediately in the provider console if it was ever pasted into a tracked file before cleanup.
