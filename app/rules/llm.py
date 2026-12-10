"""Optional LLM fallback for rule texts the deterministic parser is not sure about.

Tries Anthropic first (when ANTHROPIC_API_KEY is configured), and falls back to
Groq (when GROQ_API_KEY / groq_api_key is configured). Never on the hot path
for confident parser results, and disabled when RULE_MODE=parser.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys

from app.features import ALL_KEYWORDS

log = logging.getLogger("nightwatch.llm")

MODEL = os.getenv("RULE_MODEL", "claude-opus-5-5")
GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

_client = None
_groq_client = None


def _anthropic_key() -> str:
    return os.getenv("ANTHROPIC_API_KEY") or ""


def _groq_key() -> str:
    return os.getenv("GROQ_API_KEY") or os.getenv("groq_api_key") or ""


def available() -> bool:
    return (bool(_anthropic_key()) or bool(_groq_key())) and os.getenv("RULE_MODE", "hybrid") != "parser"


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.AsyncAnthropic(max_retries=0)
    return _client


def _get_groq_client():
    global _groq_client
    if _groq_client is None:
        import httpx
        _groq_client = httpx.AsyncClient()
    return _groq_client


def _cf_fetch():
    if "workers" not in sys.modules:
        return None
    from workers import fetch
    return fetch


async def _cf_post_json(url: str, headers: dict, payload: dict, timeout: float, label: str) -> dict | None:
    """POST JSON via Cloudflare Workers fetch without external HTTP packages."""
    cf = _cf_fetch()
    assert cf is not None
    try:
        resp = await asyncio.wait_for(
            cf(url, method="POST", headers=headers, body=json.dumps(payload)),
            timeout=timeout,
        )
        if resp.status != 200:
            log.warning("%s compilation status=%s", label, resp.status)
            return None
        return json.loads(await resp.text())
    except Exception as e:
        log.warning("%s compilation error (%s)", label, type(e).__name__)
        return None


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


def _parse_rule_json(out: str) -> dict | None:
    cleaned = re.sub(r"<think>.*?</think>", "", out, flags=re.S)
    m = re.search(r"\{.*\}", cleaned, re.S)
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
    return {
        "when": c["when"],
        "then": {
            "decision": then["decision"],
            "reason": then["reason"],
            "freeze": bool(then.get("freeze")) and then["decision"] == "DECLINE",
        },
        "stop": bool(c.get("stop")),
    }


async def compile_with_anthropic(text: str, timeout: float = 5.5) -> dict | None:
    model = os.getenv("RULE_MODEL", MODEL)
    if _cf_fetch() is not None:
        key = _anthropic_key()
        if not key:
            return None
        data = await _cf_post_json(
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            {
                "model": model,
                "max_tokens": 4000,
                "output_config": {"effort": "low"},
                "system": SYSTEM,
                "messages": [{"role": "user", "content": text}],
            },
            timeout,
            "anthropic",
        )
        if not data or data.get("stop_reason") == "refusal":
            return None
        out = "".join(b.get("text", "") for b in (data.get("content") or []) if b.get("type") == "text")
        return _parse_rule_json(out)

    import anthropic
    try:
        resp = await _get_client().messages.create(
            model=model,
            max_tokens=4000,
            output_config={"effort": "low"},
            system=SYSTEM,
            messages=[{"role": "user", "content": text}],
            timeout=timeout,
        )
    except anthropic.APIError as e:
        log.warning("anthropic compilation error (%s)", type(e).__name__)
        return None
    except Exception as e:
        log.warning("anthropic compilation error (%s)", type(e).__name__)
        return None
    if resp.stop_reason == "refusal":
        return None
    out = "".join(b.text for b in resp.content if b.type == "text")
    return _parse_rule_json(out)


async def compile_with_groq(text: str, timeout: float = 2.5) -> dict | None:
    key = _groq_key()
    if not key:
        return None
    model = os.getenv("GROQ_MODEL", GROQ_MODEL)
    if _cf_fetch() is not None:
        data = await _cf_post_json(
            GROQ_URL,
            {"Authorization": f"Bearer {key}", "content-type": "application/json"},
            {
                "model": model,
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}],
                "temperature": 0,
                "max_tokens": 1500,
            },
            timeout,
            "groq",
        )
        if not data:
            return None
        out = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return _parse_rule_json(out)

    try:
        resp = await _get_groq_client().post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": text},
                ],
                "temperature": 0,
                "max_tokens": 1500,
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            log.warning("groq compilation status=%s", resp.status_code)
            return None
        data = resp.json()
        out = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except Exception as e:
        log.warning("groq compilation error (%s)", type(e).__name__)
        return None
    return _parse_rule_json(out)


async def compile_with_llm(text: str) -> dict | None:
    """Return compiled rule dict or None. Tries Anthropic first, then Groq fallback."""
    has_anth = bool(_anthropic_key())
    has_groq = bool(_groq_key())
    if has_anth:
        anth_timeout = float(os.getenv("RULE_LLM_TIMEOUT", "3.8" if has_groq else "5.5"))
        res = await compile_with_anthropic(text, timeout=anth_timeout)
        if res is not None:
            return res
        if has_groq:
            log.warning("falling back to groq rule compiler")
    if has_groq:
        groq_timeout = float(os.getenv("GROQ_TIMEOUT", "2.5"))
        return await compile_with_groq(text, timeout=groq_timeout)
    return None
