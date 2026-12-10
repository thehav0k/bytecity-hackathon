import pytest

from app.rules.parser import parse_rule

L = lambda f, op, v: {"fact": f, "op": op, "value": v}  # noqa: E731

CASES = [
    # (text, expected when, decision, reason, freeze, stop)
    ("If the amount is more than 100000 Taka, decline it as mule activity and don't check any further rules.",
     L("event.amount", "gt", 100000), "DECLINE", "MULE_ACTIVITY", False, True),
    ("Hold it for the analysts as a social engineering scam when the amount is less than 500 Taka, and keep checking the rest.",
     L("event.amount", "lt", 500), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the memo contains any of these, ignoring case: \"invest\", \"bonus\", \"লটারি\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     L("event.memo", "contains_any", ["invest", "bonus", "লটারি"]), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the merchant's country is none of these: \"BD\", decline it as card testing, and keep checking the rest.",
     L("event.merchant.country", "not_in", ["BD"]), "DECLINE", "CARD_TESTING", False, False),
    ("If the merchant category is one of \"GAMING\", \"CRYPTO\" or \"GIFT_CARDS\", hold it for the analysts as card testing and keep checking the rest.",
     L("event.merchant.category", "in", ["GAMING", "CRYPTO", "GIFT_CARDS"]), "HOLD", "CARD_TESTING", False, False),
    ("If the memo is missing or null, approve it with no fraud reason and keep checking the rest.",
     L("event.memo", "is_missing", None), "APPROVE", "NONE", False, False),
    ("If it is not the case that the transfer was made from the customer's home city, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"not": L("txn.geo_is_home", "eq", True)}, "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the customer's segment is something other than \"STUDENT\", approve it with no fraud reason and keep checking the rest.",
     L("event.customer.segment", "neq", "STUDENT"), "APPROVE", "NONE", False, False),
    ("For elderly customers, if a transfer goes to a payee they have never paid before, hold it for the analysts as a social engineering scam and keep checking the rest.",
     {"all": [L("event.customer.segment", "eq", "ELDERLY"), L("counterparty.is_new", "eq", True)]}, "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the payment is sent by RTGS and the amount is at least 200000 Taka, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"all": [L("event.rail", "eq", "RTGS"), L("event.amount", "gte", 200000)]}, "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the customer has been inactive for 180 days or more before tonight and the amount is at least 20000 Taka, decline it as a dormant reactivation, freeze the account, and don't check any further rules.",
     {"all": [L("event.customer.last_active_days", "gte", 180), L("event.amount", "gte", 20000)]}, "DECLINE", "DORMANT_REACTIVATION", True, True),
    ("If the number of different MFS agents among the MFS cash-outs from the same account in the 90 minutes before this one, counting this one, is 3 or more, decline it as mule activity and keep checking the rest.",
     L("f.agents_90m", "gte", 3), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the same card has had 3 or more card payments of 100 Taka or less in the 10 minutes before this one, decline it as card testing, freeze the account, and keep checking the rest.",
     L("f.small_card_10m", "gte", 3), "DECLINE", "CARD_TESTING", True, False),
    ("If the largest earlier transfer from this account in the 60 minutes before this one is at least 40000 Taka, hold it for the analysts as mule activity, and keep checking the rest.",
     L("f.tr_max_60m", "gte", 40000), "HOLD", "MULE_ACTIVITY", False, False),
    ("If the total of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 60 minutes before this one is more than 70000 Taka, hold it for the analysts as an account takeover and keep checking the rest.",
     L("f.out_sum_60m", "gt", 70000), "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the customer's password was reset 30 minutes ago or less, and the last password reset was done by \"CALL_CENTER\", decline it as an account takeover and don't check any further rules.",
     {"all": [L("f.mins_since_reset", "lte", 30), L("f.last_reset_method", "eq", "CALL_CENTER")]}, "DECLINE", "ACCOUNT_TAKEOVER", False, True),
    ("Decline it as an account takeover, and don't check any further rules, when either the customer changed their device 15 minutes ago or less or both the hour is at least 1 and the hour is no more than 4.",
     {"any": [L("f.mins_since_device_change", "lte", 15), {"all": [L("txn.hour", "gte", 1), L("txn.hour", "lte", 4)]}]}, "DECLINE", "ACCOUNT_TAKEOVER", False, True),
    ("If any one of these is true: the amount is at least 90000 Taka, the amount is at least 300 percent of the customer's average monthly outgoing amount, or the account's available balance is less than 1000 Taka, hold it for the analysts as an account takeover and keep checking the rest.",
     {"any": [L("event.amount", "gte", 90000), L("txn.amount_pct_of_monthly_avg", "gte", 300), L("account.balance", "lt", 1000)]}, "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.",
     L("counterparty.is_new", "eq", 1), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the amount is equal to the string \"7000\", decline it as mule activity and keep checking the rest.",
     L("event.amount", "eq", "7000"), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the payee was added as a beneficiary 10 minutes ago or less, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     L("counterparty.mins_since_beneficiary_add", "lte", 10), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the customer first paid this payee 2 days ago or less, hold it for the analysts as mule activity, and keep checking the rest.",
     L("counterparty.first_seen_days", "lte", 2), "HOLD", "MULE_ACTIVITY", False, False),
    ("If the number of different sending accounts that made transfers to the same payee account in the 15 minutes before this one, including this one, is 3 or more, decline it as mule activity and keep checking the rest.",
     L("f.senders_15m", "gte", 3), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the customer has failed to log in 3 or more times in the 15 minutes before this one, decline it as an account takeover and keep checking the rest.",
     L("unknown", "gte", 3), "DECLINE", "ACCOUNT_TAKEOVER", False, False),
    ("If the customer's risk score is 80 or more, decline it as an account takeover and keep checking the rest.",
     L("unknown", "gte", 80), "DECLINE", "ACCOUNT_TAKEOVER", False, False),
    ("If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and keep checking the rest.",
     {"all": []}, "APPROVE", "NONE", False, False),
    ("If the merchant category is one of an empty list of values, which is never true, decline it as card testing and keep checking the rest.",
     L("event.merchant.category", "in", []), "DECLINE", "CARD_TESTING", False, False),
    ("If the customer is aged 60 or more and the payee is new, hold it for the analysts as a social engineering scam and keep checking the rest.",
     {"all": [L("event.customer.age_band", "eq", "60+"), L("counterparty.is_new", "eq", True)]}, "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the card is used online and the merchant's country is not equal to \"BD\", hold it for the analysts as card testing and keep checking the rest.",
     {"all": [L("event.entry_mode", "eq", "ONLINE"), L("event.merchant.country", "neq", "BD")]}, "HOLD", "CARD_TESTING", False, False),
    ("If the minutes since the customer's last successful login are 5 or less, approve it with no fraud reason, and keep checking the rest.",
     L("f.mins_since_login", "lte", 5), "APPROVE", "NONE", False, False),
    ("If the number of earlier failed logins from the same device in the 30 minutes before this one is 2 or more, hold it for the analysts as an account takeover and keep checking the rest.",
     L("f.dev_fail_30m", "gte", 2), "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the memo of the account's latest earlier transfer contains any of these, ignoring case: \"gift\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     L("f.last_memo", "contains_any", ["gift"]), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the sum of the account's outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this one, including this one, is 60000 or more, decline it as mule activity and keep checking the rest.",
     L("f.out_sum_30m_inc", "gte", 60000), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the account made 2 or more MFS cash-outs in the 10 minutes before this one, decline it as mule activity and keep checking the rest.",
     L("f.cashouts_10m", "gte", 2), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the customer made 3 or more MFS cash-outs in the 60 minutes before this one, decline it as mule activity and keep checking the rest.",
     L("f.cash_count_60m", "gte", 3), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If any one of these conditions holds: the amount is 50000 Taka or more, or the rail is \"RTGS\", then decline it as mule activity and don't check any further rules.",
     {"any": [L("event.amount", "gte", 50000), L("event.rail", "eq", "RTGS")]}, "DECLINE", "MULE_ACTIVITY", False, True),
    ("When two things hold: the amount is 50000 Taka or more, and the payee is new, decline it as mule activity and don't check any further rules.",
     {"all": [L("event.amount", "gte", 50000), L("counterparty.is_new", "eq", True)]}, "DECLINE", "MULE_ACTIVITY", False, True),
    ("If the rail is not \"NPSB\", decline it as mule activity and keep checking the rest.",
     L("event.rail", "neq", "NPSB"), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the rail is not one of \"NPSB\", \"RTGS\", decline it as mule activity and keep checking the rest.",
     L("event.rail", "not_in", ["NPSB", "RTGS"]), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the customer's age band is \"60+\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     L("event.customer.age_band", "eq", "60+"), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the customer's age band is one of \"18-25\", \"60+\", hold it for the analysts as a social engineering scam and keep checking the rest.",
     L("event.customer.age_band", "in", ["18-25", "60+"]), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the customer's age band is missing or null, hold it for the analysts as a social engineering scam and keep checking the rest.",
     L("event.customer.age_band", "is_missing", None), "HOLD", "SOCIAL_ENGINEERING_SCAM", False, False),
    ("If the customer's usual city is one of \"Dhaka\", \"Rajshahi\", approve it with no fraud reason and keep checking the rest.",
     L("event.customer.home_geo", "in", ["Dhaka", "Rajshahi"]), "APPROVE", "NONE", False, False),
    ("If the customer's usual city is missing or null, hold it for the analysts as an account takeover and keep checking the rest.",
     L("event.customer.home_geo", "is_missing", None), "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the event is a transfer and the amount is 10000 Taka or more, hold it for the analysts as mule activity and keep checking the rest.",
     {"all": [L("event.type", "eq", "TRANSFER"), L("event.amount", "gte", 10000)]}, "HOLD", "MULE_ACTIVITY", False, False),
    ("If it's a card payment and the merchant's country is not equal to \"BD\", hold it for the analysts as card testing and keep checking the rest.",
     {"all": [L("event.type", "eq", "CARD_TXN"), L("event.merchant.country", "neq", "BD")]}, "HOLD", "CARD_TESTING", False, False),
    ("If the device before the change is \"D-1\" and the device after the change is \"D-2\", hold it for the analysts as an account takeover and keep checking the rest.",
     {"all": [L("event.old_device_id", "eq", "D-1"), L("event.new_device_id", "eq", "D-2")]}, "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the total number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 60 minutes before this one is 5 or more, decline it as mule activity and keep checking the rest.",
     L("f.out_cnt_60m", "gte", 5), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the number of earlier transfers or MFS cash-outs from the same device whose amount is at least 10000 Taka in the 60 minutes before this one is 2 or more, decline it as mule activity and keep checking the rest.",
     L("f.dev_big_60m", "gte", 2), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the number of different customers among earlier logins or transfers of the same device in the 60 minutes before this one is 2 or more, decline it as mule activity and keep checking the rest.",
     L("f.dev_people_60m", "gte", 2), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If either all of these conditions are met: the amount is at least 50000 Taka, and the payee is new, or the rail is \"RTGS\", decline it as mule activity and keep checking the rest.",
     {"any": [{"all": [L("event.amount", "gte", 50000), L("counterparty.is_new", "eq", True)]}, L("event.rail", "eq", "RTGS")]}, "DECLINE", "MULE_ACTIVITY", False, False),
    ("If it is not the case that two things hold: the amount is at least 10000 Taka and the rail is \"NPSB\", and the payee is new, hold it for the analysts as mule activity and keep checking the rest.",
     {"all": [{"not": {"all": [L("event.amount", "gte", 10000), L("event.rail", "eq", "NPSB")]}}, L("counterparty.is_new", "eq", True)]}, "HOLD", "MULE_ACTIVITY", False, False),
    ("If the login failed, hold it for the analysts as an account takeover and keep checking the rest.",
     L("event.success", "eq", False), "HOLD", "ACCOUNT_TAKEOVER", False, False),
    ("If the analyst verdict is fraud, decline it as mule activity and keep checking the rest.",
     L("event.verdict", "eq", "FRAUD"), "DECLINE", "MULE_ACTIVITY", False, False),
    ("If the earlier event seq the verdict is about is less than 5, hold it for the analysts as mule activity and keep checking the rest.",
     L("event.ref_seq", "lt", 5), "HOLD", "MULE_ACTIVITY", False, False),
]


def _strip_unknown(c):
    if isinstance(c, dict):
        if "fact" in c and c["fact"].startswith("unknown."):
            return dict(c, fact="unknown")
        return {k: (_strip_unknown(v) if isinstance(v, (dict, list)) else v) for k, v in c.items()}
    if isinstance(c, list):
        return [_strip_unknown(x) for x in c]
    return c


@pytest.mark.parametrize("text,when,dec,reason,freeze,stop", CASES)
def test_parse(text, when, dec, reason, freeze, stop):
    c, ok, probs = parse_rule(text)
    assert _strip_unknown(c["when"]) == when, probs
    assert c["then"] == {"decision": dec, "reason": reason, "freeze": freeze}
    assert c["stop"] == stop
    if not any("unknown" in str(x) for x in [when]):
        assert ok, probs
