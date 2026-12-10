"""Run a 48-hour in-process simulation against the Night Watch HTTP app."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + "+06:00"


async def run(url: str | None = None) -> bool:
    from app.main import app, SESSIONS

    sid = "48H-" + uuid.uuid4().hex[:8]
    start = datetime(2026, 12, 10, 22, 0, 0)
    end = start + timedelta(hours=48)
    seq = 1
    holds = 0
    approved = 0
    logins = 0
    salaries = 0
    customer = {
        "id": "C-SIM",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 1000,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }

    if url:
        client = httpx.AsyncClient(base_url=url, timeout=10)
    else:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://48h",
            timeout=10,
        )

    async with client:
        start_event = {
            "session_id": sid,
            "seq": seq,
            "type": "SESSION_START",
            "ts": ts(start),
            "received_at": ts(start),
            "config": {
                "night_start": ts(start),
                "night_end": ts(end),
                "hold_capacity_per_hour": 10,
                "gap_timeout_ms": 100,
                "accounts": [{"account_id": "A-SIM", "customer_id": "C-SIM", "balance": 500000}],
                "rules": {
                    "version": "48h",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{
                        "id": "R-HOLD",
                        "priority": 10,
                        "enabled": True,
                        "text": "If the amount is at least 500 Taka, hold it for the analysts as social engineering scam and keep checking the rest.",
                    }],
                },
            },
        }
        r = await client.post("/decide", content=json.dumps(start_event))
        if r.status_code != 200:
            print(f"FAIL session start: {r.status_code} {r.text}")
            return False

        for minute in range(1, 2881):
            now = start + timedelta(minutes=minute)
            seq += 1
            if minute % 60 == 0:
                event = {
                    "session_id": sid, "seq": seq, "type": "SALARY_CREDIT",
                    "ts": ts(now), "received_at": ts(now), "customer": customer,
                    "account_id": "A-SIM", "amount": 1000, "source": "48H-SIM",
                }
                salaries += 1
            elif minute % 15 == 0:
                amount = 100 if minute % 60 == 30 else 500
                event = {
                    "session_id": sid, "seq": seq, "type": "TRANSFER",
                    "ts": ts(now), "received_at": ts(now), "customer": customer,
                    "account_id": "A-SIM", "amount": amount, "rail": "NPSB",
                    "device_id": "D-SIM", "geo": "Dhaka",
                    "counterparty": {"account_id": "P-SIM", "bank": "B-SIM",
                                     "name": "SIM Payee", "first_seen": "2026-12-01"},
                }
            else:
                event = {
                    "session_id": sid, "seq": seq, "type": "LOGIN",
                    "ts": ts(now), "received_at": ts(now), "customer": customer,
                    "device_id": "D-SIM", "geo": "Dhaka", "success": True,
                }
                logins += 1

            r = await client.post("/decide", content=json.dumps(event))
            if r.status_code != 200:
                print(f"FAIL seq={seq}: {r.status_code} {r.text}")
                return False

            body = r.json()
            if event["type"] == "TRANSFER":
                if body["decision"] == "HOLD":
                    holds += 1
                    seq += 1
                    verdict = {
                        "session_id": sid, "seq": seq, "type": "ANALYST_VERDICT",
                        "ts": ts(now), "received_at": ts(now),
                        "ref_seq": event["seq"], "verdict": "LEGIT",
                    }
                    r = await client.post("/decide", content=json.dumps(verdict))
                    if r.status_code != 200:
                        print(f"FAIL verdict seq={seq}: {r.status_code} {r.text}")
                        return False
                elif body["decision"] == "APPROVE":
                    approved += 1

        seq += 1
        end_event = {
            "session_id": sid, "seq": seq, "type": "SESSION_END",
            "ts": ts(end), "received_at": ts(end),
        }
        r = await client.post("/decide", content=json.dumps(end_event))
        if r.status_code != 200:
            print(f"FAIL session end: {r.status_code} {r.text}")
            return False

    expected = 500000 + salaries * 1000 - holds * 500 - approved * 100
    if (holds, approved, salaries, logins) != (96, 48, 48, 2688):
        print(f"FAIL counts: holds={holds} approved={approved} salaries={salaries} logins={logins}")
        return False
    if not url:
        actual = SESSIONS[sid].available["A-SIM"]
        if actual != expected:
            print(f"FAIL ledger balance: got={actual} expected={expected}")
            return False
    print(
        f"PASS 48h: 2881+ deliveries, holds={holds}, approved={approved}, "
        f"salaries={salaries}, logins={logins}, expected_balance={expected}"
    )
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", help="Optional deployed base URL")
    args = parser.parse_args()
    sys.exit(0 if asyncio.run(run(args.url)) else 1)
