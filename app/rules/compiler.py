"""Ruleset compiler: deterministic parser first, LLM only as an optional fallback.

RULE_MODE:
  parser  - never call an API (fully offline)
  hybrid  - (default) parser; LLM only for texts the parser is unsure about, if a key exists
"""
from __future__ import annotations

import asyncio
import hashlib
import logging

from app.rules import llm
from app.rules.evaluator import collect_facts
from app.rules.parser import parse_rule

log = logging.getLogger("nightwatch.compiler")
_cache: dict[str, dict] = {}


class CompileError(Exception):
    pass


async def compile_text(text: str) -> dict:
    key = hashlib.sha256(text.encode()).hexdigest()
    if key in _cache:
        return _cache[key]
    compiled, confident, problems = parse_rule(text)
    source = "parser"
    if not confident:
        log.warning("parser unsure (%s): %s", problems, text)
        if llm.available():
            alt = await llm.compile_with_llm(text)
            if alt is not None:
                compiled, source = alt, "llm"
    compiled = dict(compiled, source=source)
    _cache[key] = compiled
    return compiled


async def compile_ruleset(rs: dict) -> dict:
    if not isinstance(rs, dict) or not isinstance(rs.get("rules"), list):
        raise CompileError("bad ruleset")
    default = rs.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    rules = [r for r in rs["rules"] if isinstance(r, dict)]
    enabled = [r for r in rules if r.get("enabled", True)]
    try:
        compiled = await asyncio.wait_for(
            asyncio.gather(*(compile_text(r.get("text", "")) for r in enabled)), timeout=7.0)
    except asyncio.TimeoutError as e:
        raise CompileError("timeout") from e
    out = []
    for r, c in zip(enabled, compiled):
        out.append({"id": r["id"], "priority": r.get("priority", 0), **c})
    out.sort(key=lambda r: (r["priority"], r["id"]))
    facts: list[str] = []
    for r in out:
        collect_facts(r["when"], facts)
    return {"version": rs.get("version"), "default": default, "rules": out, "facts": facts}


def default_only(rs: dict | None) -> dict:
    default = (rs or {}).get("default") or {"decision": "APPROVE", "reason": "NONE"}
    return {"version": None, "default": default, "rules": [], "facts": []}
