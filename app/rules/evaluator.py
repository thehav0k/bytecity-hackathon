"""Condition evaluation (Rule Language §1.3, §1.4). Strict types; missing -> false."""
from __future__ import annotations

import unicodedata


def _jtype(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    return "other"


def _jeq(a, b) -> bool:
    ta, tb = _jtype(a), _jtype(b)
    return ta == tb and ta != "other" and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact_val, op: str, value) -> bool:
    if op == "is_missing":
        return fact_val is None
    if fact_val is None:
        return False
    ft = _jtype(fact_val)
    if op in ("eq", "neq"):
        if _jtype(value) != ft or ft == "other":
            return False
        return (fact_val == value) if op == "eq" else (fact_val != value)
    if op in ("gt", "gte", "lt", "lte"):
        if ft != "num" or _jtype(value) != "num":
            return False
        return {"gt": fact_val > value, "gte": fact_val >= value,
                "lt": fact_val < value, "lte": fact_val <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or ft == "other":
            return False
        hit = any(_jeq(fact_val, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if ft != "str" or not isinstance(value, list):
            return False
        f = _norm(fact_val)
        return any(isinstance(x, str) and _norm(x) in f for x in value)
    return False


def collect_facts(cond, out: list):
    if not isinstance(cond, dict):
        return
    if "fact" in cond:
        if cond["fact"] not in out:
            out.append(cond["fact"])
    for k in ("all", "any"):
        for c in cond.get(k, []) or []:
            collect_facts(c, out)
    if "not" in cond:
        collect_facts(cond["not"], out)


def evaluate(cond, get) -> bool:
    """get(fact_name) -> value or None (missing)."""
    if "fact" in cond:
        return eval_leaf(get(cond["fact"]), cond.get("op"), cond.get("value"))
    if "all" in cond:
        return all(evaluate(c, get) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, get) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], get)
    return False
