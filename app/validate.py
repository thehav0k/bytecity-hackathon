"""Request validation (Problem Statement §7, §8.4). Returns an error code or None."""
from __future__ import annotations

import re
from datetime import datetime, date

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

STR, INT, POSINT, BOOL, TS, OBJ, ARR = "str", "int", "posint", "bool", "ts", "obj", "arr"


class Invalid(Exception):
    def __init__(self, code):
        self.code = code


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _check_ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise Invalid("INVALID_FIELD")
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        raise Invalid("INVALID_FIELD")


def _req(obj, key, kind, enum=None, nullable=False):
    if key not in obj or (obj[key] is None and not nullable):
        raise Invalid("MISSING_FIELD")
    v = obj[key]
    if v is None:
        return v
    if kind == STR:
        if not isinstance(v, str):
            raise Invalid("INVALID_FIELD")
        if enum is not None and v not in enum:
            raise Invalid("INVALID_FIELD")
    elif kind == INT:
        if not _is_int(v):
            raise Invalid("INVALID_FIELD")
    elif kind == POSINT:
        if not _is_int(v) or v <= 0:
            raise Invalid("INVALID_FIELD")
    elif kind == BOOL:
        if not isinstance(v, bool):
            raise Invalid("INVALID_FIELD")
    elif kind == TS:
        _check_ts(v)
    elif kind == OBJ:
        if not isinstance(v, dict):
            raise Invalid("INVALID_FIELD")
    elif kind == ARR:
        if not isinstance(v, list):
            raise Invalid("INVALID_FIELD")
    return v


def _customer(e):
    c = _req(e, "customer", OBJ)
    _req(c, "id", STR)
    _req(c, "segment", STR, SEGMENTS)
    _req(c, "age_band", STR, AGE_BANDS)
    for k in ("account_age_days", "last_active_days", "avg_monthly_out"):
        v = _req(c, k, INT)
        if v < 0:
            raise Invalid("INVALID_FIELD")
    _req(c, "home_geo", STR)


def _memo(e):
    if "memo" in e and e["memo"] is not None and not isinstance(e["memo"], str):
        raise Invalid("INVALID_FIELD")


def _money(e):
    _customer(e)
    _req(e, "account_id", STR)
    _req(e, "amount", POSINT)


def _v_transfer(e):
    _money(e)
    _req(e, "rail", STR, RAILS)
    _req(e, "device_id", STR)
    _req(e, "geo", STR)
    cp = _req(e, "counterparty", OBJ)
    _req(cp, "account_id", STR)
    _req(cp, "bank", STR)
    _req(cp, "name", STR)
    if "first_seen" not in cp:
        raise Invalid("MISSING_FIELD")
    fs = cp["first_seen"]
    if fs is not None:
        if not isinstance(fs, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", fs):
            raise Invalid("INVALID_FIELD")
        try:
            date.fromisoformat(fs)
        except ValueError:
            raise Invalid("INVALID_FIELD")
    _memo(e)


def _v_card(e):
    _money(e)
    _req(e, "card_id", STR)
    m = _req(e, "merchant", OBJ)
    for k in ("id", "category", "country"):
        _req(m, k, STR)
    _req(e, "entry_mode", STR, ENTRY_MODES)


def _v_cashout(e):
    _money(e)
    _req(e, "agent_id", STR)
    _req(e, "geo", STR)
    _memo(e)


def _v_bill(e):
    _money(e)
    _req(e, "biller_category", STR)


def _v_salary(e):
    _money(e)
    _req(e, "source", STR)


def _v_remit(e):
    _money(e)
    _req(e, "source_country", STR)


def _v_login(e):
    _customer(e)
    _req(e, "device_id", STR)
    _req(e, "geo", STR)
    _req(e, "success", BOOL)


def _v_device_change(e):
    _customer(e)
    _req(e, "old_device_id", STR)
    _req(e, "new_device_id", STR)


def _v_reset(e):
    _customer(e)
    _req(e, "device_id", STR)
    _req(e, "method", STR)


def _v_benef(e):
    _customer(e)
    b = _req(e, "beneficiary", OBJ)
    for k in ("account_id", "bank", "name"):
        _req(b, k, STR)


def _v_verdict(e):
    v = _req(e, "ref_seq", INT)
    if v < 1:
        raise Invalid("INVALID_FIELD")
    _req(e, "verdict", STR, VERDICTS)


def _ruleset(rs):
    if not isinstance(rs, dict):
        raise Invalid("INVALID_FIELD")
    if "rules" not in rs or rs["rules"] is None:
        raise Invalid("MISSING_FIELD")
    if not isinstance(rs["rules"], list):
        raise Invalid("INVALID_FIELD")


def _v_start(e):
    c = _req(e, "config", OBJ)
    _req(c, "night_start", TS)
    _req(c, "night_end", TS)
    v = _req(c, "hold_capacity_per_hour", INT)
    if v < 0:
        raise Invalid("INVALID_FIELD")
    v = _req(c, "gap_timeout_ms", INT)
    if v < 0:
        raise Invalid("INVALID_FIELD")
    accts = _req(c, "accounts", ARR)
    for a in accts:
        if not isinstance(a, dict):
            raise Invalid("INVALID_FIELD")
        _req(a, "account_id", STR)
        _req(a, "customer_id", STR)
        _req(a, "balance", INT)
    _req(c, "rules", OBJ)
    _ruleset(c["rules"])


def _v_rules(e):
    _req(e, "rules", OBJ)
    _ruleset(e["rules"])


def _v_end(e):
    pass


def _v_sim(e):
    _customer(e)


VALIDATORS = {
    "ANALYST_VERDICT": _v_verdict, "BENEFICIARY_ADD": _v_benef, "BILL_PAY": _v_bill,
    "CARD_TXN": _v_card, "DEVICE_CHANGE": _v_device_change, "LOGIN": _v_login,
    "MFS_CASHOUT": _v_cashout, "PASSWORD_RESET": _v_reset, "REMITTANCE_IN": _v_remit,
    "RULES_UPDATE": _v_rules, "SALARY_CREDIT": _v_salary, "SESSION_END": _v_end,
    "SESSION_START": _v_start, "SIM_SWAP": _v_sim, "TRANSFER": _v_transfer,
}
MONEY_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN"}


def validate_shape(e) -> str | None:
    """Session-independent checks."""
    if not isinstance(e, dict):
        return "MALFORMED_JSON"
    try:
        _req(e, "session_id", STR)
        seq = _req(e, "seq", INT)
        if seq < 1:
            raise Invalid("INVALID_FIELD")
        t = _req(e, "type", STR)
        if t not in VALIDATORS:
            return "UNKNOWN_TYPE"
        _req(e, "ts", TS)
        _req(e, "received_at", TS)
        VALIDATORS[t](e)
    except Invalid as x:
        return x.code
    return None


def validate_accounts(e, accounts: dict) -> str | None:
    if e["type"] in MONEY_TYPES:
        if e["account_id"] not in accounts:
            return "UNKNOWN_ACCOUNT"
        if e["type"] == "TRANSFER" and e["rail"] == "INTERNAL":
            if e["counterparty"]["account_id"] not in accounts:
                return "UNKNOWN_ACCOUNT"
    return None
