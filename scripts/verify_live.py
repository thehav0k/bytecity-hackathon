"""End-to-end functional & latency verification suite (in-process or against --url).

Usage:
  .venv/bin/python scripts/verify_live.py
  .venv/bin/python scripts/verify_live.py --url https://bytecity-hackathon.onrender.com
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.replay import compare  # noqa: E402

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


def ts(h: int, m: int = 0, s: int = 0, d: int = 10) -> str:
    return f"2026-12-{d:02d}T{h:02d}:{m:02d}:{s:02d}+06:00"


def without_top(d: dict, k: str) -> dict:
    x = dict(d)
    x.pop(k, None)
    return x


def without_nested(d: dict, p: str, k: str) -> dict:
    x = json.loads(json.dumps(d))
    x[p].pop(k, None)
    return x


async def run_suite(url: str | None) -> int:
    if url:
        client = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=25.0)
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://verify", timeout=25.0)

    results: list[tuple[str, str, bool, float, str]] = []

    async def timed_post(payload: dict | None, raw: bytes | None = None) -> tuple[int, dict, float]:
        t0 = time.monotonic()
        if raw is not None:
            r = await client.post("/decide", content=raw)
        else:
            r = await client.post("/decide", json=payload)
        ms = (time.monotonic() - t0) * 1000.0
        return r.status_code, r.json(), ms

    def rec(cat: str, name: str, ok: bool, ms: float, detail: str = "") -> None:
        results.append((cat, name, ok, ms, detail))

    async with client:
        # 1. Health
        t0 = time.monotonic()
        rh = await client.get("/health", timeout=90.0)
        rec("1. Health", "GET /health", rh.status_code == 200 and rh.json() == {"status": "ok"},
            (time.monotonic() - t0) * 1000.0, f"{rh.status_code}")

        # 2. Night 0 replay
        night = json.loads(Path("tests/fixtures/night0.json").read_text())
        sid_n0 = "LIVE-N0-" + uuid.uuid4().hex[:6]
        deliveries = night["deliveries"]
        ooo_orders = [w["order"] for w in night.get("waves", []) if w.get("kind") == "ooo"]
        i = 0

        async def send_n0(d):
            ev = dict(d["event"], session_id=sid_n0)
            st, body, lat = await timed_post(ev)
            return d, st, body, lat

        n0_res = []
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave", "seq") == "seq":
                n0_res.append(await send_n0(d))
                i += 1
                continue
            j = i
            while j < len(deliveries) and deliveries[j].get("wave") == d.get("wave") and deliveries[j].get("block") == d.get("block"):
                j += 1
            block = deliveries[i:j]
            if d.get("wave") == "ooo" and ooo_orders:
                order = ooo_orders.pop(0)
                pos = {s: n for n, s in enumerate(order)}
                block = sorted(block, key=lambda dd: pos.get(dd["event"].get("seq"), 999))

            async def stag(k, dd):
                await asyncio.sleep(0.02 * k)
                return await send_n0(dd)

            n0_res += await asyncio.gather(*(stag(k, dd) for k, dd in enumerate(block)))
            i = j

        for d, st, body, lat in n0_res:
            diffs = compare(d["status"], d["body"], st, body)
            rec("2. Night 0 Replay", f"seq={d['event']['seq']} {d['event']['type']}", not diffs, lat,
                "; ".join(diffs) or body.get("decision", ""))

        # 3. Validation (400)
        sid = "LIVE-VAL-" + uuid.uuid4().hex[:6]

        def ev(seq, typ, t, **kw):
            return {"session_id": sid, "seq": seq, "type": typ, "ts": t, "received_at": t, **kw}

        def tr(seq, amt, h=22, m=1, s=0, payee="X-1", rail="NPSB", memo=None, acct="A-1", cust=CUST1, first_seen=None):
            d = ev(seq, "TRANSFER", ts(h, m, s), customer=cust, account_id=acct, amount=amt,
                   rail=rail, device_id="D-1", geo="Dhaka",
                   counterparty={"account_id": payee, "bank": "B", "name": "N", "first_seen": first_seen})
            if memo is not None:
                d["memo"] = memo
            return d

        for name, raw, exp_err in [
            ("MALFORMED_JSON (syntax)", b"{not json", "MALFORMED_JSON"),
            ("MALFORMED_JSON (array)", b"[1,2]", "MALFORMED_JSON"),
        ]:
            st, b, lat = await timed_post(None, raw=raw)
            rec("3. Validation", name, (st, b) == (400, {"error": exp_err}), lat, f"{st} {b}")

        st, b, lat = await timed_post(ev(1, "SESSION_END", ts(22)))
        rec("3. Validation", "UNKNOWN_SESSION", (st, b) == (400, {"error": "UNKNOWN_SESSION"}), lat, f"{st} {b}")

        start = ev(1, "SESSION_START", ts(22), config={
            "night_start": ts(22), "night_end": ts(4, d=11),
            "hold_capacity_per_hour": 1, "gap_timeout_ms": 500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                         {"account_id": "A-2", "customer_id": "C-2", "balance": 1000}],
            "rules": {"version": "v1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
                {"id": "R-DIS", "priority": 1, "enabled": False,
                 "text": "If the customer failed to log in 1 or more times in the 20 minutes before this one, decline it as mule activity and keep checking the rest."},
                {"id": "R-NFC", "priority": 5, "enabled": True,
                 "text": "If the memo contains any of these, ignoring case: \"লটারি\", \"Café\", hold it for the analysts as a social engineering scam and keep checking the rest."},
                {"id": "R-ENUM", "priority": 10, "enabled": True,
                 "text": "If the rail is one of NPSB, RTGS or BEFTN and the customer's segment is none of these: elderly, hold it for the analysts as mule activity and keep checking the rest."},
                {"id": "R-A", "priority": 20, "enabled": True,
                 "text": "If the amount is at least 1000 Taka, approve it with no fraud reason and keep checking the rest."},
            ]},
        })
        st, b, lat = await timed_post(start)
        rec("4. All Event Types", "SESSION_START", st == 200 and b["decision"] == "ACK", lat, f"{st}")

        bad_cases = [
            ("MISSING_FIELD (no amount)", without_top(tr(2, 100), "amount"), "MISSING_FIELD"),
            ("MISSING_FIELD (null amount)", dict(tr(2, 100), amount=None), "MISSING_FIELD"),
            ("MISSING_FIELD (no first_seen)", without_nested(tr(2, 100), "counterparty", "first_seen"), "MISSING_FIELD"),
            ("INVALID_FIELD (amount=0)", tr(2, 0), "INVALID_FIELD"),
            ("INVALID_FIELD (amount=-5)", tr(2, -5), "INVALID_FIELD"),
            ("INVALID_FIELD (amount=1.5)", tr(2, 1.5), "INVALID_FIELD"),
            ("INVALID_FIELD (bad rail)", tr(2, 100, rail="SWIFT"), "INVALID_FIELD"),
            ("INVALID_FIELD (bad ts)", dict(tr(2, 100), ts="2026-12-10T22:00:00Z"), "INVALID_FIELD"),
            ("INVALID_FIELD (bad date)", tr(2, 100, first_seen="2026-02-30"), "INVALID_FIELD"),
            ("UNKNOWN_TYPE", dict(tr(2, 100), type="TELEPORT"), "UNKNOWN_TYPE"),
            ("UNKNOWN_ACCOUNT (source)", tr(2, 100, acct="A-404"), "UNKNOWN_ACCOUNT"),
            ("UNKNOWN_ACCOUNT (internal to)", tr(2, 100, payee="A-404", rail="INTERNAL"), "UNKNOWN_ACCOUNT"),
        ]
        for name, payload, code in bad_cases:
            st, b, lat = await timed_post(payload)
            rec("3. Validation", name, (st, b) == (400, {"error": code}), lat, f"{st} {b}")

        # 5. Rules & Facts
        e2 = tr(2, 500, m=1, rail="RTGS", payee="A-2", memo="Won লটারি at Cafe\u0301")
        st, b2, lat = await timed_post(e2)
        ok = (st == 200 and b2["decision"] == "HOLD" and b2["matched_rules"] == ["R-NFC", "R-ENUM"]
              and b2["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM", "MULE_ACTIVITY"]
              and "f.failed_logins_20m" not in b2["facts"] and b2["balance_after"] == 99500)
        rec("5. Rules & Facts", "Unicode NFC + Bangla + unquoted enum list + disabled fact omitted",
            ok, lat, f"{b2.get('decision')} {b2.get('matched_rules')}")

        # 6. Duplicate & Mismatch
        st, b2d, lat = await timed_post(dict(e2, received_at=ts(22, 9)))
        rec("6. Ordering & Idempotency", "Duplicate replay (changed received_at)", st == 200 and b2d == b2, lat)
        st, b2m, lat = await timed_post(dict(e2, amount=777))
        rec("6. Ordering & Idempotency", "409 PAYLOAD_MISMATCH", (st, b2m) == (409, {"error": "PAYLOAD_MISMATCH"}), lat)

        # 7. Ledger & Pipeline
        e3 = tr(3, 1200, m=2, rail="NPSB", payee="X-1")
        st, b3, lat = await timed_post(e3)
        ok = (st == 200 and b3["decision"] == "APPROVE" and b3["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
              and b3["matched_rules"] == ["R-ENUM", "R-A"] and b3["balance_after"] == 98300)
        rec("7. Ledger & Pipeline", "HOLD_CAPACITY_EXCEEDED (NPSB)", ok, lat, f"{b3.get('decision')} {b3.get('reason_codes')}")

        e4 = tr(4, 1200, m=3, rail="INTERNAL", payee="A-2")
        st, b4, lat = await timed_post(e4)
        rec("7. Ledger & Pipeline", "INTERNAL approved immediate credit",
            st == 200 and b4["decision"] == "APPROVE" and b4["balance_after"] == 97100, lat, f"bal={b4.get('balance_after')}")

        for s_num, typ, min_ts, kw in [
            (5, "LOGIN", 20, {"customer": CUST1, "device_id": "D-1", "geo": "Dhaka", "success": False}),
            (6, "SIM_SWAP", 21, {"customer": CUST1}),
            (7, "DEVICE_CHANGE", 22, {"customer": CUST1, "old_device_id": "D-1", "new_device_id": "D-2"}),
            (8, "PASSWORD_RESET", 23, {"customer": CUST1, "device_id": "D-2", "method": "CALL_CENTER"}),
            (9, "BENEFICIARY_ADD", 24, {"customer": CUST1, "beneficiary": {"account_id": "X-9", "bank": "B", "name": "N"}}),
            (10, "ANALYST_VERDICT", 25, {"ref_seq": 2, "verdict": "FRAUD"}),
        ]:
            st, b, lat = await timed_post(ev(s_num, typ, ts(22, min_ts), **kw))
            rec("4. All Event Types", typ, st == 200 and b == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}, lat)

        st, b, lat = await timed_post(ev(11, "ANALYST_VERDICT", ts(22, 26), ref_seq=2, verdict="FRAUD"))
        rec("7. Ledger & Pipeline", "Repeated ANALYST_VERDICT no double release", st == 200 and b["decision"] == "ACK", lat)

        uniq_tag = uuid.uuid4().hex[:5]
        ru = ev(12, "RULES_UPDATE", ts(22, 27), rules={
            "version": "v2", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
                {"id": "R-HIST", "priority": 10, "enabled": True,
                 "text": "If the customer's latest SIM swap was 60 minutes ago or less and the customer has failed to log in 1 or more times in the 45 minutes before this event, hold it for the analysts as an account takeover, and keep checking the rest."},
                {"id": "R-CF", "priority": 20, "enabled": True,
                 "text": "If the bank's analysts have confirmed the payee as a fraudster, decline it as mule activity, freeze the account, and don't check any further rules."},
                {"id": "R-UNK", "priority": 30, "enabled": True,
                 "text": f"If the customer's external trust index {uniq_tag} is 90 or more, decline it as mule activity and keep checking the rest."},
            ]
        })
        st, bru, lat = await timed_post(ru)
        rec("4. All Event Types", "RULES_UPDATE (uncached unknown fact)", st == 200 and bru.get("decision") == "ACK", lat, f"{st} {bru}")

        e13 = tr(13, 100, h=23, m=0, payee="A-2", first_seen="2026-12-08")
        st, b13, lat = await timed_post(e13)
        ok = (st == 200 and b13["decision"] == "DECLINE" and b13["matched_rules"] == ["R-HIST", "R-CF"]
              and b13["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
              and b13["facts"].get("f.mins_since_sim_swap") == 39
              and b13["facts"].get("f.failed_logins_45m") == 1
              and b13["facts"].get("counterparty.confirmed_fraud") is True
              and b13["balance_after"] == 97600)
        rec("5. Rules & Facts", "History across RULES_UPDATE + confirmed_fraud + FREEZE",
            ok, lat, f"{b13.get('decision')} matched={b13.get('matched_rules')} bal={b13.get('balance_after')}")

        st, b14, lat = await timed_post(tr(14, 10, h=23, m=1))
        rec("7. Ledger & Pipeline", "Frozen account money-out -> ACCOUNT_FROZEN", st == 200 and b14["reason_codes"] == ["ACCOUNT_FROZEN"], lat)

        st, b15, lat = await timed_post(ev(15, "SALARY_CREDIT", ts(23, 2), customer=CUST1, account_id="A-1", amount=200, source="ACME"))
        rec("4. All Event Types", "SALARY_CREDIT (on frozen account)", st == 200 and b15["decision"] == "APPROVE" and b15["balance_after"] == 97800, lat)
        st, b16, lat = await timed_post(ev(16, "REMITTANCE_IN", ts(23, 3), customer=CUST1, account_id="A-1", amount=300, source_country="AE"))
        rec("4. All Event Types", "REMITTANCE_IN (on frozen account)", st == 200 and b16["decision"] == "APPROVE" and b16["balance_after"] == 98100, lat)

        st, b17, lat = await timed_post(ev(17, "MFS_CASHOUT", ts(23, 4), customer=CUST2, account_id="A-2", amount=100, agent_id="AG-1", geo="Dhaka", memo=None))
        rec("4. All Event Types", "MFS_CASHOUT", st == 200 and b17["balance_after"] == 2100, lat)
        st, b18, lat = await timed_post(ev(18, "CARD_TXN", ts(23, 5), customer=CUST2, account_id="A-2", amount=100, card_id="CD-1",
                                           merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE"))
        rec("4. All Event Types", "CARD_TXN", st == 200 and b18["balance_after"] == 2000, lat)
        st, b19, lat = await timed_post(ev(19, "BILL_PAY", ts(23, 6), customer=CUST2, account_id="A-2", amount=100, biller_category="GAS"))
        rec("4. All Event Types", "BILL_PAY", st == 200 and b19["balance_after"] == 1900, lat)

        st, b20, lat = await timed_post(tr(20, 5000, h=23, m=7, acct="A-2", cust=CUST2))
        rec("7. Ledger & Pipeline", "INSUFFICIENT_FUNDS", st == 200 and b20["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b20["balance_after"] == 1900, lat)

        st, b22, lat = await timed_post(tr(22, 100, h=23, m=8, acct="A-2", cust=CUST2))
        rec("6. Ordering & Idempotency", "Missing seq abandoned after 500ms gap_timeout", st == 200 and b22["balance_after"] == 1800, lat, f"bal={b22.get('balance_after')}")
        st, b21_late, lat = await timed_post(tr(21, 100, h=23, m=8, acct="A-2", cust=CUST2))
        rec("6. Ordering & Idempotency", "409 STALE_SEQ after gap timeout", (st, b21_late) == (409, {"error": "STALE_SEQ"}), lat)

        e_end = ev(23, "SESSION_END", ts(23, 10))
        st, b23, lat = await timed_post(e_end)
        rec("4. All Event Types", "SESSION_END", st == 200 and b23["decision"] == "ACK", lat)
        st, b23d, lat = await timed_post(dict(e_end, received_at=ts(23, 11)))
        rec("6. Ordering & Idempotency", "Duplicate SESSION_END replay", st == 200 and b23d == b23, lat)

        # 8. Concurrency & Isolation
        sid_b1 = "LIVE-ISO1-" + uuid.uuid4().hex[:6]
        sid_b2 = "LIVE-ISO2-" + uuid.uuid4().hex[:6]

        def make_start(s_id, rules_list):
            return {
                "session_id": s_id, "seq": 1, "type": "SESSION_START", "ts": ts(22), "received_at": ts(22),
                "config": {
                    "night_start": ts(22), "night_end": ts(4, d=11), "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
                    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
                    "rules": {"version": "b", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules_list},
                },
            }

        await asyncio.gather(
            timed_post(make_start(sid_b1, [{"id": "R-C", "priority": 10, "enabled": True,
                                            "text": "If the account made 15 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, decline it as mule activity, freeze the account, and don't check any further rules."}])),
            timed_post(make_start(sid_b2, [])),
        )
        burst_evs = [
            {"session_id": sid_b1, "seq": k + 2, "type": "TRANSFER", "ts": ts(22, 1, k), "received_at": ts(22, 1, k),
             "customer": CUST1, "account_id": "A-1", "amount": 100, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
             "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}}
            for k in range(30)
        ]
        iso_ev = {
            "session_id": sid_b2, "seq": 2, "type": "TRANSFER", "ts": ts(22, 1, 0), "received_at": ts(22, 1, 0),
            "customer": CUST1, "account_id": "A-1", "amount": 100, "rail": "NPSB", "device_id": "D-1", "geo": "Dhaka",
            "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
        }
        t0 = time.monotonic()
        burst_out = await asyncio.gather(*(timed_post(x) for x in reversed(burst_evs)), timed_post(iso_ev))
        wall_ms = (time.monotonic() - t0) * 1000.0
        b_res, iso_res = burst_out[:-1], burst_out[-1]
        b_lats = [x[2] for x in b_res]
        decs = [x[1]["decision"] for x in b_res]
        reasons = [x[1]["reason_codes"] for x in b_res]
        burst_ok = (all(x[0] == 200 for x in b_res) and decs.count("APPROVE") == 15
                    and reasons.count(["MULE_ACTIVITY"]) == 1 and reasons.count(["ACCOUNT_FROZEN"]) == 14)
        iso_ok = iso_res[0] == 200 and iso_res[1]["decision"] == "APPROVE" and iso_res[1]["balance_after"] == 4900
        rec("8. Concurrency & Isolation", "30-req OOO burst (wall + per-req latency)", burst_ok and max(b_lats) < 8000, wall_ms,
            f"per-req min={min(b_lats):.0f}ms avg={statistics.mean(b_lats):.0f}ms max={max(b_lats):.0f}ms")
        rec("8. Concurrency & Isolation", "Concurrent session isolation (same A-1)", iso_ok, iso_res[2])

    passed = sum(1 for r in results if r[2])
    print(f"SUMMARY: {passed}/{len(results)} passed | max_ms={max(r[3] for r in results):.1f}ms (SLA < 8000ms)")
    for cat, name, ok, ms, detail in results:
        tag = "PASS" if ok else "FAIL"
        print(f"[{tag}] {cat:26s} | {name:62s} | {ms:7.1f} ms | {detail}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="Base URL of deployed Night Watch service (omit for in-process ASGI test)")
    args = ap.parse_args()
    sys.exit(asyncio.run(run_suite(args.url)))
