import asyncio
import json
import os
import time
import uuid

import httpx
import pytest

os.environ["RULE_MODE"] = "parser"
from app.main import app  # noqa: E402

pytestmark = pytest.mark.asyncio

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1000,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi"}
CUST2 = dict(CUST, id="C-2")


def ts(minute, hour=23):
    h, m = hour + minute // 60, minute % 60
    return f"2026-12-10T{h:02d}:{m:02d}:00+06:00"


class Night:
    def __init__(self, rules, balances=None, cap=5, gap=300):
        self.sid = "T-" + uuid.uuid4().hex[:8]
        self.seq = 0
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        self.rules = rules
        self.balances = balances or {"A-1": 100000, "A-2": 5000}
        self.cap, self.gap = cap, gap

    def ev(self, type_, minute, seq=None, **kw):
        if seq is None:
            self.seq += 1
            seq = self.seq
        e = {"session_id": self.sid, "seq": seq, "type": type_, "ts": ts(minute), "received_at": ts(minute)}
        e.update(kw)
        return e

    async def post(self, e):
        r = await self.client.post("/decide", content=json.dumps(e))
        return r.status_code, r.json()

    async def start(self):
        accts = [{"account_id": a, "customer_id": "C-" + a[2:], "balance": b} for a, b in self.balances.items()]
        e = self.ev("SESSION_START", 0, config={
            "night_start": ts(0), "night_end": ts(0, 4 % 24), "hold_capacity_per_hour": self.cap,
            "gap_timeout_ms": self.gap, "accounts": accts,
            "rules": {"version": "t", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": self.rules}})
        return await self.post(e)

    def transfer(self, minute, amount, payee="X-9", first_seen=None, rail="NPSB", cust=CUST, acct="A-1", **kw):
        return self.ev("TRANSFER", minute, customer=cust, account_id=acct, amount=amount, rail=rail,
                       device_id="D-1", geo="Dhaka",
                       counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


def rule(id_, text, prio=10, enabled=True):
    return {"id": id_, "priority": prio, "enabled": enabled, "text": text}


BIG = rule("R-BIG", "If the amount is 50000 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules.")
HOLD20 = rule("R-H", "If the amount is at least 20000 Taka, hold it for the analysts as a social engineering scam, and keep checking the rest.", 20)


async def test_health():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/health")
        assert r.json() == {"status": "ok"}


async def test_freeze_and_frozen_decline():
    n = Night([BIG])
    assert (await n.start())[0] == 200
    st, b = await n.post(n.transfer(1, 60000))
    assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b["balance_after"] == 100000 and b["facts"] == {}
    st, b = await n.post(n.transfer(2, 10))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
    # money in still credited
    st, b = await n.post(n.ev("SALARY_CREDIT", 3, customer=CUST, account_id="A-1", amount=500, source="ACME"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 100500


async def test_insufficient_and_hold_capacity():
    n = Night([HOLD20], cap=1)
    await n.start()
    st, b = await n.post(n.transfer(1, 200000))
    assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    st, b = await n.post(n.transfer(2, 30000))
    assert b["decision"] == "HOLD" and b["balance_after"] == 70000
    st, b = await n.post(n.transfer(3, 30000))
    assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b["matched_rules"] == ["R-H"] and b["balance_after"] == 40000
    # verdict FRAUD on seq 3 (the hold) releases
    st, b = await n.post(n.ev("ANALYST_VERDICT", 4, ref_seq=3, verdict="FRAUD"))
    assert b["decision"] == "ACK"
    st, b = await n.post(n.transfer(5, 1))
    assert b["balance_after"] == 70000 - 1 + 0  # 40000 + 30000 released - 1


async def test_internal_transfer_and_legit_capture():
    n = Night([HOLD20])
    await n.start()
    st, b = await n.post(n.transfer(1, 1000, payee="A-2", rail="INTERNAL"))
    assert b["decision"] == "APPROVE"
    st, b = await n.post(n.transfer(2, 25000, payee="A-2", rail="INTERNAL"))
    assert b["decision"] == "HOLD"
    st, b = await n.post(n.ev("ANALYST_VERDICT", 3, ref_seq=3, verdict="LEGIT"))
    st, b = await n.post(n.transfer(4, 100, cust=CUST2, acct="A-2", payee="X-1"))
    assert b["balance_after"] == 5000 + 1000 + 25000 - 100


async def test_confirmed_fraud_fact():
    r = rule("R-CF", "If the bank's analysts have confirmed the payee as a fraudster, decline it as mule activity, and keep checking the rest.")
    n = Night([r])
    await n.start()
    st, b = await n.post(n.transfer(1, 100, payee="X-7"))
    assert b["decision"] == "APPROVE" and b["facts"] == {"counterparty.confirmed_fraud": False}
    await n.post(n.ev("ANALYST_VERDICT", 2, ref_seq=2, verdict="FRAUD"))
    st, b = await n.post(n.transfer(3, 100, payee="X-7"))
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["MULE_ACTIVITY"] and b["actions"] == []


async def test_duplicates_mismatch_stale_and_gap():
    n = Night([HOLD20], gap=300)
    await n.start()
    e2 = n.transfer(1, 30000)
    st, b1 = await n.post(e2)
    st, b2 = await n.post(dict(e2, received_at=ts(9)))
    assert b1 == b2
    st, b = await n.post(dict(e2, amount=5))
    assert st == 409 and b == {"error": "PAYLOAD_MISMATCH"}
    # seq 3 lost; seq 4 must be answered after the gap timeout
    n.seq += 1
    e4 = n.transfer(5, 10)
    t0 = time.monotonic()
    st, b = await n.post(e4)
    assert st == 200 and 0.25 < time.monotonic() - t0 < 2
    late3 = n.transfer(3, 10, seq=3)
    st, b = await n.post(late3)
    assert st == 409 and b == {"error": "STALE_SEQ"}


async def test_out_of_order_wave():
    n = Night([rule("R-C", "If the account made 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, hold it for the analysts as mule activity, and keep checking the rest.")], gap=1500)
    await n.start()
    e2, e3 = n.transfer(1, 100), n.transfer(2, 100)
    r3, r2 = await asyncio.gather(n.post(e3), n.post(e2))
    assert r2[1]["decision"] == "APPROVE" and r2[1]["facts"]["f.out_count_10m"] == 0
    assert r3[1]["decision"] == "HOLD" and r3[1]["facts"]["f.out_count_10m"] == 1


async def test_rush_same_account():
    n = Night([], balances={"A-1": 1000, "A-2": 0}, gap=1500)
    await n.start()
    evs = [n.transfer(1 + i // 10, 100) for i in range(30)]
    res = await asyncio.gather(*(n.post(e) for e in reversed(evs)))
    decisions = [b["decision"] for _, b in res]
    assert decisions.count("APPROVE") == 10
    assert min(b["balance_after"] for _, b in res) == 0


async def test_validation():
    n = Night([])
    await n.start()
    r = await n.client.post("/decide", content=b"{not json")
    assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}
    r = await n.client.post("/decide", content=b"[1]")
    assert r.json() == {"error": "MALFORMED_JSON"}
    e = n.transfer(1, 100); n.seq -= 1
    for mut, code in [
        (lambda x: x.pop("amount"), "MISSING_FIELD"),
        (lambda x: x.__setitem__("amount", None), "MISSING_FIELD"),
        (lambda x: x.__setitem__("amount", -5), "INVALID_FIELD"),
        (lambda x: x.__setitem__("amount", 1.5), "INVALID_FIELD"),
        (lambda x: x.__setitem__("rail", "SWIFT"), "INVALID_FIELD"),
        (lambda x: x.__setitem__("ts", "2026-12-10 23:00:00"), "INVALID_FIELD"),
        (lambda x: x.__setitem__("type", "TELEPORT"), "UNKNOWN_TYPE"),
        (lambda x: x.__setitem__("account_id", "A-404"), "UNKNOWN_ACCOUNT"),
        (lambda x: x.__setitem__("session_id", "nope"), "UNKNOWN_SESSION"),
        (lambda x: x["counterparty"].pop("first_seen"), "MISSING_FIELD"),
    ]:
        x = json.loads(json.dumps(e))
        mut(x)
        st, b = await n.post(x)
        assert (st, b) == (400, {"error": code}), (code, st, b)
    # invalid events did not consume seq 2
    st, b = await n.post(e)
    assert st == 200 and b["decision"] == "APPROVE"


async def test_rules_update_and_history_features():
    n = Night([])
    await n.start()
    await n.post(n.ev("LOGIN", 1, customer=CUST, device_id="D-1", geo="Dhaka", success=False))
    await n.post(n.ev("LOGIN", 2, customer=CUST, device_id="D-2", geo="Dhaka", success=False))
    await n.post(n.ev("RULES_UPDATE", 3, rules={"version": "2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        rule("R-F", "If the customer has failed to log in 2 or more times in the 45 minutes before this event, hold it for the analysts as an account takeover, and keep checking the rest."),
        rule("R-D", "Decline it as card testing when the number of different devices among the customer's logins in the 60 minutes before this one is at least 2, and keep checking the rest.", 20),
        rule("R-X", "If the customer's risk score is 5 or more, decline it as mule activity and keep checking the rest.", 5, enabled=True),
    ]}))
    st, b = await n.post(n.transfer(4, 100))
    assert b["matched_rules"] == ["R-F", "R-D"]
    assert b["decision"] == "DECLINE"
    assert b["facts"]["f.failed_logins_45m"] == 2 and b["facts"]["f.devices_60m"] == 2
    assert all(not k.startswith("unknown") for k in b["facts"])
