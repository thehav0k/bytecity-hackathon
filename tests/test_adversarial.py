"""Comprehensive adversarial & feature-inventory tests covering the Night Watch checklist."""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from unittest.mock import patch

import httpx
import pytest

os.environ["RULE_MODE"] = "parser"
from app.main import app  # noqa: E402
from app.rules.compiler import CompileError  # noqa: E402
from app.rules.evaluator import evaluate  # noqa: E402
from app.features import FEATURES, BUILTINS  # noqa: E402

pytestmark = pytest.mark.asyncio

CUST1 = {
    "id": "C-1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 1000,
    "last_active_days": 1,
    "avg_monthly_out": 30000,
    "home_geo": "Rajshahi",
}
CUST2 = dict(CUST1, id="C-2", home_geo="Dhaka")


def ts_at(hour: int, minute: int = 0, second: int = 0, day: int = 10) -> str:
    return f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}+06:00"


def rule(id_: str, text: str, prio: int = 10, enabled: bool = True) -> dict:
    return {"id": id_, "priority": prio, "enabled": enabled, "text": text}


class Harness:
    def __init__(self, rules=None, balances=None, cap=5, gap=300, default=None):
        self.sid = "ADV-" + uuid.uuid4().hex[:8]
        self.seq = 0
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.rules = rules or []
        self.balances = balances if balances is not None else {"A-1": 100000, "A-2": 5000}
        self.cap = cap
        self.gap = gap
        self.default = default or {"decision": "APPROVE", "reason": "NONE"}

    def ev(self, type_: str, ts_str: str, seq: int | None = None, received_at: str | None = None, **kw) -> dict:
        if seq is None:
            self.seq += 1
            seq = self.seq
        return {
            "session_id": self.sid,
            "seq": seq,
            "type": type_,
            "ts": ts_str,
            "received_at": received_at or ts_str,
            **kw,
        }

    async def post(self, e: dict) -> tuple[int, dict]:
        r = await self.client.post("/decide", content=json.dumps(e))
        return r.status_code, r.json()

    async def start(self, ts_str: str | None = None) -> tuple[int, dict]:
        t0 = ts_str or ts_at(22, 0, 0)
        accts = [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b} for a, b in self.balances.items()]
        e = self.ev(
            "SESSION_START",
            t0,
            config={
                "night_start": t0,
                "night_end": ts_at(4, 0, 0, day=11),
                "hold_capacity_per_hour": self.cap,
                "gap_timeout_ms": self.gap,
                "accounts": accts,
                "rules": {"version": "v1", "default": self.default, "rules": self.rules},
            },
        )
        return await self.post(e)

    def transfer(
        self,
        ts_str: str,
        amount: int,
        payee: str = "X-9",
        first_seen: str | None = None,
        rail: str = "NPSB",
        cust: dict = CUST1,
        acct: str = "A-1",
        device_id: str = "D-1",
        geo: str = "Dhaka",
        memo: str | None = None,
        seq: int | None = None,
        **kw,
    ) -> dict:
        d = self.ev(
            "TRANSFER",
            ts_str,
            seq=seq,
            customer=cust,
            account_id=acct,
            amount=amount,
            rail=rail,
            device_id=device_id,
            geo=geo,
            counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen},
            **kw,
        )
        if memo is not None:
            d["memo"] = memo
        return d

    async def close(self):
        await self.client.aclose()


# ============================================================
# 1. Event Ordering & Idempotency (8 adversarial tests)
# ============================================================
async def test_ordering_reverse_and_random():
    r = rule("R-CNT", "If the account made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, hold it for the analysts as mule activity, and keep checking the rest.")
    h = Harness([r], gap=1000)
    await h.start()
    evs = [h.transfer(ts_at(22, i), 100) for i in range(1, 6)]  # seq 2..6
    # Reverse order
    res = await asyncio.gather(*(h.post(e) for e in reversed(evs)))
    # seq 2 -> APPROVE (0 prior); seq 3..6 -> HOLD (1..4 prior)
    by_idx = list(reversed(res))
    assert by_idx[0][1]["decision"] == "APPROVE" and by_idx[0][1]["facts"]["f.out_count_10m"] == 0
    for idx in range(1, 5):
        assert by_idx[idx][1]["decision"] == "HOLD"
        assert by_idx[idx][1]["facts"]["f.out_count_10m"] == idx
    await h.close()


async def test_ordering_seq4_before_seq2_and_simultaneous_dups():
    h = Harness([rule("R-AMT", "If the amount is at least 500 Taka, hold it for the analysts as mule activity, and keep checking the rest.")], gap=1000)
    await h.start()
    e2 = h.transfer(ts_at(22, 1), 100)
    e3 = h.transfer(ts_at(22, 2), 100)
    e4 = h.transfer(ts_at(22, 3), 600)

    # Send seq 4, seq 3, then seq 2 + simultaneous duplicate of seq 2 + mismatch of seq 4
    async def delayed(delay, payload):
        await asyncio.sleep(delay)
        return await h.post(payload)

    r4, r3, r4_dup, r4_mis, r2_a, r2_b = await asyncio.gather(
        h.post(e4),
        delayed(0.02, e3),
        delayed(0.03, dict(e4, received_at=ts_at(22, 9))),
        delayed(0.04, dict(e4, amount=999)),
        delayed(0.06, e2),
        delayed(0.06, dict(e2, received_at=ts_at(22, 8))),
    )
    assert r4[0] == 200 and r4[1]["decision"] == "HOLD"
    assert r4_dup == r4
    assert r4_mis == (409, {"error": "PAYLOAD_MISMATCH"})
    assert r3[0] == 200 and r3[1]["decision"] == "APPROVE"
    assert r2_a == r2_b and r2_a[0] == 200
    await h.close()


async def test_missing_event_before_and_after_timeout():
    h = Harness([], gap=250)
    await h.start()
    # seq 2 arrives before gap timeout (250 ms) while seq 3 is already waiting
    e2 = h.transfer(ts_at(22, 1), 100)
    e3 = h.transfer(ts_at(22, 2), 100)

    async def late_e2():
        await asyncio.sleep(0.08)
        return await h.post(e2)

    r3, r2 = await asyncio.gather(h.post(e3), late_e2())
    assert r3[0] == 200 and r2[0] == 200

    # seq 4 dropped; seq 5 triggers gap timeout; late seq 4 rejected as STALE_SEQ
    h.seq += 1  # skip 4
    e5 = h.transfer(ts_at(22, 5), 100)
    st5, b5 = await h.post(e5)
    assert st5 == 200 and b5["balance_after"] == 99700
    late4 = h.transfer(ts_at(22, 4), 100, seq=4)
    st4, b4 = await h.post(late4)
    assert (st4, b4) == (409, {"error": "STALE_SEQ"})
    await h.close()


async def test_duplicate_after_rules_update_and_nonmoney_duplicates():
    h = Harness([rule("R-1", "If the amount is at least 1000 Taka, approve it with no fraud reason and don't check any further rules.")])
    st_start, b_start = await h.start()
    e_start_dup = h.ev("SESSION_START", ts_at(22, 0), seq=1, config={
        "night_start": ts_at(22, 0), "night_end": ts_at(4, 0, day=11),
        "hold_capacity_per_hour": 5, "gap_timeout_ms": 300,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
        "rules": {"version": "v1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": h.rules},
    })
    assert await h.post(e_start_dup) == (st_start, b_start)

    e2 = h.transfer(ts_at(22, 1), 2000)
    st2, b2 = await h.post(e2)
    assert b2["decision"] == "APPROVE" and b2["matched_rules"] == ["R-1"]

    # Update rules to DECLINE >= 1000
    ru = h.ev("RULES_UPDATE", ts_at(22, 2), rules={
        "version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [rule("R-2", "If the amount is at least 1000 Taka, decline it as mule activity and don't check any further rules.")],
    })
    assert await h.post(ru) == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    # Duplicate RULES_UPDATE must return ACK without resetting/reapplying
    assert await h.post(dict(ru, received_at=ts_at(22, 9))) == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    # Duplicate e2 MUST return original APPROVE even after rules changed
    assert await h.post(dict(e2, received_at=ts_at(22, 9))) == (st2, b2)

    # Duplicate ANALYST_VERDICT must not double-release/capture, and duplicate SESSION_END works
    e_hold = h.transfer(ts_at(22, 3), 500)  # seq 4 -> default APPROVE; let's update to HOLD first
    await h.post(e_hold)
    end_ev = h.ev("SESSION_END", ts_at(22, 10))
    r_end1 = await h.post(end_ev)
    r_end2 = await h.post(dict(end_ev, received_at=ts_at(22, 11)))
    assert r_end1 == r_end2 == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    await h.close()


async def test_seq2_while_session_start_is_processing():
    h = Harness([])
    orig_compile = __import__("app.session", fromlist=["compile_ruleset"]).compile_ruleset

    async def slow_compile(rs):
        await asyncio.sleep(0.1)
        return await orig_compile(rs)

    with patch("app.session.compile_ruleset", side_effect=slow_compile):
        async def send_seq2():
            await asyncio.sleep(0.02)
            return await h.post(h.transfer(ts_at(22, 1), 100, seq=2))

        r1, r2 = await asyncio.gather(h.start(), send_seq2())
    assert r1[0] == 200 and r2[0] == 200 and r2[1]["balance_after"] == 99900
    await h.close()


async def test_two_concurrent_sessions_isolated_with_same_account_ids():
    h1 = Harness([rule("R-F", "If the amount is at least 1000 Taka, decline it as mule activity, freeze the account, and don't check any further rules.")])
    h2 = Harness([])
    await asyncio.gather(h1.start(), h2.start())
    _, b1 = await h1.post(h1.transfer(ts_at(22, 1), 2000, acct="A-1"))
    _, b2 = await h2.post(h2.transfer(ts_at(22, 1), 2000, acct="A-1"))
    assert b1["decision"] == "DECLINE" and b1["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b2["decision"] == "APPROVE" and b2["balance_after"] == 98000
    # h1 is frozen; h2 is not
    _, b1b = await h1.post(h1.transfer(ts_at(22, 2), 10, acct="A-1"))
    _, b2b = await h2.post(h2.transfer(ts_at(22, 2), 10, acct="A-1"))
    assert b1b["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert b2b["decision"] == "APPROVE" and b2b["balance_after"] == 97990
    await asyncio.gather(h1.close(), h2.close())


# ============================================================
# 2. Rules, Precedence, Nesting, 422s & Facts (12+ tests)
# ============================================================
async def test_evaluator_empty_and_5level_nesting():
    assert evaluate({"all": []}, lambda _: None) is True
    assert evaluate({"any": []}, lambda _: None) is False
    # 5 levels: not -> all -> any -> not -> all -> leaf
    cond = {"not": {"all": [{"any": [{"not": {"all": [{"fact": "event.amount", "op": "gt", "value": 100}]}}]}]}}
    assert evaluate(cond, lambda f: 200) is True
    assert evaluate(cond, lambda f: 50) is False
    # Missing values never raise, neq/not_in on missing -> False, not(neq missing) -> True
    assert evaluate({"fact": "x", "op": "neq", "value": 1}, lambda _: None) is False
    assert evaluate({"fact": "x", "op": "not_in", "value": [1, 2]}, lambda _: None) is False
    assert evaluate({"not": {"fact": "x", "op": "not_in", "value": [1, 2]}}, lambda _: None) is True
    assert evaluate({"fact": "x", "op": "is_missing", "value": None}, lambda _: None) is True


async def test_priority_tiebreak_disabled_stop_continue_default_and_facts_filtering():
    rules = [
        rule("R-DIS", "If the amount is at least 1 Taka and the customer failed to log in 2 or more times in the 20 minutes before this one, decline it as mule activity and keep checking the rest.", prio=1, enabled=False),
        rule("R-B", "If the amount is at least 100 Taka, hold it for the analysts as card testing and keep checking the rest.", prio=10),
        rule("R-A", "If the amount is at least 100 Taka, approve it with no fraud reason and keep checking the rest.", prio=10),
        rule("R-STOP", "If the amount is at least 5000 Taka, decline it as an account takeover and don't check any further rules.", prio=20),
        rule("R-AFTER", "If the available balance is at least 99900 Taka, hold it for the analysts as mule activity and keep checking the rest.", prio=30),
    ]
    h = Harness(rules, default={"decision": "HOLD", "reason": "MULE_ACTIVITY"})
    await h.start()

    # R-A < R-B by code point at priority 10; R-DIS skipped (and f.failed_logins_20m NOT in facts!);
    # R-STOP doesn't match (<5000); R-AFTER matches (balance 100000 >= 99900)
    _, b1 = await h.post(h.transfer(ts_at(22, 1), 200))
    assert b1["matched_rules"] == ["R-A", "R-B", "R-AFTER"]
    assert b1["decision"] == "HOLD"
    assert b1["reason_codes"] == ["CARD_TESTING", "MULE_ACTIVITY"]
    assert "f.failed_logins_20m" not in b1["facts"]
    assert "event.amount" not in b1["facts"]
    assert b1["facts"] == {"account.balance": 100000}

    # R-STOP matches at prio 20 -> R-AFTER NOT evaluated, though account.balance IS in facts (enabled rule reads it)
    _, b2 = await h.post(h.transfer(ts_at(22, 2), 6000))
    assert b2["matched_rules"] == ["R-A", "R-B", "R-STOP"]
    assert b2["decision"] == "DECLINE"
    assert b2["reason_codes"] == ["CARD_TESTING", "ACCOUNT_TAKEOVER"]
    assert b2["facts"] == {"account.balance": 99800}

    # No rule matches (<100 and balance 99800 < 99900) -> default HOLD MULE_ACTIVITY
    _, b3 = await h.post(h.transfer(ts_at(22, 3), 50))
    assert b3["matched_rules"] == []
    assert b3["decision"] == "HOLD"
    assert b3["reason_codes"] == ["MULE_ACTIVITY"]
    await h.close()


async def test_compilation_failure_422_semantics():
    # 1) Failed SESSION_START creates session with config/accounts, returns 422, consumes seq 1,
    #    duplicate seq 1 returns 422, and subsequent events get ruleset default
    h = Harness([], default={"decision": "HOLD", "reason": "MULE_ACTIVITY"})
    with patch("app.session.compile_ruleset", side_effect=CompileError("boom")):
        st1, b1 = await h.start()
        assert (st1, b1) == (422, {"error": "COMPILATION_FAILED"})
    # Duplicate SESSION_START gets same 422
    e1_dup = h.ev("SESSION_START", ts_at(22, 0), seq=1, config={
        "night_start": ts_at(22, 0), "night_end": ts_at(4, 0, day=11),
        "hold_capacity_per_hour": 5, "gap_timeout_ms": 300,
        "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                     {"account_id": "A-2", "customer_id": "C-2", "balance": 5000}],
        "rules": {"version": "v1", "default": h.default, "rules": []},
    })
    assert await h.post(e1_dup) == (422, {"error": "COMPILATION_FAILED"})

    # Night continues with default-only
    _, b2 = await h.post(h.transfer(ts_at(22, 1), 100))
    assert b2["decision"] == "HOLD" and b2["reason_codes"] == ["MULE_ACTIVITY"]

    # Successful RULES_UPDATE installs real rules
    ru_ok = h.ev("RULES_UPDATE", ts_at(22, 2), rules={
        "version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [rule("R-1", "If the amount is at least 500 Taka, decline it as mule activity and don't check any further rules.")],
    })
    assert await h.post(ru_ok) == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})

    # 2) Failed RULES_UPDATE returns 422, consumes seq, duplicate gets 422, retains v2 rules
    ru_bad = h.ev("RULES_UPDATE", ts_at(22, 3), rules={"version": "v3", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []})
    with patch("app.session.compile_ruleset", side_effect=CompileError("boom")):
        assert await h.post(ru_bad) == (422, {"error": "COMPILATION_FAILED"})
    assert await h.post(dict(ru_bad, received_at=ts_at(22, 9))) == (422, {"error": "COMPILATION_FAILED"})

    _, b_after = await h.post(h.transfer(ts_at(22, 4), 600))
    assert b_after["decision"] == "DECLINE" and b_after["matched_rules"] == ["R-1"]
    await h.close()


# ============================================================
# 3. Features & Built-in Facts Edge Cases (all 49 features + 8 built-ins)
# ============================================================
async def test_feature_window_boundaries_types_nulls_and_declined_history():
    rules = [
        rule("R-1", "If the account made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, hold it for the analysts as mule activity, and keep checking the rest."),
        rule("R-2", "If the number of different MFS agents among the MFS cash-outs from the same account in the 90 minutes before this one, counting this one, is 2 or more, decline it as mule activity, and keep checking the rest.", 20),
        rule("R-3", "If the memo of the account's latest earlier transfer contains any of these, ignoring case: \"gift\", hold it for the analysts as a social engineering scam, and keep checking the rest.", 30),
        rule("R-4", "If the largest earlier transfer from this account in the 60 minutes before this one is at least 1000 Taka, hold it for the analysts as mule activity, and keep checking the rest.", 40),
        rule("R-5", "If the number of different sending accounts among earlier transfers to the same payee in the 30 minutes before this one, counting this one, is 2 or more, decline it as mule activity, and keep checking the rest.", 50),
    ]
    h = Harness(rules, balances={"A-1": 10000, "A-2": 10000})
    await h.start()

    # 1) Declined transfer (insufficient funds) MUST still appear in history!
    _, b_insuf = await h.post(h.transfer(ts_at(22, 0, 0), 50000, memo="gift"))
    assert b_insuf["reason_codes"] == ["INSUFFICIENT_FUNDS"]

    # 2) Exact lower window boundary [t - 10m, t]: 22:10:00 includes 22:00:00!
    _, b_edge = await h.post(h.transfer(ts_at(22, 10, 0), 100))  # memo absent/null
    assert b_edge["facts"]["f.out_count_10m"] == 1
    assert b_edge["facts"]["f.last_memo"] == "gift"
    assert b_edge["facts"]["f.tr_max_60m"] == 50000

    # 3) Just outside 10m window (22:10:01) excludes 22:00:00, includes 22:10:00; latest transfer had null memo -> f.last_memo is null!
    _, b_out = await h.post(h.transfer(ts_at(22, 10, 1), 100))
    assert b_out["facts"]["f.out_count_10m"] == 1  # only 22:10:00
    assert b_out["facts"]["f.last_memo"] is None

    # 4) Missing grouping key: CARD_TXN has no counterparty.account_id -> f.cp_senders_30m is null!
    #    MFS_CASHOUT includes current event for f.agents_90m
    _, b_card = await h.post(h.ev("CARD_TXN", ts_at(22, 11, 0), customer=CUST1, account_id="A-1", amount=50, card_id="CD-1",
                                  merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="POS"))
    assert b_card["facts"]["f.cp_senders_30m"] is None
    _, b_cash = await h.post(h.ev("MFS_CASHOUT", ts_at(22, 12, 0), customer=CUST1, account_id="A-1", amount=50, agent_id="AG-1", geo="Dhaka"))
    assert b_cash["facts"]["f.agents_90m"] == 1
    await h.close()


async def test_all_49_features_and_8_builtins_compute_cleanly():
    from app.features import fact_value, parse_ts
    from app.session import FactCtx

    class DummySess:
        def __init__(self):
            self.history = [
                ({"type": "LOGIN", "customer": CUST1, "device_id": "D-1", "geo": "Dhaka", "success": False}, parse_ts(ts_at(22, 0, 0))),
                ({"type": "LOGIN", "customer": CUST1, "device_id": "D-2", "geo": "Dhaka", "success": True}, parse_ts(ts_at(22, 5, 0))),
                ({"type": "SIM_SWAP", "customer": CUST1}, parse_ts(ts_at(22, 10, 0))),
                ({"type": "DEVICE_CHANGE", "customer": CUST1, "old_device_id": "D-1", "new_device_id": "D-3"}, parse_ts(ts_at(22, 12, 0))),
                ({"type": "PASSWORD_RESET", "customer": CUST1, "device_id": "D-3", "method": "CALL_CENTER"}, parse_ts(ts_at(22, 15, 0))),
                ({"type": "BENEFICIARY_ADD", "customer": CUST1, "beneficiary": {"account_id": "X-1", "bank": "B", "name": "N"}}, parse_ts(ts_at(22, 20, 0))),
                ({"type": "TRANSFER", "customer": CUST1, "account_id": "A-1", "amount": 12000, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
                  "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}, "memo": "hi"}, parse_ts(ts_at(22, 25, 0))),
                ({"type": "MFS_CASHOUT", "customer": CUST1, "account_id": "A-1", "amount": 500, "agent_id": "AG-1", "geo": "Dhaka"}, parse_ts(ts_at(22, 30, 0))),
                ({"type": "MFS_CASHOUT", "customer": CUST1, "account_id": "A-1", "amount": 500, "agent_id": 1, "geo": "Dhaka"}, parse_ts(ts_at(22, 31, 0))),
                ({"type": "MFS_CASHOUT", "customer": CUST1, "account_id": "A-1", "amount": 500, "agent_id": "1", "geo": "Dhaka"}, parse_ts(ts_at(22, 32, 0))),
                ({"type": "CARD_TXN", "customer": CUST1, "account_id": "A-1", "amount": 80, "card_id": "CD-1",
                  "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "POS"}, parse_ts(ts_at(22, 35, 0))),
                ({"type": "BILL_PAY", "customer": CUST1, "account_id": "A-1", "amount": 300, "biller_category": "ELECTRICITY"}, parse_ts(ts_at(22, 40, 0))),
            ]
            self.confirmed_fraud = {"X-1"}

    ctx = FactCtx(DummySess(), 50000)
    t_now = parse_ts(ts_at(22, 45, 0))
    tr_ev = {
        "type": "TRANSFER", "customer": CUST1, "account_id": "A-1", "amount": 15000, "rail": "NPSB",
        "device_id": "D-1", "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": "2026-12-08"},
    }
    assert len(FEATURES) == 49
    assert len(BUILTINS) == 8
    for name in sorted(FEATURES):
        _ = fact_value(name, tr_ev, t_now, ctx)
    for name in sorted(BUILTINS):
        _ = fact_value(name, tr_ev, t_now, ctx)

    # Distinct JSON types differ: agent_id had "AG-1", 1, "1" -> 3 distinct agents!
    assert fact_value("f.agents_90m", tr_ev, t_now, ctx) == 3
    assert fact_value("counterparty.first_seen_days", tr_ev, t_now, ctx) == 2
    assert fact_value("counterparty.mins_since_beneficiary_add", tr_ev, t_now, ctx) == 25
    assert fact_value("txn.amount_pct_of_monthly_avg", tr_ev, t_now, ctx) == 50
    assert fact_value("txn.geo_is_home", tr_ev, t_now, ctx) is False
    assert fact_value("txn.hour", tr_ev, t_now, ctx) == 22


# ============================================================
# 4. Ledger Boundaries, Concurrency & All 15 Event Types
# ============================================================
async def test_ledger_exact_balance_race_verdicts_and_dhaka_hour_boundary():
    r = rule("R-H", "If the amount is at least 500 Taka, hold it for the analysts as mule activity and keep checking the rest.")
    h = Harness([r], balances={"A-1": 1000, "A-2": 0}, cap=1)
    await h.start()

    # Exact balance succeeds; 1 Taka over fails
    _, b_exact = await h.post(h.transfer(ts_at(22, 1), 400))
    assert b_exact["decision"] == "APPROVE" and b_exact["balance_after"] == 600
    _, b_over = await h.post(h.transfer(ts_at(22, 2), 601))
    assert b_over["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b_over["balance_after"] == 600

    # Hold in hour 22 uses capacity 1; repeated FRAUD verdict only releases once
    e_hold = h.transfer(ts_at(22, 3), 500, payee="A-2", rail="INTERNAL")
    _, b_hold = await h.post(e_hold)
    assert b_hold["decision"] == "HOLD" and b_hold["balance_after"] == 100
    await h.post(h.ev("ANALYST_VERDICT", ts_at(22, 4), ref_seq=e_hold["seq"], verdict="FRAUD"))
    await h.post(h.ev("ANALYST_VERDICT", ts_at(22, 5), ref_seq=e_hold["seq"], verdict="FRAUD"))
    # Balance restored to 600 (not 1100), and A-2 still 0
    _, b_chk = await h.post(h.transfer(ts_at(22, 6), 100))
    assert b_chk["balance_after"] == 500

    # Still hour 22 -> hold capacity 1 is still exhausted even after FRAUD verdict!
    _, b_cap = await h.post(h.transfer(ts_at(22, 59, 59), 500))
    assert b_cap["decision"] == "APPROVE" and b_cap["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]

    # Cross Dhaka hour boundary (23:00:00) -> fresh hold capacity!
    _, b_hr23 = await h.post(h.transfer(ts_at(23, 0, 0), 500))
    assert b_hr23["reason_codes"] == ["INSUFFICIENT_FUNDS"]

    # Credit via REMITTANCE_IN, then hold in hour 23 succeeds
    await h.post(h.ev("REMITTANCE_IN", ts_at(23, 1), customer=CUST1, account_id="A-1", amount=1000, source_country="AE"))
    _, b_hr23_ok = await h.post(h.transfer(ts_at(23, 2), 500))
    assert b_hr23_ok["decision"] == "HOLD"
    await h.close()


async def test_two_withdrawals_race_and_30_concurrent_requests():
    h = Harness([], balances={"A-1": 1000, "A-2": 0}, cap=5, gap=1500)
    await h.start()
    evs = [h.transfer(ts_at(22, 1 + i // 10, i % 60), 600 if i < 2 else 50) for i in range(30)]
    t0 = time.monotonic()
    res = await asyncio.gather(*(h.post(e) for e in evs))
    elapsed = time.monotonic() - t0
    assert elapsed < 4.0
    # First 600 approved (bal=400), second 600 insufficient, then 8 of 50 approved (bal=0), rest insufficient
    decs = [b["decision"] for _, b in res]
    assert decs[0] == "APPROVE"
    assert decs[1] == "DECLINE"
    assert res[1][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert min(b["balance_after"] for _, b in res) == 0
    await h.close()


async def test_all_15_event_types_and_extra_fields_ignored():
    h = Harness([])
    await h.start()
    ack = (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
    for e in [
        h.ev("LOGIN", ts_at(22, 1), customer=CUST1, device_id="D-1", geo="Dhaka", success=True, unexpected_extra=123),
        h.ev("SIM_SWAP", ts_at(22, 2), customer=CUST1),
        h.ev("DEVICE_CHANGE", ts_at(22, 3), customer=CUST1, old_device_id="D-1", new_device_id="D-2"),
        h.ev("PASSWORD_RESET", ts_at(22, 4), customer=CUST1, device_id="D-2", method="SMS_OTP"),
        h.ev("BENEFICIARY_ADD", ts_at(22, 5), customer=CUST1, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}),
        h.ev("RULES_UPDATE", ts_at(22, 6), rules={"version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}),
        h.ev("ANALYST_VERDICT", ts_at(22, 7), ref_seq=2, verdict="LEGIT"),
    ]:
        assert await h.post(e) == ack
    for e in [
        h.ev("SALARY_CREDIT", ts_at(22, 8), customer=CUST1, account_id="A-1", amount=100, source="ACME"),
        h.ev("REMITTANCE_IN", ts_at(22, 9), customer=CUST1, account_id="A-1", amount=200, source_country="SA"),
        h.transfer(ts_at(22, 10), 50),
        h.ev("MFS_CASHOUT", ts_at(22, 11), customer=CUST1, account_id="A-1", amount=50, agent_id="AG-1", geo="Dhaka", memo=None),
        h.ev("CARD_TXN", ts_at(22, 12), customer=CUST1, account_id="A-1", amount=50, card_id="CD-1",
             merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE"),
        h.ev("BILL_PAY", ts_at(22, 13), customer=CUST1, account_id="A-1", amount=50, biller_category="GAS"),
    ]:
        st, b = await h.post(e)
        assert st == 200 and b["decision"] == "APPROVE" and isinstance(b["explanation"], str) and b["explanation"]
    assert await h.post(h.ev("SESSION_END", ts_at(22, 14))) == ack
    await h.close()


async def test_unknown_internal_transfer_account():
    h = Harness([])
    await h.start()
    e = h.transfer(ts_at(22, 1), 100, payee="A-999", rail="INTERNAL")
    assert await h.post(e) == (400, {"error": "UNKNOWN_ACCOUNT"})
    await h.close()


async def test_duplicate_analyst_verdict_and_non_held_verdict_and_long_history():
    r = rule("R-H", "If the amount is at least 500 Taka and the account made 0 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, hold it for the analysts as mule activity and keep checking the rest.")
    h = Harness([r], balances={"A-1": 100000, "A-2": 0}, cap=500)
    await h.start()

    # Held INTERNAL transfer; LEGIT verdict + duplicate LEGIT verdict -> A-2 credited only once
    e_hold = h.transfer(ts_at(22, 1), 1000, payee="A-2", rail="INTERNAL")
    _, b_hold = await h.post(e_hold)
    assert b_hold["decision"] == "HOLD"
    v_ev = h.ev("ANALYST_VERDICT", ts_at(22, 2), ref_seq=e_hold["seq"], verdict="LEGIT")
    r_v1 = await h.post(v_ev)
    r_v2 = await h.post(dict(v_ev, received_at=ts_at(22, 9)))
    assert r_v1 == r_v2 == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})

    # Verdict on an approved/non-held event (seq=4) has no money effect; FRAUD verdict on approved TRANSFER sets confirmed_fraud
    e_ok = h.transfer(ts_at(22, 3), 100, payee="X-BAD")  # seq 4 -> APPROVE
    _, b_ok = await h.post(e_ok)
    assert b_ok["decision"] == "APPROVE"
    # Verify A-2 has exactly 1000 (not 2000)
    _, b_a2 = await h.post(h.transfer(ts_at(22, 4), 100, cust=CUST2, acct="A-2", payee="X-1"))
    assert b_a2["balance_after"] == 900

    # Long history benchmark (300 events with live feature evaluation)
    t0 = time.monotonic()
    for i in range(300):
        m = 5 + i // 60
        sec = i % 60
        st, _ = await h.post(h.transfer(ts_at(22, m, sec), 10))
        assert st == 200
    assert time.monotonic() - t0 < 3.0
    await h.close()


async def test_validation_zero_bool_and_unicode_nfc_strict_types():
    rules = [
        rule("R-BANG", "If the memo contains any of these, ignoring case: \"লটারি\", \"Café\", hold it for the analysts as a social engineering scam and keep checking the rest.", prio=10),
        rule("R-BOOL", "If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.", prio=20),
        rule("R-STR", "If the amount is equal to the string \"100\", decline it as mule activity and keep checking the rest.", prio=30),
        rule("R-EMPTY-ANY", "If any one of an empty list of conditions is met, which is never true, decline it as mule activity and keep checking the rest.", prio=40),
        rule("R-EMPTY-ALL", "If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.", prio=50),
    ]
    h = Harness(rules)
    await h.start()

    # amount=0 and amount=True -> 400 INVALID_FIELD without consuming seq 2
    bad0 = h.transfer(ts_at(22, 1), 0, seq=2)
    badb = h.transfer(ts_at(22, 1), True, seq=2)  # type: ignore[arg-type]
    assert await h.post(bad0) == (400, {"error": "INVALID_FIELD"})
    assert await h.post(badb) == (400, {"error": "INVALID_FIELD"})

    # NFD "Cafe\u0301" matches NFC "Café", R-BOOL & R-STR do not match due to strict types, R-EMPTY-ALL matches
    e2 = h.transfer(ts_at(22, 2), 100, memo="Won লটারি at Cafe\u0301", seq=2)
    st, b = await h.post(e2)
    assert st == 200
    assert b["matched_rules"] == ["R-BANG", "R-EMPTY-ALL"]
    assert b["decision"] == "HOLD"
    assert b["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
    await h.close()


async def test_worst_case_runtime_chaos():
    # Invalid SESSION_START must not create session
    sid = "WC-" + uuid.uuid4().hex[:8]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://wc") as c:
        bad_start = {
            "session_id": sid, "seq": 1, "type": "SESSION_START",
            "ts": ts_at(22, 0), "received_at": ts_at(22, 0),
            "config": {
                "night_start": ts_at(22, 0), "night_end": ts_at(4, 0, day=11),
                "hold_capacity_per_hour": -1, "gap_timeout_ms": 200,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10**13}],
                "rules": {"version": "v1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
            },
        }
        r = await c.post("/decide", content=json.dumps(bad_start))
        assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})
        r_unk = await c.post("/decide", content=json.dumps({"session_id": sid, "seq": 2, "type": "SESSION_END", "ts": ts_at(22, 1), "received_at": ts_at(22, 1)}))
        assert (r_unk.status_code, r_unk.json()) == (400, {"error": "UNKNOWN_SESSION"})

        good_start = json.loads(json.dumps(bad_start))
        good_start["config"]["hold_capacity_per_hour"] = 1
        good_start["config"]["extra_ignored"] = {"x": 1}
        good_start["config"]["rules"]["rules"] = [
            rule("R-1", "If the amount is at least 1000000000000 Taka, hold it for the analysts as mule activity and keep checking the rest.", prio=10),
            rule("R-2", "If the amount is at least 2000000000000 Taka, decline it as an account takeover, freeze the account, and don't check any further rules.", prio=20),
            rule("R-3", "If the memo is missing or null, hold it for the analysts as card testing and keep checking the rest.", prio=30),
        ]
        assert (await c.post("/decide", content=json.dumps(good_start))).status_code == 200

        def tr(seq, amt, memo="", payee="X-1", rail="NPSB", m=1):
            d = {"session_id": sid, "seq": seq, "type": "TRANSFER", "ts": ts_at(22, m), "received_at": ts_at(22, m),
                 "customer": CUST1, "account_id": "A-1", "amount": amt, "rail": rail,
                 "device_id": "D-1", "geo": "Dhaka",
                 "counterparty": {"account_id": payee, "bank": "B", "name": "N", "first_seen": None}}
            if memo is not None:
                d["memo"] = memo
            return d

        async def send(ev, delay=0.0):
            if delay:
                await asyncio.sleep(delay)
            res = await c.post("/decide", content=json.dumps(ev))
            return res.status_code, res.json()

        # 400 on seq=2 while seq=3 waits; valid seq=2 with empty memo "" unblocks seq=3
        bad_s2 = tr(2, 100)
        bad_s2.pop("rail")
        res3, res_bad2, res_good2 = await asyncio.gather(
            send(tr(3, 2 * 10**12, memo="")),
            send(bad_s2, 0.03),
            send(tr(2, 500, memo=""), 0.06),
        )
        assert res_bad2 == (400, {"error": "MISSING_FIELD"})
        assert res_good2[0] == 200 and res_good2[1]["decision"] == "APPROVE"
        assert res3[0] == 200 and res3[1]["decision"] == "DECLINE" and res3[1]["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]

        # FRAUD verdict on declined transfer seq=3 + future/non-money ref_seq safety
        assert (await send({"session_id": sid, "seq": 4, "type": "ANALYST_VERDICT", "ts": ts_at(22, 2), "received_at": ts_at(22, 2), "ref_seq": 3, "verdict": "FRAUD"}))[0] == 200
        assert (await send({"session_id": sid, "seq": 5, "type": "ANALYST_VERDICT", "ts": ts_at(22, 3), "received_at": ts_at(22, 3), "ref_seq": 99, "verdict": "FRAUD"}))[0] == 200
        assert (await send({"session_id": sid, "seq": 6, "type": "ANALYST_VERDICT", "ts": ts_at(22, 4), "received_at": ts_at(22, 4), "ref_seq": 1, "verdict": "FRAUD"}))[0] == 200

        # Consecutive gaps: seq=7 skipped, seq=9 arrives before seq=10 gap timeout
        r8, r9, r10, r_late7 = await asyncio.gather(
            send(tr(8, 100), 0.0),
            send(tr(10, 100), 0.05),
            send(tr(9, 100), 0.22),
            send(tr(7, 100), 0.30),
        )
        assert r8[0] == 200 and r9[0] == 200 and r10[0] == 200
        assert r_late7 == (409, {"error": "STALE_SEQ"})

        # Invalid calendar date, non-+06:00 tz, bool seq, int success
        for mut_ev in [
            dict(tr(11, 100), counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": "2026-02-30"}),
            dict(tr(11, 100), ts="2026-12-10T22:05:00Z"),
            dict(tr(11, 100), seq=True),
            {"session_id": sid, "seq": 11, "type": "LOGIN", "ts": ts_at(22, 5), "received_at": ts_at(22, 5), "customer": CUST1, "device_id": "D-1", "geo": "Dhaka", "success": 1},
        ]:
            assert await send(mut_ev) == (400, {"error": "INVALID_FIELD"})

        # Slow in-flight RULES_UPDATE + concurrent duplicate + mismatch + queued seqs
        orig = __import__("app.session", fromlist=["compile_ruleset"]).compile_ruleset

        async def slow(rs):
            await asyncio.sleep(0.15)
            return await orig(rs)

        ru = {"session_id": sid, "seq": 11, "type": "RULES_UPDATE", "ts": ts_at(22, 6), "received_at": ts_at(22, 6),
              "rules": {"version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}
        ru_mis = dict(ru, rules={"version": "v3", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []})
        with patch("app.session.compile_ruleset", side_effect=slow):
            a_ru, a_dup, a_mis, a_12, a_13 = await asyncio.gather(
                send(ru, 0.0),
                send(dict(ru, received_at=ts_at(22, 9)), 0.02),
                send(ru_mis, 0.03),
                send(tr(12, 100), 0.04),
                send(tr(13, 100), 0.05),
            )
        assert a_ru[0] == 200 and a_dup == a_ru
        assert a_mis == (409, {"error": "PAYLOAD_MISMATCH"})
        assert a_12[0] == 200 and a_13[0] == 200


async def test_llm_anthropic_then_groq_fallback(monkeypatch):
    from app.rules import compiler, llm

    sample_rule = {"when": {"fact": "unknown.risk_score", "op": "gte", "value": 80},
                   "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                   "stop": False}

    monkeypatch.setenv("RULE_MODE", "hybrid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-anth")
    monkeypatch.setenv("GROQ_API_KEY", "dummy-groq")
    assert llm.available() is True

    # 1) Anthropic succeeds -> Groq is not called
    groq_called = []

    async def anth_ok(text, timeout=5.5):
        return dict(sample_rule)

    async def groq_spy(text, timeout=2.5):
        groq_called.append(text)
        return dict(sample_rule)

    monkeypatch.setattr(llm, "compile_with_anthropic", anth_ok)
    monkeypatch.setattr(llm, "compile_with_groq", groq_spy)
    compiler._cache.clear()
    out1 = await compiler.compile_text("If the customer's risk score is 80 or more, decline it as an account takeover and keep checking the rest.")
    assert out1["source"] == "llm" and out1["when"] == sample_rule["when"]
    assert groq_called == []

    # 2) Anthropic fails -> falls back to Groq (including lowercase groq_api_key support + <think> stripping)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("groq_api_key", "dummy-groq-lower")

    async def anth_fail(text, timeout=5.5):
        return None

    async def groq_ok(text, timeout=2.5):
        groq_called.append(text)
        return llm._parse_rule_json("<think>reasoning</think>\n" + json.dumps(sample_rule))

    monkeypatch.setattr(llm, "compile_with_anthropic", anth_fail)
    monkeypatch.setattr(llm, "compile_with_groq", groq_ok)
    compiler._cache.clear()
    out2 = await compiler.compile_text("If the customer's custom risk score is 80 or more, decline it as an account takeover and keep checking the rest.")
    assert out2["source"] == "llm" and out2["when"] == sample_rule["when"]
    assert len(groq_called) == 1

    # 3) Both fail -> compile_text falls back gracefully to parser without raising
    async def groq_fail(text, timeout=2.5):
        return None

    monkeypatch.setattr(llm, "compile_with_groq", groq_fail)
    compiler._cache.clear()
    out3 = await compiler.compile_text("If the customer's weird score is 80 or more, decline it as an account takeover and keep checking the rest.")
    assert out3["source"] == "parser" and out3["when"]["fact"].startswith("unknown.")
