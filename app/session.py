"""One simulated night: sequencer + ledger + decision pipeline (Problem Statement §6, §10)."""
from __future__ import annotations

import asyncio
from datetime import date
import json
import logging
import os
import time

from app.features import (DHAKA, MONEY_IN, MONEY_OUT, FEATURES, BUILTINS, fact_value, parse_ts)
from app.rules.compiler import CompileError, compile_ruleset, default_only
from app.rules.evaluator import evaluate

log = logging.getLogger("nightwatch.session")

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
# How reason_codes are built when several rules match:
#   all   -> reasons of every matched rule, in evaluation order (deduped)
#   final -> only reasons of matched rules whose decision equals the final decision
REASON_MODE = os.getenv("REASON_MODE", "all")
# How the decision is chosen when several rules match:
#   severity -> most severe decision among matched rules (DECLINE > HOLD > APPROVE)
#   first    -> decision of the first matched rule
DECISION_MODE = os.getenv("DECISION_MODE", "severity")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def fingerprint(ev: dict) -> str:
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def err(status, code):
    return status, {"error": code}


class FactCtx:
    def __init__(self, sess, available_before):
        self.history = sess.history
        self.confirmed_fraud = sess.confirmed_fraud
        self.available_before = available_before


class Session:
    def __init__(self, ev: dict, on_commit=None, on_gap=None):
        cfg = ev["config"]
        self.id = ev["session_id"]
        self.capacity = cfg["hold_capacity_per_hour"]
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.accounts = {a["account_id"]: a for a in cfg["accounts"]}
        self.available = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen: set[str] = set()
        self.holds: dict[int, dict] = {}
        self.hold_counts: dict[tuple, int] = {}
        self.history: list[tuple[dict, object]] = []
        self.events: dict[int, dict] = {}
        self.confirmed_fraud: set[str] = set()
        self.ruleset = default_only(cfg.get("rules"))
        self.responses: dict[int, tuple] = {}
        self.pending: dict[int, list] = {}  # seq -> [fp, future, arrived_at, event]
        self.given_up: set[int] = set()
        self.next_seq = ev["seq"]
        self.lock = asyncio.Lock()
        self.timer: asyncio.Task | None = None
        self.last_activity = time.monotonic()
        self._on_commit = on_commit
        self._on_gap = on_gap

    def snapshot(self) -> dict:
        """Serialize mutable ledger and ruleset state for durable persistence."""
        return {
            "id": self.id,
            "capacity": self.capacity,
            "gap": self.gap,
            "accounts": self.accounts,
            "available": self.available,
            "frozen": sorted(self.frozen),
            "holds": {str(k): v for k, v in self.holds.items()},
            "hold_counts": [[d.isoformat(), h, c] for (d, h), c in self.hold_counts.items()],
            "confirmed_fraud": sorted(self.confirmed_fraud),
            "ruleset": self.ruleset,
            "given_up": sorted(self.given_up),
            "next_seq": self.next_seq,
        }

    @classmethod
    def restore(cls, meta: dict, log_rows: list[tuple[int, dict, int, dict, str]],
                on_commit=None, on_gap=None) -> "Session":
        """Reconstruct a Session from persisted meta and ordered log rows."""
        self = cls.__new__(cls)
        self.id = meta["id"]
        self.capacity = meta["capacity"]
        self.gap = meta["gap"]
        self.accounts = meta["accounts"]
        self.available = meta["available"]
        self.frozen = set(meta.get("frozen", []))
        self.holds = {int(k): v for k, v in meta.get("holds", {}).items()}
        self.hold_counts = {(date.fromisoformat(d), h): c for d, h, c in meta.get("hold_counts", [])}
        self.confirmed_fraud = set(meta.get("confirmed_fraud", []))
        self.ruleset = meta["ruleset"]
        self.given_up = set(meta.get("given_up", []))
        self.next_seq = meta["next_seq"]
        self.history = []
        self.events = {}
        self.responses = {}
        for seq, ev, st, body, fp in log_rows:
            self.history.append((ev, parse_ts(ev["ts"])))
            self.events[seq] = ev
            self.responses[seq] = (st, body, fp)
        self.pending = {}
        self.lock = asyncio.Lock()
        self.timer = None
        self.last_activity = time.monotonic()
        self._on_commit = on_commit
        self._on_gap = on_gap
        return self

    # ------------------------------------------------------------ sequencer
    async def handle(self, ev: dict):
        self.last_activity = time.monotonic()
        s = ev["seq"]
        fp = fingerprint(ev)
        if s in self.responses:
            st, body, fp0 = self.responses[s]
            return (st, body) if fp == fp0 else err(409, "PAYLOAD_MISMATCH")
        if s in self.pending:
            if self.pending[s][0] != fp:
                return err(409, "PAYLOAD_MISMATCH")
            return await self._wait(s, self.pending[s][1])
        if s < self.next_seq or s in self.given_up:
            return err(409, "STALE_SEQ")
        fut = asyncio.get_running_loop().create_future()
        self.pending[s] = [fp, fut, time.monotonic(), ev]
        await self.drain()
        self.arm_timer()
        return await self._wait(s, fut)

    async def _wait(self, s, fut):
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=7.0)
        except asyncio.TimeoutError:
            # safety net: never exceed the 8 s limit; give up everything before s
            async with self.lock:
                for x in range(self.next_seq, s):
                    if x not in self.pending:
                        self.given_up.add(x)
                while self.next_seq < s and self.next_seq not in self.pending:
                    self.next_seq += 1
                if self._on_gap:
                    self._on_gap(self)
            await self.drain()
            return await asyncio.shield(fut)

    async def drain(self):
        async with self.lock:
            while self.next_seq in self.pending:
                s = self.next_seq
                fp, fut, _, ev = self.pending[s]
                try:
                    st, body = await self.process(ev)
                except Exception:  # never take the night down
                    log.exception("process failed seq=%s", s)
                    st, body = 200, dict(ACK)
                self.responses[s] = (st, body, fp)
                del self.pending[s]
                self.next_seq += 1
                if self._on_commit:
                    self._on_commit(self, s, ev, st, body, fp)
                if not fut.done():
                    fut.set_result((st, body))

    def arm_timer(self):
        if self.timer is not None and not self.timer.done():
            return
        if not self.pending or self.next_seq in self.pending:
            return
        self.timer = asyncio.get_running_loop().create_task(self._gap_loop())

    def _deadline(self):
        later = [p[2] for q, p in self.pending.items() if q > self.next_seq]
        if not later or self.next_seq in self.pending:
            return None
        return min(later) + self.gap

    async def _gap_loop(self):
        while True:
            dl = self._deadline()
            if dl is None:
                return
            now = time.monotonic()
            if now < dl:
                await asyncio.sleep(dl - now)
                continue
            async with self.lock:
                if self.pending and self.next_seq not in self.pending:
                    lo = min(q for q in self.pending if q > self.next_seq)
                    for x in range(self.next_seq, lo):
                        self.given_up.add(x)
                    self.next_seq = lo
                    if self._on_gap:
                        self._on_gap(self)
            await self.drain()

    # ------------------------------------------------------------ processing
    async def start(self, ev: dict):
        s = ev["seq"]
        fp = fingerprint(ev)
        try:
            self.ruleset = await compile_ruleset(ev["config"]["rules"])
            st, body = 200, dict(ACK)
        except CompileError:
            st, body = err(422, "COMPILATION_FAILED")
        self._record(ev)
        self.responses[s] = (st, body, fp)
        self.next_seq = s + 1
        if self._on_commit:
            self._on_commit(self, s, ev, st, body, fp)
        return st, body

    def _record(self, ev):
        self.history.append((ev, parse_ts(ev["ts"])))
        self.events[ev["seq"]] = ev

    async def process(self, ev: dict):
        t = ev["type"]
        if t == "RULES_UPDATE":
            try:
                self.ruleset = await compile_ruleset(ev["rules"])
                res = (200, dict(ACK))
            except CompileError:
                res = err(422, "COMPILATION_FAILED")
            self._record(ev)
            return res
        if t in MONEY_IN:
            res = self._money_in(ev)
        elif t in MONEY_OUT:
            res = self._money_out(ev)
        elif t == "ANALYST_VERDICT":
            self._verdict(ev)
            res = (200, dict(ACK))
        else:
            res = (200, dict(ACK))
        self._record(ev)
        return res

    def _money_in(self, ev):
        acct, amt = ev["account_id"], ev["amount"]
        self.available[acct] += amt
        return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                     "actions": [], "balance_after": self.available[acct], "facts": {},
                     "explanation": f"Credit of {amt} Taka from {ev['type']}; money coming in is always approved."}

    def _money_out(self, ev):
        acct, amt, seq = ev["account_id"], ev["amount"], ev["seq"]
        avail = self.available[acct]
        if acct in self.frozen:
            return 200, {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                         "actions": [], "balance_after": avail, "facts": {},
                         "explanation": f"Account {acct} is frozen; every money-out event is declined."}
        if avail < amt:
            return 200, {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                         "actions": [], "balance_after": avail, "facts": {},
                         "explanation": f"Available balance {avail} is lower than the amount {amt}."}

        ts = parse_ts(ev["ts"])
        ctx = FactCtx(self, avail)
        cache: dict = {}

        def get(name):
            if name not in cache:
                cache[name] = fact_value(name, ev, ts, ctx)
            return cache[name]

        rs = self.ruleset
        matched = []
        for r in rs["rules"]:
            if evaluate(r["when"], get):
                matched.append(r)
                if r["stop"]:
                    break
        facts = {}
        for name in rs["facts"]:
            if name in FEATURES or name in BUILTINS:
                facts[name] = get(name)

        if matched:
            if DECISION_MODE == "first":
                decision = matched[0]["then"]["decision"]
            else:
                decision = max((m["then"]["decision"] for m in matched), key=SEVERITY.get)
            reasons = []
            for m in matched:
                if REASON_MODE == "final" and m["then"]["decision"] != decision:
                    continue
                rc = m["then"]["reason"]
                if rc not in reasons:
                    reasons.append(rc)
            if len(reasons) > 1 and "NONE" in reasons:
                reasons.remove("NONE")
            reasons = reasons or ["NONE"]
        else:
            decision = rs["default"].get("decision", "APPROVE")
            reasons = [rs["default"].get("reason", "NONE")]
        matched_ids = [m["id"] for m in matched]
        rule_decision = decision

        if decision == "HOLD":
            local = ts.astimezone(DHAKA)
            hk = (local.date(), local.hour)
            if self.hold_counts.get(hk, 0) >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hold_counts[hk] = self.hold_counts.get(hk, 0) + 1

        actions = []
        if decision == "DECLINE" and any(m["then"]["decision"] == "DECLINE" and m["then"]["freeze"] for m in matched):
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        internal_to = None
        if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
            internal_to = ev["counterparty"]["account_id"]
        if decision == "APPROVE":
            self.available[acct] -= amt
            if internal_to in self.available:
                self.available[internal_to] += amt
        elif decision == "HOLD":
            self.available[acct] -= amt
            self.holds[seq] = {"account": acct, "amount": amt, "to": internal_to, "status": "open"}

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        if matched:
            why = f"{rule_decision} by {', '.join(matched_ids)} ({', '.join(reasons if decision == rule_decision else [m['then']['reason'] for m in matched])})"
        else:
            why = f"no rule matched; default {rule_decision}"
        if decision != rule_decision:
            why += f"; analyst hold capacity for this hour is used up, so {decision}"
        if actions:
            why += f"; account {acct} frozen"
        explanation = f"{why}; facts: {fact_txt or 'none'}."
        return 200, {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids,
                     "actions": actions, "balance_after": self.available[acct], "facts": facts,
                     "explanation": explanation}

    def _verdict(self, ev):
        ref, verdict = ev["ref_seq"], ev["verdict"]
        h = self.holds.get(ref)
        if h and h["status"] == "open":
            if verdict == "FRAUD":
                self.available[h["account"]] += h["amount"]
                h["status"] = "released"
            else:
                h["status"] = "captured"
                if h["to"] in self.available:
                    self.available[h["to"]] += h["amount"]
        target = self.events.get(ref)
        if verdict == "FRAUD" and target and target.get("type") == "TRANSFER":
            self.confirmed_fraud.add(target["counterparty"]["account_id"])
