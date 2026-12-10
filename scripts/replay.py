"""Replay a night file (Night_Watch_Night_0.json format) against the service and diff answers.

  python scripts/replay.py tests/fixtures/night0.json                 # in-process
  python scripts/replay.py tests/fixtures/night0.json --url https://... # deployed
  --session S-xyz   override session_id (so the same file can be replayed many times)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

import httpx
import logging
logging.getLogger("httpx").setLevel(logging.WARNING)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def compare(exp_status, exp_body, st, body):
    diffs = []
    if st != exp_status:
        diffs.append(f"status {st} != {exp_status}")
    if "error" in exp_body or "error" in body:
        if exp_body.get("error") != body.get("error"):
            diffs.append(f"error {body.get('error')} != {exp_body.get('error')}")
        return diffs
    for k in GRADED:
        if exp_body.get(k) != body.get(k):
            diffs.append(f"{k}: got {body.get(k)!r} want {exp_body.get(k)!r}")
    ef, gf = exp_body.get("facts") or {}, body.get("facts") or {}
    for k, v in ef.items():
        if gf.get(k) != v:
            diffs.append(f"facts[{k}]: got {gf.get(k)!r} want {v!r}")
    return diffs


async def run(path, url=None, session=None, verbose=False):
    night = json.loads(Path(path).read_text())
    sid = session or f"T-{uuid.uuid4().hex[:8]}"
    if url:
        client = httpx.AsyncClient(base_url=url, timeout=10)
    else:
        from app.main import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=10)

    async def send(d):
        ev = dict(d["event"], session_id=sid)
        r = await client.post("/decide", content=json.dumps(ev))
        return d, r.status_code, r.json()

    results = []
    ooo_orders = [w["order"] for w in night.get("waves", []) if w.get("kind") == "ooo"]
    deliveries = night["deliveries"]
    i = 0
    async with client:
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave", "seq") == "seq":
                results.append(await send(d))
                i += 1
                continue
            # concurrent wave: all consecutive deliveries of the same wave/block, sent in file order, 20ms stagger
            j = i
            while j < len(deliveries) and deliveries[j].get("wave") == d.get("wave") and deliveries[j].get("block") == d.get("block"):
                j += 1
            async def staggered(k, dd):
                await asyncio.sleep(0.02 * k)
                return await send(dd)
            block = deliveries[i:j]
            if d.get("wave") == "ooo" and ooo_orders:
                order = ooo_orders.pop(0)
                pos = {s: n for n, s in enumerate(order)}
                block = sorted(block, key=lambda dd: pos.get(dd["event"].get("seq"), 999))
            results += await asyncio.gather(*(staggered(k, dd) for k, dd in enumerate(block)))
            i = j
    bad = 0
    for d, st, body in results:
        diffs = compare(d["status"], d["body"], st, body)
        seq = d["event"].get("seq")
        if diffs:
            bad += 1
            print(f"FAIL seq={seq} type={d['event'].get('type')}: " + "; ".join(diffs))
        elif verbose:
            print(f"ok   seq={seq} {d['event'].get('type')} -> {body.get('decision', body.get('error'))}")
    print(f"{night.get('night')}: {len(results) - bad}/{len(results)} deliveries match")
    return bad


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("night")
    ap.add_argument("--url")
    ap.add_argument("--session")
    ap.add_argument("-v", action="store_true")
    a = ap.parse_args()
    sys.exit(1 if asyncio.run(run(a.night, a.url, a.session, a.v)) else 0)
