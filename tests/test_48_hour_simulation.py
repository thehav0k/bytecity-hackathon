from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import httpx
import pytest

from app.main import app, SESSIONS

pytestmark = pytest.mark.asyncio


TZ = "+06:00"


def ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + TZ


async def test_48_hour_continuous_simulation():
    sid = "48H-" + uuid.uuid4().hex[:8]
    start = datetime(2026, 12, 10, 22, 0, 0)
    end = start + timedelta(hours=48)
    seq = 1
    holds = 0
    approved_transfers = 0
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

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://48h",
        timeout=10,
    ) as client:
        session_start = {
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
                "accounts": [
                    {"account_id": "A-SIM", "customer_id": "C-SIM", "balance": 500000},
                ],
                "rules": {
                    "version": "48h-v1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {
                            "id": "R-HOLD",
                            "priority": 10,
                            "enabled": True,
                            "text": "If the amount is at least 500 Taka, hold it for the analysts as social engineering scam and keep checking the rest.",
                        }
                    ],
                },
            },
        }
        response = await client.post("/decide", content=json.dumps(session_start))
        assert response.status_code == 200
        assert response.json()["decision"] == "ACK"

        for minute in range(1, 2881):
            now = start + timedelta(minutes=minute)
            seq += 1

            if minute % 60 == 0:
                event = {
                    "session_id": sid,
                    "seq": seq,
                    "type": "SALARY_CREDIT",
                    "ts": ts(now),
                    "received_at": ts(now),
                    "customer": customer,
                    "account_id": "A-SIM",
                    "amount": 1000,
                    "source": "48H-SIM",
                }
                salaries += 1
            elif minute % 15 == 0:
                amount = 500 if minute % 60 == 0 else (500 if minute % 60 == 15 or minute % 60 == 45 else 500)
                if minute % 60 == 15:
                    amount = 500
                elif minute % 60 == 45:
                    amount = 500
                elif minute % 60 == 30:
                    amount = 100
                event = {
                    "session_id": sid,
                    "seq": seq,
                    "type": "TRANSFER",
                    "ts": ts(now),
                    "received_at": ts(now),
                    "customer": customer,
                    "account_id": "A-SIM",
                    "amount": amount,
                    "rail": "NPSB",
                    "device_id": "D-SIM",
                    "geo": "Dhaka",
                    "counterparty": {
                        "account_id": "P-SIM",
                        "bank": "B-SIM",
                        "name": "SIM Payee",
                        "first_seen": "2026-12-01",
                    },
                }
            else:
                event = {
                    "session_id": sid,
                    "seq": seq,
                    "type": "LOGIN",
                    "ts": ts(now),
                    "received_at": ts(now),
                    "customer": customer,
                    "device_id": "D-SIM",
                    "geo": "Dhaka",
                    "success": True,
                }
                logins += 1

            response = await client.post("/decide", content=json.dumps(event))
            assert response.status_code == 200

            if event["type"] == "SALARY_CREDIT":
                assert response.json()["decision"] == "APPROVE"
                assert response.json()["balance_after"] == 500000 + salaries * 1000 - (
                    holds * 500 + approved_transfers * 100
                )
            elif event["type"] == "TRANSFER":
                body = response.json()
                if event["amount"] >= 500:
                    assert body["decision"] == "HOLD"
                    holds += 1
                    hold_seq = seq
                    verdict = {
                        "session_id": sid,
                        "seq": seq + 1,
                        "type": "ANALYST_VERDICT",
                        "ts": ts(now),
                        "received_at": ts(now),
                        "ref_seq": hold_seq,
                        "verdict": "LEGIT",
                    }
                    verdict_response = await client.post("/decide", content=json.dumps(verdict))
                    assert verdict_response.status_code == 200
                    seq += 1
                else:
                    assert body["decision"] == "APPROVE"
                    approved_transfers += 1

            if event["type"] == "LOGIN":
                assert response.json()["decision"] == "ACK"

        seq += 1
        session_end = {
            "session_id": sid,
            "seq": seq,
            "type": "SESSION_END",
            "ts": ts(end),
            "received_at": ts(end),
        }
        response = await client.post("/decide", content=json.dumps(session_end))
        assert response.status_code == 200
        assert response.json()["decision"] == "ACK"

    expected_final_balance = 500000 + salaries * 1000 - (
        holds * 500 + approved_transfers * 100
    )
    assert holds == 96
    assert approved_transfers == 48
    assert salaries == 48
    assert logins == 2688
    assert expected_final_balance == 495200
    assert SESSIONS[sid].available["A-SIM"] == 495200

