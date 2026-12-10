"""Built-in facts and history features (Rule Language §1.5, §1.6, §2)."""
from __future__ import annotations

from datetime import datetime, date, timedelta, timezone

DHAKA = timezone(timedelta(hours=6))

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_OUT = set(OUT4)
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}

MISSING = object()


def parse_ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")


def get_path(obj, path: str):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return MISSING
    return MISSING if cur is None else cur


# key extractors
def _k_account(e):
    return get_path(e, "account_id")


def _k_customer(e):
    return get_path(e, "customer.id")


def _k_card(e):
    return get_path(e, "card_id")


def _k_device(e):
    return get_path(e, "device_id")


def _k_payee(e):
    return get_path(e, "counterparty.account_id")


KEYS = {"account": _k_account, "customer": _k_customer, "card": _k_card,
        "device": _k_device, "payee": _k_payee}


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _amt_ge_10000(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _amt_le_100(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _new_payee(e):
    return get_path(e, "counterparty.first_seen") is MISSING


def F(kind, types, key, window=None, incl=False, flt=None, field=None):
    return dict(kind=kind, types=tuple(types), key=key, window=window,
                incl=incl, flt=flt, field=field)


FEATURES: dict[str, dict] = {
    "f.agents_90m": F("distinct", ["MFS_CASHOUT"], "account", 90, True, field="agent_id"),
    "f.bills_20m": F("count", ["BILL_PAY"], "account", 20),
    "f.card_30m": F("count", ["CARD_TXN"], "card", 30),
    "f.card_cnt_5m": F("count", ["CARD_TXN"], "card", 5),
    "f.card_count_10m": F("count", ["CARD_TXN"], "card", 10),
    "f.card_max_120m": F("max", ["CARD_TXN"], "card", 120, True),
    "f.card_max_30m": F("max", ["CARD_TXN"], "card", 30),
    "f.card_txn_15m": F("count", ["CARD_TXN"], "card", 15),
    "f.cash_count_60m": F("count", ["MFS_CASHOUT"], "customer", 60),
    "f.cash_max_45m": F("max", ["MFS_CASHOUT"], "account", 45),
    "f.cashouts_10m": F("count", ["MFS_CASHOUT"], "account", 10),
    "f.cp_senders_30m": F("distinct", ["TRANSFER"], "payee", 30, True, field="account_id"),
    "f.cust_amt_60m": F("sum", ["TRANSFER", "LOGIN"], "customer", 60),
    "f.dev_big_60m": F("count", ["TRANSFER", "MFS_CASHOUT"], "device", 60, flt=_amt_ge_10000),
    "f.dev_fail_30m": F("count", ["LOGIN"], "device", 30, flt=_failed),
    "f.dev_people_60m": F("distinct", ["LOGIN", "TRANSFER"], "device", 60, field="customer.id"),
    "f.devices_60m": F("distinct", ["LOGIN"], "customer", 60, field="device_id"),
    "f.failed_25m": F("count", ["LOGIN"], "customer", 25, flt=_failed),
    "f.last_memo": F("last", ["TRANSFER"], "account", field="memo"),
    "f.last_out_memo": F("last", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo"),
    "f.last_reset_method": F("last", ["PASSWORD_RESET"], "customer", field="method"),
    "f.mins_since_device_change": F("since", ["DEVICE_CHANGE"], "customer"),
    "f.mins_since_fail": F("since", ["LOGIN"], "customer", flt=_failed),
    "f.mins_since_login": F("since", ["LOGIN"], "customer", flt=_succeeded),
    "f.mins_since_out": F("since", OUT4, "account"),
    "f.mins_since_reset": F("since", ["PASSWORD_RESET"], "customer"),
    "f.mins_since_sim_swap": F("since", ["SIM_SWAP"], "customer"),
    "f.new_device": F("last", ["DEVICE_CHANGE"], "customer", field="new_device_id"),
    "f.out_cnt_60m": F("count", OUT4, "account", 60),
    "f.out_new_sum_90m": F("sum", ["TRANSFER"], "account", 90, flt=_new_payee),
    "f.out_sum_30m_inc": F("sum", OUT4, "account", 30, True),
    "f.payers_60m": F("distinct", ["TRANSFER"], "payee", 60, field="account_id"),
    "f.senders_15m": F("distinct", ["TRANSFER"], "payee", 15, True, field="account_id"),
    "f.senders_to_cp_60m": F("distinct", ["TRANSFER"], "payee", 60, True, field="account_id"),
    "f.small_card_10m": F("count", ["CARD_TXN"], "card", 10, flt=_amt_le_100),
    "f.tr_max_60m": F("max", ["TRANSFER"], "account", 60),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = F("count", ["LOGIN"], "customer", _n, flt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = F("count", OUT4, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = F("sum", OUT4, "account", _n)

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out",
    "event.customer.home_geo", "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method",
    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}

ALL_KEYWORDS = set(FEATURES) | BUILTINS | EVENT_FIELDS


def is_known(fact: str) -> bool:
    if fact in FEATURES or fact in BUILTINS:
        return True
    return fact.startswith("event.")


def _tag(v):
    """JSON-type-aware identity for distinct counts."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    return (type(v).__name__, v if not isinstance(v, (dict, list)) else repr(v))


def compute_feature(name: str, ev: dict, t: datetime, history: list):
    spec = FEATURES[name]
    keyf = KEYS[spec["key"]]
    cur_key = keyf(ev)
    if cur_key is MISSING:
        return None
    types, W, flt = spec["types"], spec["window"], spec["flt"]
    lo = t - timedelta(minutes=W) if W is not None else None

    def qualifies(e):
        if e["type"] not in types:
            return False
        k = keyf(e)
        if k is MISSING or _tag(k) != _tag(cur_key):
            return False
        if flt is not None and not flt(e):
            return False
        return True

    kind = spec["kind"]
    if kind in ("since", "last"):
        for e, et in reversed(history):
            if qualifies(e):
                if kind == "since":
                    return int((t - et).total_seconds() // 60)
                v = get_path(e, spec["field"])
                return None if v is MISSING else v
        return None

    matches = [e for e, et in history if lo <= et <= t and qualifies(e)]
    if spec["incl"] and qualifies(ev):
        matches.append(ev)
    if kind == "count":
        return len(matches)
    if kind == "sum":
        s = 0
        for e in matches:
            a = e.get("amount")
            if isinstance(a, (int, float)) and not isinstance(a, bool):
                s += a
        return s
    if kind == "max":
        vals = [e.get("amount") for e in matches
                if isinstance(e.get("amount"), (int, float)) and not isinstance(e.get("amount"), bool)]
        return max(vals) if vals else None
    if kind == "distinct":
        seen = set()
        for e in matches:
            v = get_path(e, spec["field"])
            if v is not MISSING:
                seen.add(_tag(v))
        return len(seen)
    return None


def compute_builtin(name: str, ev: dict, t: datetime, ctx) -> object:
    """ctx: object with .available_before (int|None), .confirmed_fraud (set), .history."""
    typ = ev["type"]
    out = typ in MONEY_OUT
    if name == "account.balance":
        return ctx.available_before if out else None
    if name == "txn.hour":
        return t.astimezone(DHAKA).hour if out else None
    if name == "txn.geo_is_home":
        if not out or "geo" not in ev or ev.get("geo") is None:
            return None
        return ev["geo"] == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out:
            return None
        avg = get_path(ev, "customer.avg_monthly_out")
        avg = avg if isinstance(avg, int) and not isinstance(avg, bool) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return None
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        try:
            d = date.fromisoformat(fs)
        except (TypeError, ValueError):
            return None
        return (t.astimezone(DHAKA).date() - d).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in ctx.confirmed_fraud
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = get_path(ev, "customer.id")
        for e, et in reversed(ctx.history):
            if (e["type"] == "BENEFICIARY_ADD" and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == payee):
                return int((t - et).total_seconds() // 60)
        return None
    return None


def fact_value(name: str, ev: dict, t: datetime, ctx):
    """Value of a fact for this event; None means missing."""
    if name.startswith("event."):
        v = get_path(ev, name[6:])
        return None if v is MISSING else v
    if name in FEATURES:
        return compute_feature(name, ev, t, ctx.history)
    if name in BUILTINS:
        return compute_builtin(name, ev, t, ctx)
    return None
