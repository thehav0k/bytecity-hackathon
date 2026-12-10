import json, sys
sys.path.insert(0, ".")
from app.rules.parser import parse_rule
night = json.load(open("tests/fixtures/night0.json"))
texts = []
for d in night["deliveries"]:
    ev = d["event"]
    rs = ev.get("rules") or (ev.get("config") or {}).get("rules")
    if rs:
        texts += [(r["id"], r["text"]) for r in rs["rules"]]
for rid, t in texts:
    c, ok, probs = parse_rule(t)
    print(rid, ok, probs); print(json.dumps(c))
