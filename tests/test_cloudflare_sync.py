"""Verify Cloudflare Worker app mirror stays in sync and Session snapshot/restore roundtrips cleanly."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from app.session import Session, fingerprint

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
CF_APP_DIR = ROOT / "cloudflare" / "src" / "app"

CUST = {
    "id": "C-1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 500,
    "last_active_days": 1,
    "avg_monthly_out": 20000,
    "home_geo": "Dhaka",
}


def test_cloudflare_src_app_in_sync():
    expected = {
        p.relative_to(APP_DIR)
        for p in APP_DIR.rglob("*.py")
        if p.relative_to(APP_DIR).parts != ("main.py",) and "__pycache__" not in p.parts
    }
    actual = {
        p.relative_to(CF_APP_DIR)
        for p in CF_APP_DIR.rglob("*.py")
        if "__pycache__" not in p.parts
    }
    assert actual == expected
    for rel in expected:
        assert (CF_APP_DIR / rel).read_bytes() == (APP_DIR / rel).read_bytes(), f"Run cloudflare/sync_app.py ({rel} differs)"


@pytest.mark.asyncio
async def test_session_snapshot_restore_roundtrip():
    commits = []

    def on_commit(sess, seq, ev, st, body, fp):
        commits.append((seq, json.loads(json.dumps(ev)), st, json.loads(json.dumps(body)), fp))

    start = {
        "session_id": "SNAP-1",
        "seq": 1,
        "type": "SESSION_START",
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 1,
            "gap_timeout_ms": 500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            "rules": {
                "version": "v1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{
                    "id": "R-SIM",
                    "priority": 10,
                    "enabled": True,
                    "text": "If the customer's latest SIM swap was 60 minutes ago or less, hold it for the analysts as an account takeover and keep checking the rest.",
                }],
            },
        },
    }
    sess = Session(start, on_commit=on_commit)
    st, _ = await sess.start(start)
    assert st == 200

    await sess.handle({"session_id": "SNAP-1", "seq": 2, "type": "SIM_SWAP",
                       "ts": "2026-12-10T22:10:00+06:00", "received_at": "2026-12-10T22:10:00+06:00", "customer": CUST})
    e3 = {"session_id": "SNAP-1", "seq": 3, "type": "TRANSFER",
          "ts": "2026-12-10T22:20:00+06:00", "received_at": "2026-12-10T22:20:00+06:00",
          "customer": CUST, "account_id": "A-1", "amount": 1000, "rail": "NPSB",
          "device_id": "D-1", "geo": "Dhaka",
          "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}}
    st, b3 = await sess.handle(e3)
    assert st == 200 and b3["decision"] == "HOLD" and b3["balance_after"] == 9000

    snap = json.loads(json.dumps(sess.snapshot()))
    restored = Session.restore(snap, commits)

    st_dup, b3_dup = await restored.handle(dict(e3, received_at="2026-12-10T22:25:00+06:00"))
    assert st_dup == 200 and b3_dup == b3
    assert fingerprint(e3) == commits[2][4]

    st4, b4 = await restored.handle({
        "session_id": "SNAP-1", "seq": 4, "type": "TRANSFER",
        "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
        "customer": CUST, "account_id": "A-1", "amount": 500, "rail": "NPSB",
        "device_id": "D-1", "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    })
    assert st4 == 200 and b4["decision"] == "APPROVE" and b4["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b4["facts"]["f.mins_since_sim_swap"] == 20
    assert b4["balance_after"] == 8500
