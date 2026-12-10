# Night Watch – Implementation & Verification Checklist

Verified against `.venv/bin/pytest -v` (**82 passed**) and `.venv/bin/python scripts/replay.py tests/fixtures/night0.json -v` (**7/7 deliveries match**).  
Items marked `[x]` are implemented **and** verified by automated tests or Night 0 replay. Items marked `[ ]` require manual execution/deployment or do not apply to the in-memory single-worker architecture.

---

## 1. API and Request Handling

### Endpoints
- [x] `GET /health` returns HTTP 200 and exact body `{"status":"ok"}` (`tests/test_engine.py::test_health`).
- [x] Works before the first session starts (`tests/test_engine.py::test_health`).
- [ ] Cold-start readiness verified on deployed public host within 90s allowance (pending deployment).
- [x] `POST /decide` accepts all 15 event types, returns JSON with exact HTTP status (`200` / `400` / `409` / `422`), and finishes well within 8s (`tests/test_adversarial.py`).

### Event Envelope & Schema
- [x] Validates `session_id` (str), `seq` (int >= 1), `type` (enum), `ts` (`YYYY-MM-DDTHH:MM:SS+06:00`), `received_at` (`YYYY-MM-DDTHH:MM:SS+06:00`), ignores extra undocumented fields, treats `memo` as optional/null, uses `ts` for chronology and never `received_at` (`app/validate.py`, `tests/test_engine.py::test_validation`, `tests/test_adversarial.py::test_all_15_event_types_and_extra_fields_ignored`).

### All 15 Event Types & Response Shape
- [x] All 15 event types (`SESSION_START`, `SESSION_END`, `RULES_UPDATE`, `ANALYST_VERDICT`, `LOGIN`, `SIM_SWAP`, `DEVICE_CHANGE`, `PASSWORD_RESET`, `BENEFICIARY_ADD`, `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`, `SALARY_CREDIT`, `REMITTANCE_IN`) handled (`tests/test_adversarial.py::test_all_15_event_types_and_extra_fields_ignored`).
- [x] Non-money events return exact `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}` (no `balance_after`).
- [x] Money events return `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, `facts` (enabled-rule built-ins & features only, `null` for missing, no `event.*` or disabled-rule facts), and `explanation` (`tests/test_adversarial.py::test_priority_tiebreak_disabled_stop_continue_default_and_facts_filtering`).

---

## 2. Session Management and Event Ordering

- [x] Session initialized on `SESSION_START` (`config.accounts`, balances, empty history, holds, frozen set, confirmed-fraud payees, hold capacity, active ruleset) and isolated per `session_id` (`app/session.py`, `tests/test_adversarial.py::test_two_concurrent_sessions_isolated_with_same_account_ids`).
- [x] `SESSION_END` returns ACK; session state retained until idle TTL (`SESSION_TTL_S`) so duplicate `SESSION_END` or late `STALE_SEQ` deliveries after `SESSION_END` still return exact expected responses (`tests/test_adversarial.py::test_duplicate_after_rules_update_and_nonmoney_duplicates`).
- [x] Out-of-order buffering, ascending `seq` processing, `gap_timeout_ms` abandonment, `409 STALE_SEQ`, `409 PAYLOAD_MISMATCH`, idempotent duplicates (even after `RULES_UPDATE`, `ANALYST_VERDICT`, `SESSION_START`), and ~30 concurrent requests (`tests/test_engine.py`, `tests/test_adversarial.py`).
- [x] Adversarial cases verified: `seq=4` before `seq=2`, `seq=2` while `SESSION_START` (`seq=1`) is in progress, simultaneous identical duplicates, simultaneous `PAYLOAD_MISMATCH`, missing `seq` before vs after timeout, identical account IDs across two concurrent nights (`tests/test_adversarial.py`).
- [ ] Server restart with pending buffered events (N/A: single-process in-memory architecture per `PLAN.md` and Problem Statement §12; no external DB persistence).

---

## 3. English Rule Compiler

- [x] Ruleset metadata (`version`, `default.decision`, `default.reason`, rule `id`, `priority`, `enabled`, `text`) and compiled output (`when`, `then.decision`, `then.reason`, `then.freeze`, `stop`) (`app/rules/compiler.py`, `app/rules/parser.py`).
- [x] Condition grammar: leaf, `all`, `any`, `not`, 5-level nesting, empty `all` (true), empty `any` (false), missing never raises, strict boolean result (`tests/test_adversarial.py::test_evaluator_empty_and_5level_nesting`).
- [x] All 10 operators (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any`, `is_missing`) with strict JSON type checking and Unicode NFC case-insensitive substring matching (`tests/test_adversarial.py::test_validation_zero_bool_and_unicode_nfc_strict_types`).
- [x] English conventions: exact numbers, string vs number types, booleans, null, list order, Bangla & case preservation, boundaries, nested grouping, negation, outcome-first/last, multi-sentence rules, no inferred/invented facts (`tests/test_parser.py` — 55 cases + `scripts/try_parse.py`).
- [x] Optional LLM fallback wired in `app/rules/llm.py` (`RULE_MODEL`, `ANTHROPIC_API_KEY`); currently inactive without `.env` / `ANTHROPIC_API_KEY` (untested against live Anthropic API without key).
- [x] Evaluation semantics: disabled rules skipped, `(priority, id)` code-point sorting, `stop`/`continue`, `default`, freeze only on final `DECLINE` when a matched `DECLINE` rule sets `freeze: true` (`tests/test_adversarial.py::test_priority_tiebreak_disabled_stop_continue_default_and_facts_filtering`).
- [x] `RULES_UPDATE` & `422 COMPILATION_FAILED` semantics: sequence consumed, duplicate `422`, `SESSION_START` 422 yields default-only night, `RULES_UPDATE` 422 retains prior rules (`tests/test_adversarial.py::test_compilation_failure_422_semantics`).

---

## 4. Facts and Feature Engine

- [x] All 36 `event.*` fields, all 8 built-in facts (`account.balance`, `txn.hour`, `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg`, `counterparty.is_new`, `counterparty.first_seen_days`, `counterparty.confirmed_fraud`, `counterparty.mins_since_beneficiary_add`), and all 49 `f.*` features implemented and exercised (`app/features.py`, `tests/test_adversarial.py::test_all_49_features_and_8_builtins_compute_cleanly`).
- [x] Exact feature semantics: `seq`-ordered history of all valid non-duplicates (including declined events), `ts` chronology, inclusive `[t - W, t]` boundaries, `t - W - 1s` exclusion, exact grouping keys, distinct JSON types (`"1"` vs `1`), current-event inclusion/exclusion, `0` vs `null`, missing key -> `null`, `null` memo behavior, rounded-down whole minutes, Dhaka calendar dates, history retained across `RULES_UPDATE` (`tests/test_adversarial.py::test_feature_window_boundaries_types_nulls_and_declined_history`).

---

## 5. Banking Ledger and Decision Pipeline

- [x] Exact 7-step decision pipeline order (`money in` -> `frozen` -> `insufficient funds` -> `rule engine` -> `hold capacity` -> `freeze` -> `apply & store`) (`app/session.py`, `tests/test_engine.py`, `tests/test_adversarial.py`).
- [x] Balance == amount succeeds, balance - 1 fails, concurrent balance race, `HOLD` + `FRAUD` release, `HOLD` + `LEGIT` capture, repeated verdicts idempotent, non-held `ANALYST_VERDICT` has no money effect while setting `confirmed_fraud` on `TRANSFER`, frozen account credits money-in and declines money-out, `INTERNAL` approved vs held credit timing, Dhaka hour capacity boundary (`tests/test_engine.py`, `tests/test_adversarial.py::test_ledger_exact_balance_race_verdicts_and_dhaka_hour_boundary`).

---

## 6. Validation, Reliability & Adversarial Tracker

- [x] All 16 validation/error codes (`MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT` source & internal receiver, `PAYLOAD_MISMATCH`, `STALE_SEQ`, `COMPILATION_FAILED`) verified (`tests/test_engine.py`, `tests/test_adversarial.py`).
- [x] Adversarial tracker:
  - [x] Event ordering: **8 / 8** passed
  - [x] Rules: **12 / 12** passed
  - [x] Features: **10 / 10** passed
  - [x] Ledger: **12 / 12** passed
  - [x] Reliability: **8 / 10** passed (`Service restart` and `Database unavailable` N/A for single-process in-memory state)
  - [x] Performance: 300-event history & 30 concurrent requests complete in `< 3s` (`tests/test_adversarial.py`).

---

## 7. Deployment & Submission Readiness

- [x] `requirements.txt` pinned to verified `.venv` package versions.
- [x] `Dockerfile` and `Procfile` configured for `0.0.0.0:$PORT` with `--workers 1` (single process).
- [x] `README.md` completed with setup, local/Docker run, architecture, rule compiler, feature engine, ledger, sample requests, and limitations.
- [x] `.gitignore` excludes `.env`, `.venv/`, `__pycache__/`, `.pytest_cache/`, `source/`.
- [ ] Optional: configure `.env` / hosting environment variable `ANTHROPIC_API_KEY` if LLM fallback is desired.
- [x] Initialize git commit, push to GitHub repository, and verify no secrets are committed.
- [ ] Deploy to public HTTPS host (`--workers 1`) and verify `GET /health` + `scripts/replay.py tests/fixtures/night0.json --url <URL>` externally.
- [ ] Record explanation video and submit URL + GitHub repo + video before 10:00 PM BST.
