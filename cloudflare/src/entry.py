"""Cloudflare Python Worker + SQLite Durable Object entrypoint for Night Watch."""
from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import urlparse

from workers import DurableObject, Response, WorkerEntrypoint

import app.session as session_mod
from app.session import Session
from app.validate import validate_accounts, validate_shape

_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "groq_api_key",
    "RULE_MODE",
    "RULE_MODEL",
    "GROQ_MODEL",
    "RULE_LLM_TIMEOUT",
    "GROQ_TIMEOUT",
    "REASON_MODE",
    "DECISION_MODE",
)


def _json_resp(status: int, body: dict) -> Response:
    return Response(
        json.dumps(body, ensure_ascii=False),
        status=status,
        headers={"content-type": "application/json"},
    )


def _sync_env(env) -> None:
    """Expose Worker vars/secrets to os.environ without logging any values."""
    for key in _ENV_KEYS:
        val = getattr(env, key, None)
        if isinstance(val, str) and val:
            os.environ[key] = val
    session_mod.REASON_MODE = os.getenv("REASON_MODE", "all")
    session_mod.DECISION_MODE = os.getenv("DECISION_MODE", "severity")


class NightWatchSession(DurableObject):
    """Per-session coordinator backed by Durable Object SQLite storage."""

    def __init__(self, ctx, env):
        self.ctx = ctx
        self.env = env
        _sync_env(env)
        self.ctx.storage.sql.exec(
            "CREATE TABLE IF NOT EXISTS session_meta "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), json TEXT NOT NULL)"
        )
        self.ctx.storage.sql.exec(
            "CREATE TABLE IF NOT EXISTS session_log "
            "(seq INTEGER PRIMARY KEY, event_json TEXT NOT NULL, "
            "status INTEGER NOT NULL, body_json TEXT NOT NULL, fp TEXT NOT NULL)"
        )
        self.session: Session | None = None
        self.start_lock = asyncio.Lock()
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        meta_rows = self.ctx.storage.sql.exec(
            "SELECT json FROM session_meta WHERE id = 1"
        ).toArray()
        if not meta_rows:
            return
        meta = json.loads(meta_rows[0]["json"])
        rows = self.ctx.storage.sql.exec(
            "SELECT seq, event_json, status, body_json, fp FROM session_log ORDER BY seq ASC"
        ).toArray()
        log_rows = [
            (
                int(r["seq"]),
                json.loads(r["event_json"]),
                int(r["status"]),
                json.loads(r["body_json"]),
                r["fp"],
            )
            for r in rows
        ]
        self.session = Session.restore(
            meta, log_rows, on_commit=self._on_commit, on_gap=self._on_gap
        )

    def _on_gap(self, sess: Session) -> None:
        self.ctx.storage.sql.exec(
            "INSERT OR REPLACE INTO session_meta (id, json) VALUES (1, ?)",
            json.dumps(sess.snapshot(), ensure_ascii=False),
        )

    def _on_commit(self, sess: Session, seq: int, ev: dict, st: int, body: dict, fp: str) -> None:
        self.ctx.storage.sql.exec(
            "INSERT OR REPLACE INTO session_log (seq, event_json, status, body_json, fp) "
            "VALUES (?, ?, ?, ?, ?)",
            seq,
            json.dumps(ev, ensure_ascii=False),
            st,
            json.dumps(body, ensure_ascii=False),
            fp,
        )
        self._on_gap(sess)

    async def fetch(self, request):
        _sync_env(self.env)
        try:
            ev = json.loads(await request.text())
        except (ValueError, UnicodeDecodeError):
            return _json_resp(400, {"error": "MALFORMED_JSON"})

        self._ensure_loaded()
        if ev["type"] == "SESSION_START" and self.session is None:
            async with self.start_lock:
                if self.session is None:
                    sess = Session(ev, on_commit=self._on_commit, on_gap=self._on_gap)
                    st, body = await sess.start(ev)
                    self.session = sess
                    return _json_resp(st, body)
        if self.session is None and self.start_lock.locked():
            async with self.start_lock:
                pass
        if self.session is None:
            return _json_resp(400, {"error": "UNKNOWN_SESSION"})
        code = validate_accounts(ev, self.session.accounts)
        if code:
            return _json_resp(400, {"error": code})
        st, body = await self.session.handle(ev)
        return _json_resp(st, body)


class Default(WorkerEntrypoint):
    """Stateless edge router: /health directly, /decide -> per-session Durable Object."""

    async def fetch(self, request):
        path = urlparse(request.url).path
        method = str(request.method)
        if path == "/health" and method == "GET":
            return _json_resp(200, {"status": "ok"})
        if path != "/decide" or method != "POST":
            return _json_resp(404, {"error": "NOT_FOUND"})

        raw = await request.text()
        try:
            ev = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return _json_resp(400, {"error": "MALFORMED_JSON"})
        if not isinstance(ev, dict):
            return _json_resp(400, {"error": "MALFORMED_JSON"})
        code = validate_shape(ev)
        if code:
            return _json_resp(400, {"error": code})

        sid = ev["session_id"]
        do_id = self.env.NIGHTWATCH_SESSION.idFromName(sid)
        stub = self.env.NIGHTWATCH_SESSION.get(do_id)
        return await stub.fetch(
            "https://do/decide",
            method="POST",
            headers={"content-type": "application/json"},
            body=raw,
        )
