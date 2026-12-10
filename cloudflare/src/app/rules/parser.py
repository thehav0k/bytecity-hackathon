"""Deterministic compiler: spoken rule text -> compiled rule (Rule Language §1.7).

parse_rule(text) -> (compiled: dict, confident: bool, problems: list[str])
compiled = {"when": cond, "then": {"decision","reason","freeze"}, "stop": bool}

Unresolvable leaves compile to an unknown fact (which reads as missing), so a
deliberately undefined fact behaves exactly as the spec requires.
"""
from __future__ import annotations

import re

from app.features import FEATURES, OUT4

# ----------------------------------------------------------------- helpers
UNKNOWN_PREFIX = "unknown."

REASONS = [
    (r"account takeover", "ACCOUNT_TAKEOVER"),
    (r"mule activity", "MULE_ACTIVITY"),
    (r"social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    (r"card testing", "CARD_TESTING"),
    (r"dormant reactivation", "DORMANT_REACTIVATION"),
    (r"no fraud reason", "NONE"),
]

SEGMENTS = [
    (r"students?", "STUDENT"), (r"salaried", "SALARIED"), (r"business(?:es)?", "BUSINESS"),
    (r"elderly", "ELDERLY"), (r"expat[- ]famil(?:y|ies)", "EXPAT_FAMILY"), (r"general", "GENERAL"),
]
RAILS = [(r"npsb", "NPSB"), (r"beftn", "BEFTN"), (r"rtgs", "RTGS"), (r"internal", "INTERNAL")]
ENTRY = [(r"online", "ONLINE"), (r"point[- ]of[- ]sale|\bpos\b|in[- ]person|in[- ]store", "POS")]
AGES = [
    (r"18\s*(?:-|to|–)\s*25", "18-25"), (r"26\s*(?:-|to|–)\s*35", "26-35"),
    (r"36\s*(?:-|to|–)\s*45", "36-45"), (r"46\s*(?:-|to|–)\s*59", "46-59"),
    (r"60\s*\+|60 _ormore|60 or older|60 and (?:over|above|older)|60 _orolder", "60+"),
]
TYPE_WORDS = [
    (r"mfs cash[- ]?outs?|cash[- ]?outs?", "MFS_CASHOUT"),
    (r"card payments?", "CARD_TXN"), (r"bill payments?", "BILL_PAY"),
    (r"salary credits?", "SALARY_CREDIT"), (r"incoming remittances?|remittances?", "REMITTANCE_IN"),
    (r"password resets?", "PASSWORD_RESET"), (r"sim swaps?", "SIM_SWAP"),
    (r"device changes?", "DEVICE_CHANGE"), (r"beneficiary adds?", "BENEFICIARY_ADD"),
    (r"log[- ]?ins?", "LOGIN"), (r"transfers?", "TRANSFER"),
    (r"analyst verdicts?", "ANALYST_VERDICT"),
]
VERDICTS = [(r"fraud", "FRAUD"), (r"legit(?:imate)?", "LEGIT")]

EVN = (r"(?:an? )?(?:transfers?|mfs cash[- ]?outs?|cash[- ]?outs?|card payments?|bill payments?|"
       r"logins?|log-ins?|sim swaps?|device changes?|password resets?|beneficiary adds?|"
       r"salary credits?|incoming remittances?)")
SEP = r"(?:\s*,\s*(?:or |and )?|\s+(?:or|and)\s+)"
EVLIST_RE = re.compile(EVN + r"(?:" + SEP + EVN + r")+")

ITEM = r"(?:the number |the string )?(?:«q\d+»|-?\d+(?![-–+])|true|false|null)"
LIST_BODY = ITEM + r"(?:" + SEP + ITEM + r")*"
ENUM_PAT = (
    r"18\s*(?:-|to|–)\s*25|26\s*(?:-|to|–)\s*35|36\s*(?:-|to|–)\s*45|46\s*(?:-|to|–)\s*59|"
    r"60\s*\+|60 or (?:more|older)|60 and (?:over|above|older)|"
    r"npsb|beftn|rtgs|internal|online|point[- ]of[- ]sale|pos|in[- ]person|in[- ]store|"
    r"students?|salaried|business(?:es)?|elderly|expat[- ]famil(?:y|ies)|general|"
    r"fraud|legit(?:imate)?|"
    r"mfs cash[- ]?outs?|cash[- ]?outs?|card payments?|bill payments?|salary credits?|"
    r"incoming remittances?|remittances?|password resets?|sim swaps?|device changes?|"
    r"beneficiary adds?|log[- ]?ins?|transfers?|analyst verdicts?"
)
ENUM_ITEM = r"\b(?:" + ENUM_PAT + r")(?=\s|$|[,.])"
ENUM_LIST_BODY = ENUM_ITEM + r"(?:" + SEP + ENUM_ITEM + r")*"
EMPTY_VALUES = r"an empty list(?: of values)?(?:,? which is (?:never|always) true)?"


class Ctx:
    def __init__(self):
        self.quotes: list[str] = []
        self.parens: list[str] = []
        self.evlists: list[str] = []
        self.lists: list[list] = []


def _value(tok: str, ctx: Ctx):
    tok = tok.strip()
    tok = re.sub(r"^the (?:number|string) ", "", tok)
    m = re.fullmatch(r"«q(\d+)»", tok)
    if m:
        return ctx.quotes[int(m.group(1))]
    if re.fullmatch(r"-?\d+", tok):
        return int(tok)
    return {"true": True, "false": False, "null": None}.get(tok, tok)


def _list_values(body: str, ctx: Ctx) -> list:
    if re.fullmatch(LIST_BODY, body):
        return [_value(x, ctx) for x in re.findall(ITEM, body)]
    out = []
    for tok in re.findall(ENUM_ITEM, body):
        mapped = None
        for tbl in (RAILS, ENTRY, SEGMENTS, AGES, VERDICTS, TYPE_WORDS):
            for pat, val in tbl:
                if re.fullmatch(pat, tok.replace("or more", "_ormore").replace("or older", "_orolder")):
                    mapped = val
                    break
            if mapped is not None:
                break
        out.append(mapped if mapped is not None else tok)
    return out


def _expand(text: str, ctx: Ctx) -> str:
    text = re.sub(r"«p(\d+)»", lambda m: ctx.parens[int(m.group(1))], text)
    text = re.sub(r"«e(\d+)»", lambda m: ctx.evlists[int(m.group(1))], text)
    return text


# ----------------------------------------------------------------- outcome
def _extract_outcome(s: str):
    decision = None
    m = (re.search(r"\b(approve|hold|decline)\s+(?:it|this|that|the \w+)", s)
         or re.search(r"\b(?:be\s+)(approved|held|declined)\b", s)
         or re.search(r"\b(approve|approved|hold|held|decline|declined)\b", s))
    if m:
        w = m.group(1)
        decision = "APPROVE" if w.startswith("approv") else "DECLINE" if w.startswith("declin") else "HOLD"
    reason = None
    for pat, code in REASONS:
        if re.search(pat, s):
            reason = code
            break
    freeze = bool(re.search(r"\bfreez\w* (?:the|their|this|that) account", s))
    stop = None
    if re.search(r"(?:don'?t|do not|never) check any (?:further|more|other) rules", s):
        stop = True
    elif re.search(r"keep checking the rest", s):
        stop = False

    patterns = [
        r"(?:once|when|if) (?:that|this|it|the rule) matches,?\s*",
        r"(?:and |, )?(?:then )?(?:don'?t|do not|never) check any (?:further|more|other) rules",
        r"(?:and |, )?(?:then )?keep checking the rest(?: of the rules)?",
        r"(?:and |, )?(?:then )?(?:also )?freez\w* (?:the|their|this|that) account",
        r"(?:then |you should |we |please )?\b(?:approve|hold|decline)\b(?:\s+(?:it|this|that|the \w+))+(?:\s+for (?:the )?analysts?(?: to review)?)?",
        r"(?:then |you should |we |please )\b(?:approve|hold|decline)\b(?:\s+for (?:the )?analysts?(?: to review)?)?",
        r"(?:it )?(?:should|must|will|is to) be \b(?:approved|held|declined)\b(?: for (?:the )?analysts?)?",
        r"\b(?:approved|held|declined)\b",
        r"(?:as an? |as )?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)",
        r"(?:with )?no fraud reason",
    ]
    for p in patterns:
        s = re.sub(p, " ‖ ", s)
    chunks = [c for c in s.split("‖")]
    best = ""
    for c in chunks:
        c = _clean_chunk(c)
        if len(c) > len(best):
            best = c
    return decision, reason, freeze, stop, best


def _clean_chunk(c: str) -> str:
    prev = None
    while prev != c:
        prev = c
        c = c.strip(" ,.;:")
        c = re.sub(r"^(?:if|when|whenever|where|in case|provided that|then|and|so|but)\b\s*", "", c)
        c = re.sub(r"\s*\b(?:then|and|so|in that case|once that matches|this applies)$", "", c)
    return c


# ----------------------------------------------------------------- tokenizer
STRUCT = [
    ("NOT", r"it(?:'s| is) not the case that"),
    ("TRUE", r"all of an empty list of conditions(?: (?:are|is) met)?(?:,? which is always true)?"),
    ("FALSE", r"(?:any|at least one) (?:one )?of an empty list of conditions(?: (?:are|is) met)?(?:,? which is never true)?"),
    ("ANYOF", r"(?:any|at least) one of (?:these|the following|those)(?: (?:conditions|things))?(?: (?:(?:is|are) (?:met|true)|holds?(?: true)?))?\s*:?"),
    ("ANYOF", r"any of (?:these|the following)(?: (?:conditions|things))?(?: (?:(?:is|are) (?:met|true)|holds?(?: true)?))?\s*:"),
    ("ALLOF", r"(?:all|each) of (?:these|the following|those)(?: (?:conditions|things))?(?: (?:(?:is|are) (?:met|true)|holds?(?: true)?))?\s*:?"),
    ("ALLOF", r"(?:two|three|four|five|six|seven|\d+) (?:things|conditions)(?: (?:all )?(?:come together|are (?:all )?(?:true|met)|hold|happen(?: together)?|apply|at once|together|at the same time))*\s*:"),
    ("ANYOF", r"(?:any|at least) one of (?:two|three|four|five|six|\d+) (?:things|conditions)\s*:?"),
    ("ONTOP", r"on top of (?:both of |all of |each of )?(?:those|that|these|them|this)(?: (?:two|three|conditions|things))?,?"),
    ("ONTOP", r"in addition(?: to (?:that|those|this|both|all of (?:those|that)))?,?|as well as|and also|plus"),
    ("EITHER", r"\beither\b"),
    ("BOTH", r"\bboth\b"),
    ("AND", r"\band\b"),
    ("OR", r"\bor\b"),
    ("COMMA", r"[,;]|\.\s|:\s"),
]
STRUCT_RE = re.compile("|".join(f"(?P<{k}{i}>{p})" for i, (k, p) in enumerate(STRUCT)))


def _protect(s: str, ctx: Ctx) -> str:
    s = re.sub(r"\(([^()]*)\)", lambda m: _store(ctx.parens, m.group(0), "p"), s)
    s = re.sub(r"contains any of (?:these|the following)(?: values| words)?,? ignoring case\s*:?\s*",
               " containsanyofic ", s)
    s = re.sub(r"(?<=containsanyofic )(" + EMPTY_VALUES + "|" + LIST_BODY + ")",
               lambda m: _store_list(ctx, m.group(1)), s)
    s = re.sub(r"(\b(?:(?:is|are|was|were)\s+not\s+one|(?:one|none))\s+of(?: these| the following| the values| these values)?\s*:?\s*)(" + EMPTY_VALUES + "|" + ENUM_LIST_BODY + "|" + LIST_BODY + ")",
               lambda m: m.group(1).replace(":", " ") + _store_list(ctx, m.group(2)), s)
    s = re.sub(r",?\s*\bcounted on a (?:dhaka )?calendar(?: in dhaka)?\b\s*,?", " caldhaka ", s)
    s = re.sub(r",?\s*(?:and\s+)?\b(?:not counting|excluding|without counting) (?:this|the current)(?: one| transfer| payment| event| cash[- ]?out)?\b\s*,?", " exclthisone ", s)
    s = re.sub(r",?\s*(?:and\s+)?\b(?:this|the current) (?:one|transfer|payment|event|cash[- ]?out) (?:does not|doesn'?t) count\b\s*,?", " exclthisone ", s)
    s = re.sub(r",?\s*(?:and\s+)?\b(?:counting|including) (?:this|the current)(?: one| transfer| payment| event| cash[- ]?out)?(?: too| as well)?\b\s*,?", " inclthisone ", s)
    s = re.sub(r",?\s*(?:and\s+)?\b(?:this|the current) (?:one|transfer|payment|event|cash[- ]?out) (?:included|counts too|also counts)(?: if it qualifies)?\b\s*,?", " inclthisone ", s)
    s = EVLIST_RE.sub(lambda m: _store(ctx.evlists, m.group(0), "e"), s)
    s = re.sub(r"\bor (more|less|fewer|greater|null|older|younger|over|above|earlier)\b", r"_or\1", s)
    s = re.sub(r"\bboth ends\b", "bothends", s)
    s = re.sub(r"\b(\d+) and (over|above|older)\b", r"\1 _or\2", s)
    return s


def _store(arr, text, tag):
    arr.append(text)
    return f"«{tag}{len(arr) - 1}»"


def _store_list(ctx, body):
    if body.startswith("an empty list"):
        vals = []
    else:
        vals = _list_values(body, ctx)
    ctx.lists.append(vals)
    return f"«l{len(ctx.lists) - 1}»"


def _tokenize(s: str):
    toks = []
    pos = 0
    for m in STRUCT_RE.finditer(s):
        kind = re.sub(r"\d+$", "", m.lastgroup)
        txt = s[pos:m.start()].strip()
        if txt:
            toks.append(("LEAF", txt))
        toks.append((kind, m.group(0)))
        pos = m.end()
    txt = s[pos:].strip(" .")
    if txt:
        toks.append(("LEAF", txt))
    # merge LEAF fragments split by a stray token inside words? keep as-is
    return toks


# ----------------------------------------------------------------- grammar
COUNT_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}


def _group_count(tok_txt: str) -> int | None:
    m = re.search(r"\b(two|three|four|five|six|seven|\d+)\s+(?:things|conditions)\b", tok_txt)
    if not m:
        return None
    w = m.group(1)
    return int(w) if w.isdigit() else COUNT_WORDS.get(w)


class P:
    def __init__(self, toks, ctx, problems):
        self.t = toks
        self.i = 0
        self.ctx = ctx
        self.problems = problems

    def peek(self, k=0):
        j = self.i + k
        return self.t[j][0] if j < len(self.t) else None

    def take(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def skip_conn(self):
        kinds = []
        while self.peek() in ("COMMA", "AND", "OR", "ONTOP"):
            kinds.append(self.take()[0])
        return kinds

    def _group_stops(self, force: str) -> bool:
        """Return True if the next connector starts a clause outside a forced ALLOF/ANYOF group."""
        j = self.i
        kinds = []
        while j < len(self.t) and self.t[j][0] in ("COMMA", "AND", "OR", "ONTOP"):
            kinds.append(self.t[j][0])
            j += 1
        if j >= len(self.t):
            return True
        if not kinds:
            return False
        if "ONTOP" in kinds:
            return True
        if force == "all" and "OR" in kinds:
            return True
        if force == "any" and "AND" in kinds:
            return True
        return False

    def item(self):
        k = self.peek()
        if k is None:
            self.problems.append("unexpected end")
            return {"all": []}
        if k in ("COMMA", "AND", "ONTOP"):
            self.take()
            return self.item()
        if k == "NOT":
            self.take()
            return {"not": self.item()}
        if k == "TRUE":
            self.take()
            return {"all": []}
        if k == "FALSE":
            self.take()
            return {"any": []}
        if k == "EITHER":
            self.take()
            items = [self.item()]
            while True:
                if self.peek() == "OR":
                    self.take()
                    items.append(self.item())
                elif self.peek() == "COMMA" and self.peek(1) == "OR":
                    self.take(); self.take()
                    items.append(self.item())
                elif self.peek() == "COMMA" and self._or_before_and(self.i + 1):
                    self.take()
                    items.append(self.item())
                else:
                    break
            return {"any": items}
        if k == "BOTH":
            self.take()
            items = [self.item()]
            while len(items) < 2:
                if self.peek() == "AND":
                    self.take()
                    items.append(self.item())
                elif self.peek() == "COMMA" and self.peek(1) == "AND":
                    self.take(); self.take()
                    items.append(self.item())
                else:
                    break
            return {"all": items}
        if k in ("ALLOF", "ANYOF"):
            _, tok_txt = self.take()
            return self.seq(force="all" if k == "ALLOF" else "any", limit=_group_count(tok_txt))
        if k == "LEAF":
            return parse_leaf(self.take()[1], self.ctx, self.problems)
        self.take()
        self.problems.append(f"stray {k}")
        return self.item()

    def _or_before_and(self, j):
        while j < len(self.t):
            k = self.t[j][0]
            if k == "OR":
                return True
            if k in ("AND", "ONTOP", "EITHER", "BOTH", "ALLOF", "ANYOF", "NOT"):
                return False
            j += 1
        return False

    def seq(self, force=None, limit=None):
        items = [self.item()]
        conns = []
        while self.i < len(self.t):
            if limit is not None and len(items) >= limit:
                break
            if force is not None and self._group_stops(force):
                break
            c = self.skip_conn()
            if self.i >= len(self.t):
                break
            conns.append(c)
            items.append(self.item())
        if len(items) == 1 and force is None:
            return items[0]
        kinds = []
        for c in conns:
            if "OR" in c:
                kinds.append("OR")
            elif "AND" in c or "ONTOP" in c:
                kinds.append("AND")
            else:
                kinds.append(None)
        if force:
            return {force: items}
        has_or = "OR" in kinds
        has_and = "AND" in kinds
        if has_or and not has_and:
            return {"any": items}
        if not has_or:
            return {"all": items}
        # mixed: AND binds tighter; comma inherits the next explicit connector
        resolved = []
        for j, k in enumerate(kinds):
            if k is None:
                nxt = next((x for x in kinds[j:] if x), "AND")
                k = nxt
            resolved.append(k)
        groups, cur = [], [items[0]]
        for k, it in zip(resolved, items[1:]):
            if k == "OR":
                groups.append(cur)
                cur = [it]
            else:
                cur.append(it)
        groups.append(cur)
        self.problems.append("mixed and/or without grouping")
        return {"any": [g[0] if len(g) == 1 else {"all": g} for g in groups]}


# ----------------------------------------------------------------- leaves
VAL = r"(?:the number |the string )?(?:«q\d+»|-?\d+|true|false|null)"

CMP_PATTERNS = [
    ("is_missing", r"\b(?:is|are|was|were) missing _ornull|\bmissing _ornull"),
    ("contains_any", r"containsanyofic «l(\d+)»"),
    ("not_in", r"\b(?:is|are|was|were) not one of(?: these| the following| the values| these values)?\s*:?\s*«l(\d+)»|\b(?:is|are|was|were)? ?none of(?: these| the following| the values| these values)?\s*:?\s*«l(\d+)»"),
    ("in", r"\b(?:is|are|was|were)? ?one of(?: these| the following| the values| these values)?\s*:?\s*«l(\d+)»"),
    ("neq", r"\b(?:is|was|are) not equal to (" + VAL + r")|\b(?:is|was|are) something other than (" + VAL + r")|\bdoes not equal (" + VAL + r")|\b(?:is|was|are) not (" + VAL + r")(?=\s|$|[,.])(?!\s+_or)"),
    ("gte", r"\bat least (" + VAL + r")|(" + VAL + r") _or(?:more|greater|over|above)"),
    ("lte", r"\bno more than (" + VAL + r")|\bat most (" + VAL + r")|(" + VAL + r") _or(?:less|fewer|earlier)"),
    ("gt", r"\b(?:more|greater) than (" + VAL + r")"),
    ("lt", r"\b(?:less|fewer) than (" + VAL + r")"),
    ("gte_gap", r"(" + VAL + r")((?:\s+[^\s«]+){1,4}?)\s+_or(?:more|greater|over|above)"),
    ("lte_gap", r"(" + VAL + r")((?:\s+[^\s«]+){1,4}?)\s+_or(?:less|fewer|earlier)"),
    ("eq", r"\b(?:by|via|through|using|with|to|from|in|at|as) («q\d+»)"),
    ("eq", r"\b(?:is|are|was|were|equals|is equal to|is exactly|equal to|of exactly|of) (" + VAL + r")(?=\s|$|[,.])"),
]


def _find_comparators(s: str, ctx: Ctx):
    found = []
    taken = []
    for op, pat in CMP_PATTERNS:
        for m in re.finditer(pat, s):
            if any(not (m.end() <= a or m.start() >= b) for a, b in taken):
                continue
            grp = next((g for g in m.groups() if g is not None), None) if m.groups() else None
            between = ""
            real = op
            if op.endswith("_gap"):
                real = op[:-4]
                between = m.group(m.lastindex) if m.lastindex and m.lastindex >= 2 else ""
                grp = m.group(1)
            if op in ("in", "not_in", "contains_any"):
                val = ctx.lists[int(grp)]
            elif op == "is_missing":
                val = None
            else:
                val = _value(grp, ctx)
            found.append((m.start(), m.end(), real, val, between))
            taken.append((m.start(), m.end()))
    found.sort()
    return found


def _has(p, s):
    return re.search(p, s) is not None


def _types_in(s: str) -> set:
    t = set()
    if _has(r"outgoing payments?", s):
        t |= set(OUT4)
    if _has(r"\btransfer(?:s|red)?\b|\bsent (?:money )?to\b", s):
        t.add("TRANSFER")
    if _has(r"cash[- ]?outs?|cashed out|\bmfs\b", s):
        t.add("MFS_CASHOUT")
    if _has(r"card (?:payments?|transactions?|purchases?|charges?)|payments? (?:with|on|using) (?:the|this|that) card|charges? on (?:the|this|that) card|(?:the|this|that) card (?:was|has been) used|used (?:the|this|that) card", s):
        t.add("CARD_TXN")
    if _has(r"bill payments?|\bbills?\b|paid (?:a )?bills?", s):
        t.add("BILL_PAY")
    if _has(r"log[- ]?ins?\b|logged in|log in|sign[- ]?ins?|signed in", s):
        t.add("LOGIN")
    if _has(r"\bsim\b", s):
        t.add("SIM_SWAP")
    if _has(r"device changes?|changed (?:their |the |his |her )?devices?|moved (?:the account |their account |it )?(?:over )?to (?:a )?new device|switched (?:to a new )?devices?|device was changed|new device", s):
        t.add("DEVICE_CHANGE")
    if _has(r"password", s):
        t.add("PASSWORD_RESET")
    return t


def _key_in(s: str):
    if _has(r"\b(?:same|this|that|the) card\b|\bcard\b", s):
        return "card"
    if _has(r"\b(?:same|this|that|the) device\b", s):
        return "device"
    if _has(r"payee|recipient|receiving account|counterparty|beneficiary account", s):
        return "payee"
    if _has(r"\baccount\b", s):
        return "account"
    if _has(r"customer|\bthey\b|\btheir\b|\bperson\b", s):
        return "customer"
    return None


def _match_feature(s: str, window, incl, filt_amount, filt_new_payee=False):
    types = _types_in(s)
    since = _has(r"minutes? (?:ago|since|have passed|had passed|has passed|elapsed)|how (?:long|many minutes) (?:ago|since)|minutes? (?:after|from)|since (?:the|their|this|his|her) ", s)
    last = _has(r"\b(?:last|latest|most recent|previous|prior)\b", s) and _has(r"memo|note\b|\bmethod|how .* reset|\bway\b|(?:done|reset|made|carried out) (?:by|via|through|using|with)|new device|device (?:it|they|the account) (?:was )?moved to|device .* changed to|moved to", s) and not since
    distinct = _has(r"\bdifferent\b|\bdistinct\b|\bunique\b|\bseparate\b", s)
    mx = _has(r"\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|\bmax\b|\blargest single\b", s)
    is_count_phrase = _has(r"\btotal (?:number|count|times)\b|\bnumber of\b|\bhow many\b|\btimes\b", s)
    total = (not is_count_phrase) and _has(r"\btotal\b|\bsum\b|\bcombined\b|\baltogether\b|added up|\bin all\b|\bin total\b", s)
    if since:
        kind = "since"
    elif last:
        kind = "last"
    elif distinct:
        kind = "distinct"
    elif mx:
        kind = "max"
    elif total:
        kind = "sum"
    else:
        kind = "count"

    failed = _has(r"fail|unsuccessful|did ?n[o']t (?:succeed|work)|wrong password", s)
    success = (not failed) and _has(r"\bsuccessful(?:ly)?\b|\bsucceeded\b|\bworked\b", s)
    new_payee = filt_new_payee or _has(r"never (?:paid|sent)|new payees?|not paid before|first time", s)

    field = None
    if kind == "distinct":
        dm = re.search(
            r"(?:different|distinct|unique|separate)(?:\s+(?:values of|mfs|sending|login|customer|account))*\s+"
            r"(agents?|devices?|phones?|customers?|people|persons?|users?|accounts?|senders?|payers?)",
            s,
        )
        noun = dm.group(1) if dm else re.sub(r"\b(?:same|this|that|the)\s+(?:device|customer|account|card|payee)\b", " ", s)
        if _has(r"\bagents?\b", noun):
            field = "agent_id"
        elif _has(r"\bdevices?\b|\bphones?\b", noun):
            field = "device_id"
        elif _has(r"customers?|people|persons?|users?", noun):
            field = "customer.id"
        elif _has(r"accounts?|senders?|payers?", noun):
            field = "account_id"
    if kind == "last":
        if _has(r"memo|note\b", s):
            field = "memo"
        elif _has(r"method|how .* reset|\bway\b|password|reset", s):
            field = "method"
        else:
            field = "new_device_id"
        if field == "method":
            types = {"PASSWORD_RESET"}
        if field == "new_device_id":
            types = {"DEVICE_CHANGE"}
    if kind == "since" and "LOGIN" in types and len(types) > 1:
        types = {"LOGIN"}

    cands = []
    for name, sp in FEATURES.items():
        if sp["kind"] != kind:
            continue
        if types and set(sp["types"]) != types:
            continue
        if kind in ("count", "sum", "max", "distinct") and sp["window"] != window:
            continue
        if kind == "distinct" and field and sp["field"] != field:
            continue
        if kind == "last" and sp["field"] != field:
            continue
        fl = sp["flt"]
        fname = fl.__name__ if fl else None
        want = None
        if "LOGIN" in sp["types"] and len(sp["types"]) == 1:
            want = "_failed" if failed else "_succeeded" if success else None
        elif filt_amount == "big":
            want = "_amt_ge_10000"
        elif filt_amount == "small":
            want = "_amt_le_100"
        elif new_payee and kind == "sum":
            want = "_new_payee"
        if fname != want:
            continue
        cands.append(name)
    if not types and len(cands) > 1:
        return None, "no event type"
    if len(cands) > 1:
        key = _key_in(s)
        k2 = [c for c in cands if FEATURES[c]["key"] == key]
        if k2:
            cands = k2
    if len(cands) > 1 and incl is not None:
        k2 = [c for c in cands if FEATURES[c]["incl"] == incl]
        if k2:
            cands = k2
    if len(cands) > 1 and incl is None:
        k2 = [c for c in cands if not FEATURES[c]["incl"]]
        if len(k2) == 1:
            cands = k2
    if len(cands) == 1:
        return cands[0], None
    if not cands:
        return None, "no feature matches"
    return cands[0], "ambiguous feature " + ",".join(cands)


def _enum_from(s, table):
    for pat, val in table:
        if re.search(r"\b(?:" + pat + r")", s):
            return val
    return None


def _enum_list(s, table):
    out = []
    for m in re.finditer("|".join("(" + p + ")" for p, _ in table), s):
        idx = next(i for i, g in enumerate(m.groups()) if g is not None)
        v = table[idx][1]
        if v not in out:
            out.append(v)
    return out


def _enum_leaf(fact, s, table):
    """Leaf for a published enum said in plain words."""
    neg = _has(r"is not equal to|something other than|\bis not\b|isn'?t|does not|doesn'?t", s)
    m = re.search(r"\b(not one|none|one) of\b(.*)", s)
    if m:
        vals = _enum_list(m.group(2), table)
        return {"fact": fact, "op": "not_in" if m.group(1) in ("none", "not one") else "in", "value": vals}
    v = _enum_from(s, table)
    if v is None:
        return None
    return {"fact": fact, "op": "neq" if neg else "eq", "value": v}


def parse_leaf(text: str, ctx: Ctx, problems: list):
    raw = text
    s = _expand(text, ctx)
    s = re.sub(r"\s+", " ", s).strip(" ,.")

    # window
    window = None
    wm = re.search(r"(?:(?:in|during|over|within|across|from) )?(?:the )?(?:last |past |previous |preceding )?(\d+) minutes? (?:before|prior to|preceding|leading up to|up to)", s)
    if not wm:
        wm = re.search(r"(?:in|during|over|within) the (?:last|past|previous) (\d+) minutes?", s)
    if wm:
        window = int(wm.group(1))
        s = s[:wm.start()] + " «w» " + s[wm.end():]
    incl = None
    if _has(r"exclthisone|not counting (?:this|the current)|excluding (?:this|the current)|(?:this|the current) (?:one|transfer|payment|event|cash[- ]?out) (?:does not|doesn'?t) count|without counting", s):
        incl = False
    elif _has(r"inclthisone|including (?:this|the current)|counting (?:this|the current)|(?:this|the current) (?:one|transfer|payment|event|cash[- ]?out) (?:included|counts|also counts)|(?:this one )?included", s):
        incl = True

    # age band said in words (only when not quoted/listed/missing)
    if _has(r"\baged?\b|age band|age group|years old", s) and not _has(r"«[ql]\d+»|missing _ornull", s):
        lf = _enum_leaf("event.customer.age_band", s, AGES)
        if lf:
            return lf

    cmps = _find_comparators(s, ctx)
    filt_amount = None
    filt_new_payee = False
    if len(cmps) > 1:
        for c in list(cmps):
            pre = s[max(0, c[0] - 40):c[0]]
            if c[3] in (10000, 100) and _has(r"(?:\b(?:of|worth|each|amounting to|for|amounts?)|(?:whose|with(?: an?)?) amounts?(?: is| of)?)\s*$", pre + " "):
                if c[3] == 10000 and c[2] == "gte":
                    filt_amount = "big"
                elif c[3] == 100 and c[2] == "lte":
                    filt_amount = "small"
                else:
                    continue
                cmps = [x for x in cmps if x is not c]
                s = s[:c[0]] + " " + s[c[1]:]
                break
            if c[2] == "is_missing" and _has(r"first[_ ]seen|first paid", pre):
                filt_new_payee = True
                cmps = [x for x in cmps if x is not c]
                s = s[:c[0]] + " " + s[c[1]:]
                break
    op = val = None
    rest = s
    if cmps:
        st, en, op, val, between = cmps[-1]
        rest = s[:st] + " " + (between or "") + " " + s[en:]
        if len(cmps) > 1:
            problems.append(f"several comparators in leaf: {raw}")
    rest = re.sub(r"\s+", " ", rest).strip()

    fact = identify_fact(rest, s, op, val, window, incl, filt_amount, filt_new_payee, problems)
    if isinstance(fact, dict):
        return fact
    if fact is None:
        problems.append(f"unresolved leaf: {raw}")
        fact = UNKNOWN_PREFIX + re.sub(r"\W+", "_", rest)[:40]
    if op is None:
        # implicit boolean phrase
        neg = _implicit_negation(fact, s)
        if fact in BOOL_FACTS:
            return {"fact": fact, "op": "eq", "value": not neg}
        problems.append(f"no comparator in leaf: {raw}")
        return {"fact": fact, "op": "eq", "value": True}
    return {"fact": fact, "op": op, "value": val}


BOOL_FACTS = {"counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home", "event.success"}


def _implicit_negation(fact, s):
    if fact == "counterparty.is_new":
        return _has(r"(?:has|have|had) (?:already )?paid (?:this payee |them |it )?before|already paid|not (?:a )?new|known payee|isn'?t new", s)
    if fact == "txn.geo_is_home":
        return _has(r"\bnot\b|n't|outside|away from|other than|differs?|different", s)
    if fact == "counterparty.confirmed_fraud":
        return _has(r"\bnot\b|n't|never", s)
    if fact == "event.success":
        return _has(r"fail|unsuccessful|\bnot\b|n't", s)
    return False


def identify_fact(rest, full, op, val, window, incl, filt_amount, filt_new_payee, problems):
    s = rest
    # --- counterparty built-ins
    if _has(r"confirmed|fraudster", s):
        return "counterparty.confirmed_fraud"
    if _has(r"beneficiar|saved (?:this|the|that) payee|added (?:this|the|that) payee|(?:added|saved) (?:them|it) as a (?:payee|beneficiary)", s) and _has(r"minute", s):
        return "counterparty.mins_since_beneficiary_add"
    if _has(r"\bdays?\b", s) and _has(r"first (?:paid|sent|payment|paying)|first time .* paid|first started paying", s):
        return "counterparty.first_seen_days"
    if window is None and _has(r"never (?:paid|sent)|new payee|payee .* (?:is )?new\b|not paid before|first time (?:paying|sending)|(?:has|have|had) (?:already )?paid (?:this payee |them |it )?before|known payee|whether the payee is new", s) and not _has(r"\btotal\b|\bsum\b|\bminutes?\b", s):
        return "counterparty.is_new"
    if _has(r"percent|per cent|%|percentage", s):
        return "txn.amount_pct_of_monthly_avg"
    if _has(r"\bbalance\b|could still spend|available to spend|left to spend|can still spend", s):
        return "account.balance"
    if _has(r"\bhour\b|o'clock|time of day|clock", s):
        return "txn.hour"
    if _has(r"\bhome\b|usual (?:city|district|place|location)", s):
        geo_rel = _has(r"\bmade\b|\bfrom\b|\bsame\b|\bmatches\b|\bwhether\b|\bat home\b|\bin home\b", s)
        if isinstance(val, (str, list)) or (op == "is_missing" and not geo_rel) or (op is not None and not isinstance(val, bool) and not geo_rel):
            return "event.customer.home_geo"
        return "txn.geo_is_home"

    # --- features (window or history language)
    hist_words = _has(r"minutes? (?:ago|since)|\blast\b|\blatest\b|most recent|\bprevious\b|\bdifferent\b|\bdistinct\b|\bnumber of\b|how many|\btimes\b|\btotal\b|\bsum\b|\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|already|earlier|«w»|has (?:been )?(?:made|sent)|swapped|was swapped|reset|changed (?:their|the) device|moved .* device", s)
    if window is not None or hist_words:
        name, why = _match_feature(full if window is None else s, window, incl, filt_amount, filt_new_payee)
        if name:
            if why:
                problems.append(why)
            return name
        if window is not None or _has(r"minutes? (?:ago|since)|\bdifferent\b|\bnumber of\b|how many|\btimes\b", s):
            problems.append(f"feature not in table ({why}): {rest}")
            return None  # undefined feature -> missing

    # --- event fields
    if op is None and _has(r"\btype\b|kind of event|(?:it(?:'s| is)|this(?: event)? is|the event is) an? ", s) and not _has(r"\b(?:online|pos|in[- ]person|in[- ]store|npsb|beftn|rtgs|internal)\b", s):
        lf = _enum_leaf("event.type", full, TYPE_WORDS)
        if lf:
            return lf
    if _has(r"average monthly|monthly average|usual monthly", s):
        return "event.customer.avg_monthly_out"
    if _has(r"\bamount\b|\btaka\b|how much", s):
        return "event.amount"
    if _has(r"account (?:is|was) opened|account age|age of the account|account has been open|days since the account was opened|account (?:is|was) \S* ?days old|opened .* days", s):
        return "event.customer.account_age_days"
    if _has(r"last active|inactive|dormant|not been active|been active|last activity|since .* active", s):
        return "event.customer.last_active_days"
    if _has(r"memo|\bnote\b|reference text|message (?:on|with)|wrote", s):
        return "event.memo"
    if _has(r"merchant", s):
        if _has(r"country|based|located", s):
            return "event.merchant.country"
        if _has(r"categor|sells|kind|type", s):
            return "event.merchant.category"
        return "event.merchant.id"
    if _has(r"\bbill(?:er)?\b", s) and _has(r"categor|kind|type|what", s):
        return "event.biller_category"
    if _has(r"remittance|came from abroad|source country|country (?:it|the money|the remittance) came from|sent from", s) and _has(r"country|came from|from", s):
        return "event.source_country"
    if _has(r"salary|employer|who paid", s):
        return "event.source"
    if _has(r"\bagent\b", s):
        return "event.agent_id"
    if _has(r"beneficiar", s):
        if _has(r"\bbank\b", s):
            return "event.beneficiary.bank"
        if _has(r"\bname\b", s):
            return "event.beneficiary.name"
        return "event.beneficiary.account_id"
    if _has(r"payee|recipient|counterparty", s):
        if _has(r"\bbank\b", s):
            return "event.counterparty.bank"
        if _has(r"\bname\b|called", s):
            return "event.counterparty.name"
        if _has(r"first (?:seen|paid)", s):
            return "event.counterparty.first_seen"
        return "event.counterparty.account_id"
    if _has(r"\brail\b|sent (?:by|via|over|through|on)|\b(?:npsb|beftn|rtgs)\b|internal transfer", full):
        lf = _enum_leaf("event.rail", full, RAILS) if not isinstance(val, (str, list)) else None
        return lf or "event.rail"
    if _has(r"entry mode|\bonline\b|point[- ]of[- ]sale|\bpos\b|in[- ]person|in[- ]store|how the card was used", full):
        lf = _enum_leaf("event.entry_mode", full, ENTRY) if not isinstance(val, (str, list)) else None
        return lf or "event.entry_mode"
    if _has(r"segment|students?|salaried|business|elderly|expat|general customers?", full):
        lf = _enum_leaf("event.customer.segment", full, SEGMENTS) if not isinstance(val, (str, list)) else None
        return lf or "event.customer.segment"
    if _has(r"\baged?\b|age band|age group|years old", s):
        return "event.customer.age_band"
    if _has(r"\bref_?seq\b|referenced seq|sequence number|\bseq\b|verdict is about", s):
        return "event.ref_seq"
    if _has(r"\bverdict\b", s):
        lf = _enum_leaf("event.verdict", full, VERDICTS) if (op is None or not isinstance(val, (str, list))) else None
        return lf or "event.verdict"
    if _has(r"reset method|method|how the password was reset", s):
        return "event.method"
    if _has(r"\bcard\b", s):
        return "event.card_id"
    if _has(r"\bnew device\b|device after (?:the )?change", s):
        return "event.new_device_id"
    if _has(r"\bold device\b|device before (?:the )?change|previous device", s):
        return "event.old_device_id"
    if _has(r"\bdevice\b|\bphone\b", s):
        return "event.device_id"
    if _has(r"customer'?s? (?:id|identifier)|customer number", s) or (op is not None and isinstance(val, (str, list)) and _has(r"^(?:the )?customer$", s)):
        return "event.customer.id"
    if _has(r"account (?:id|number)|from account|source account|customer'?s? (?:own )?account", s):
        return "event.account_id"
    if _has(r"usual city|home (?:city|district)", s):
        return "event.customer.home_geo"
    if _has(r"\b(?:city|district|place|location|where|made (?:in|from)|geo)\b", s):
        return "event.geo"
    if _has(r"log[- ]?in (?:worked|succeeded|failed)|succe", s):
        return "event.success"
    if _has(r"\btype\b|kind of event|(?:it(?:'s| is)|this(?: event)? is|the event is) an? ", s) or (op in ("eq", "neq", "in", "not_in") and _has(r"^(?:the |this )?event$", s)):
        if op is None or not isinstance(val, (str, list)):
            lf = _enum_leaf("event.type", full, TYPE_WORDS)
            if lf:
                return lf
        return "event.type"
    return None


# ----------------------------------------------------------------- entry
def normalize(text: str) -> str:
    t = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"\s+", " ", t).strip()
    return t


def parse_rule(text: str):
    problems: list[str] = []
    ctx = Ctx()
    t = normalize(text)
    t = re.sub(r'"([^"]*)"', lambda m: _store(ctx.quotes, m.group(1), "q"), t)
    s = t.lower()
    decision, reason, freeze, stop, cond_text = _extract_outcome(s)
    if decision is None:
        problems.append("no decision")
    if reason is None:
        problems.append("no reason")
    if stop is None:
        problems.append("no stop/continue")
    cs = _protect(" " + cond_text + " ", ctx).strip()
    toks = _tokenize(cs)
    if not toks:
        problems.append("empty condition")
        when = {"all": []}
    else:
        p = P(toks, ctx, problems)
        when = p.seq()
        if p.i < len(toks):
            problems.append("trailing tokens")
    compiled = {
        "when": when,
        "then": {"decision": decision or "APPROVE", "reason": reason or "NONE",
                 "freeze": bool(freeze and decision == "DECLINE")},
        "stop": bool(stop),
    }
    confident = not problems
    return compiled, confident, problems
