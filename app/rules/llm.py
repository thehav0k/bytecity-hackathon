"""Optional LLM fallback for rule texts the deterministic parser is not sure about.

Only used when ANTHROPIC_API_KEY (or another Anthropic credential) is configured
and RULE_MODE allows it. Never on the hot path for confident parses.
"""
from __future__ import annotations

import json
import os
import re

from app.features import ALL_KEYWORDS

MODEL = os.getenv("RULE_MODEL", "claude-opus-5-5")
TIMEOUT = float(os.getenv("RULE_LLM_TIMEOUT", "5.5"))

_client = None


def available() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY")) and os.getenv("RULE_MODE", "hybrid") != "parser"


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(timeout=TIMEOUT, max_retries=0)
    return _client


SYSTEM = """You translate one spoken bank fraud rule into an exact JSON rule. Output ONLY JSON:
{"when": condition, "then": {"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": "ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE", "freeze": bool}, "stop": bool}
condition = {"fact": keyword, "op": op, "value": v} | {"all": [..]} | {"any": [..]} | {"not": condition}
ops: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.
Conventions: "X or more"/"at least X" = gte; "X or less"/"no more than X" = lte; "more than X" = gt; "less than X" = lt;
"is not equal to"/"something other than" = neq; "it is not the case that ..." = not; "is missing or null" = is_missing;
"is one of"/"is none of" = in/not_in; "contains any of these, ignoring case" = contains_any.
Quoted text values are exact strings (keep case). Numbers are integers. "the number 1" is the integer 1, "the string \\"7000\\"" is a string.
Plain enum words map to exact values: segments STUDENT SALARIED BUSINESS ELDERLY EXPAT_FAMILY GENERAL; age bands 18-25 26-35 36-45 46-59 60+;
rails NPSB BEFTN RTGS INTERNAL; entry modes ONLINE POS; event types TRANSFER MFS_CASHOUT CARD_TXN BILL_PAY LOGIN ...
"freeze the account" => freeze true. "don't check any further rules" => stop true; "keep checking the rest" => stop false.
"a transfer to a payee they have never paid before" => {"fact":"counterparty.is_new","op":"eq","value":true}.
"SIM was swapped 60 minutes ago or less" => {"fact":"f.mins_since_sim_swap","op":"lte","value":60}.
Outgoing payments = transfers, MFS cash-outs, card payments, bill payments.
Use ONLY these keywords (pick the one whose definition fits exactly: event types, key, window, whether current counts):
""" + ", ".join(sorted(ALL_KEYWORDS)) + """
Feature definitions: f.out_count_{10,15,20,25,30}m / f.out_cnt_60m = count of earlier outgoing payments of same account in window;
f.out_sum_{15,30,60,90}m sum of earlier outgoing amounts same account (f.out_sum_30m_inc includes current);
f.failed_logins_{20,30,45,60}m / f.failed_25m = earlier failed logins same customer; f.dev_fail_30m = failed logins same device;
f.mins_since_{sim_swap,device_change,reset,fail,login,out} = minutes since latest earlier event;
f.agents_90m distinct agents of cash-outs same account (incl current); f.bills_20m; f.card_cnt_5m, f.card_count_10m, f.card_txn_15m, f.card_30m counts of earlier card payments same card;
f.card_max_30m (excl current), f.card_max_120m (incl current) largest card amount; f.small_card_10m card payments of 100 or less;
f.cash_count_60m cash-outs same customer; f.cashouts_10m cash-outs same account; f.cash_max_45m largest cash-out same account;
f.cp_senders_30m, f.senders_15m, f.senders_to_cp_60m (incl current) / f.payers_60m (excl current) distinct sending accounts to same payee;
f.cust_amt_60m sum of transfers/logins same customer; f.dev_big_60m transfers/cash-outs of 10000 or more same device; f.dev_people_60m distinct customers on device;
f.devices_60m distinct devices of customer's logins; f.last_memo, f.last_out_memo, f.last_reset_method, f.new_device; f.out_new_sum_90m sum of earlier transfers to new payees; f.tr_max_60m largest earlier transfer.
If the text mentions something no keyword defines (e.g. a risk score or a window the table lacks), use a fact named "unknown.<short_name>".
Say nothing except the JSON."""


def _valid(c) -> bool:
    if not isinstance(c, dict):
        return False
    if "fact" in c:
        return isinstance(c["fact"], str) and c.get("op") in {
            "eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
    if "all" in c:
        return isinstance(c["all"], list) and all(_valid(x) for x in c["all"])
    if "any" in c:
        return isinstance(c["any"], list) and all(_valid(x) for x in c["any"])
    if "not" in c:
        return _valid(c["not"])
    return False


async def compile_with_llm(text: str):
    """Return compiled rule dict or None."""
    import anthropic
    try:
        resp = await _get_client().messages.create(
            model=MODEL,
            max_tokens=4000,
            output_config={"effort": "low"},
            system=SYSTEM,
            messages=[{"role": "user", "content": text}],
        )
    except anthropic.APIError:
        return None
    except Exception:
        return None
    if resp.stop_reason == "refusal":
        return None
    out = "".join(b.text for b in resp.content if b.type == "text")
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        return None
    try:
        c = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    then = c.get("then") or {}
    if not _valid(c.get("when")) or then.get("decision") not in ("APPROVE", "HOLD", "DECLINE"):
        return None
    if then.get("reason") not in ("ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
                                  "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"):
        return None
    return {"when": c["when"],
            "then": {"decision": then["decision"], "reason": then["reason"],
                     "freeze": bool(then.get("freeze")) and then["decision"] == "DECLINE"},
            "stop": bool(c.get("stop"))}
