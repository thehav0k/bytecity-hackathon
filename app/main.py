"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

load_dotenv()

from app.session import Session  # noqa: E402
from app.validate import validate_accounts, validate_shape  # noqa: E402

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("nightwatch")

SESSIONS: dict[str, Session] = {}
_START_LOCKS: dict[str, asyncio.Lock] = {}
SESSION_TTL = float(os.getenv("SESSION_TTL_S", str(6 * 3600)))


async def _janitor():
    while True:
        await asyncio.sleep(600)
        now = time.monotonic()
        for sid in [k for k, s in SESSIONS.items() if now - s.last_activity > SESSION_TTL]:
            SESSIONS.pop(sid, None)
            _START_LOCKS.pop(sid, None)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_janitor())
    yield
    task.cancel()


app = FastAPI(title="Night Watch", lifespan=lifespan)


def reply(status: int, body: dict) -> JSONResponse:
    return JSONResponse(body, status_code=status)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return reply(400, {"error": "MALFORMED_JSON"})
    if not isinstance(ev, dict):
        return reply(400, {"error": "MALFORMED_JSON"})
    code = validate_shape(ev)
    if code:
        return reply(400, {"error": code})

    sid = ev["session_id"]
    sess = SESSIONS.get(sid)
    if ev["type"] == "SESSION_START" and sess is None:
        lock = _START_LOCKS.setdefault(sid, asyncio.Lock())
        async with lock:
            sess = SESSIONS.get(sid)
            if sess is None:
                sess = Session(ev)
                st, body = await sess.start(ev)
                SESSIONS[sid] = sess
                return reply(st, body)
    if sess is None and sid in _START_LOCKS:
        async with _START_LOCKS[sid]:
            sess = SESSIONS.get(sid)
    if sess is None:
        return reply(400, {"error": "UNKNOWN_SESSION"})
    code = validate_accounts(ev, sess.accounts)
    if code:
        return reply(400, {"error": code})
    st, body = await sess.handle(ev)
    return reply(st, body)
