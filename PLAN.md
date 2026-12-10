# Night Watch — Build Plan (BYTE CITY AI Hackathon, Mission 01)

**Deadline: submissions lock 10:00 PM (BST) today, 10 Dec 2026.** Must submit: deployed HTTPS base URL, GitHub repo, explanation video.
Service must stay up 10 Dec 10 PM → 12 Dec 10 PM.

Spec: `source/problem_set/*.pdf` · Practice night: `tests/fixtures/night0.json`

## What we build
One HTTP service: `GET /health` → `{"status":"ok"}`, `POST /decide` → one JSON response per event, within 8 s.
State is kept in memory per `session_id`. Run **one process / one worker**, because state is not shared between processes.

## Architecture (Python 3.13 + FastAPI, asyncio)

```
app/
  main.py         routes, JSON parsing, error responses
  validate.py     400 checks: MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, UNKNOWN_TYPE, UNKNOWN_SESSION, UNKNOWN_ACCOUNT
  session.py      Session state + sequencer (ordering, gaps, duplicates)
  pipeline.py     money-in / frozen / funds / rules / hold capacity / freeze / apply
  ledger.py       balances, holds (open/released/captured), frozen set, hourly hold counts
  features.py     built-in facts + every f.* feature, computed from history
  rules/
    compiler.py   English → compiled rule JSON (LLM + cache + validation)
    keywords.py   whitelist of every keyword (event.*, built-ins, f.*)
    evaluator.py  all/any/not + operators (strict types, missing → false)
scripts/replay.py replays night0.json (and our own nights) against a URL; diffs bodies
tests/            unit tests per component
```

### 1. Sequencer (Out-of-order 12, Idempotency 9, Concurrency 12)
Per-session `asyncio.Lock`, `next_seq`, `buffer{seq: (payload, Future)}`, `responses{seq: (status, body)}`, `given_up set`.
- Validate first. A 400 changes nothing and does not use up the seq.
- `seq` already answered: same payload → replay the stored response (also 422s), different payload → `409 PAYLOAD_MISMATCH`.
- `seq` in `given_up` (we skipped it after the gap timeout) → `409 STALE_SEQ`.
- `seq == next_seq` → process, then drain the buffer in order and resolve each waiting future.
- `seq > next_seq` → buffer it and await its future. Start a gap timer (`gap_timeout_ms` = 1500 ms) for `next_seq`. When it fires, mark that seq given up, advance, drain.
- If a duplicate of a buffered seq arrives, await the same future.
- SESSION_START creates the session. Anything before it → `UNKNOWN_SESSION`.

### 2. Ledger & pipeline (Ledger 10, Consequences 12)
Money-in = SALARY_CREDIT, REMITTANCE_IN. Money-out = TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY.
Pipeline order: credit → frozen → insufficient funds → rules → hold capacity (by Dhaka hour of `ts`) → freeze → apply/store.
- APPROVE debits the amount. HOLD reserves it. An approved INTERNAL transfer credits the receiver at once; a held one credits it only on LEGIT.
- ANALYST_VERDICT on an open HOLD: FRAUD releases the reserve, LEGIT captures it. FRAUD on any TRANSFER marks the payee `confirmed_fraud`.
- Non-money events → plain ACK, but every valid event goes into history, which the features read.

### 3. Rule compiler (Rule engine 14)
Rules arrive as English. Plan: **Claude API with the keyword table and the §1.7 conventions in the prompt**, plus few-shot examples from P-03. It returns the compiled-rule JSON.
- Compile every rule of a ruleset in parallel, with an ~6 s budget (the 8 s limit includes compiling).
- Cache by rule-text hash, since the same texts repeat across nights.
- Validate the output: operator set, value types, decision/reason enums. A fact name not in the whitelist is kept as-is, so it reads as *missing* (this is intended by the spec).
- On failure, retry once, then return `422 COMPILATION_FAILED`. A failed SESSION_START means default-only; a failed update keeps the previous ruleset.
- Stretch goal: a regex fast path for the common phrasings, with the LLM as the fallback.

### 4. Evaluator & facts (Facts & features 18)
- Rules are sorted by `(priority, id)`; disabled rules are skipped. Matches are collected and `stop` is honoured. Use the first matched rule's decision? → **check**: the spec gives `reason_codes` "from the matched rules", and the P-03 example has only one match. Confirm the multi-match semantics against hidden-night behaviour: *decision = first matching rule's decision; reason_codes = reasons of all matched rules in order (deduped); no match → default.* **Open question: re-read §1 / §10 before implementing.**
- `facts` = every fact or feature read by an **enabled** rule, excluding `event.*`. Missing values → `null`.
- Operators: eq/neq (same JSON type; bool ≠ int), gt/gte/lt/lte (numbers only, not bools), in/not_in, contains_any (NFC + lowercase), is_missing.
- Features: implement each row of the keyword table literally. Watch the details: windows are `[t−W, t]` with both ends included; "current also counts" only for agents_90m, card_max_120m, cp_senders_30m, out_sum_30m_inc, senders_15m, senders_to_cp_60m; "minutes since" rounds down; the key must match the current event's key.

### 5. Validation (7) & isolation (6)
Required fields per type, value types, enums (rail, entry_mode, verdict), the timestamp format `YYYY-MM-DDTHH:MM:SS+06:00`, positive integer amount, and `account_id` / INTERNAL counterparty present in `config.accounts`.

## Timeline (now → 10 PM)
| Time | Work |
|---|---|
| 6:20–7:00 | validate.py, sequencer, ledger, pipeline with a hard-coded P-03 ruleset → night0 replay passes |
| 7:00–7:50 | features.py (all rows) + evaluator + unit tests |
| 7:50–8:40 | LLM compiler + cache + whitelist; compile the P-03 texts and check them against §1.7's JSON |
| 8:40–9:10 | **Deploy** (Railway / Fly.io / a VPS, *not* a host that sleeps when idle) + push to GitHub |
| 9:10–9:40 | Stress tests: shuffled order, duplicates, dropped seqs, 30-request bursts, concurrent sessions |
| 9:40–9:55 | Record the explanation video, then submit the form |

## Env
```bash
cd ~/bytecity-hackathon
source .venv/bin/activate
cp .env.example .env              # add ANTHROPIC_API_KEY
uvicorn app.main:app --port 8000  # single worker
```
