import asyncio
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

import anyio
import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

import rag
from common import Strict, cfg, connect, identity, model_url, one
from engine import Agent, elapsed

app = FastAPI()
slots = asyncio.Semaphore(cfg["parallel"])
version = os.getenv("CONFIG", "baseline")
code = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(Path(".").glob("*.py"))
                               if p.stem in ("agent", "common", "engine", "domain", "rag", "model"))
                      + Path("config.json").read_bytes() + Path("schema.sql").read_bytes()).hexdigest()[:16]


class Message(Strict):
    session: str = Field(min_length=1, max_length=80)
    key: str = Field(min_length=1, max_length=100)
    text: str | None = Field(None, min_length=1, max_length=800)
    proposal: UUID | None = None

    @model_validator(mode="after")
    def exclusive(self):
        if bool(self.text) == bool(self.proposal):
            raise ValueError("text xor proposal")
        return self


class Memory(Strict):
    name: str = Field(min_length=1, max_length=60)
    value: str | None = Field(None, min_length=1, max_length=200)


@app.get("/health")
async def health():
    async with await connect() as db, httpx.AsyncClient(timeout=3) as client:
        status = await one(db, "SELECT count(*) AS chunks FROM docs")
        (await client.get("http://domain:8000/health")).raise_for_status()
        try:
            model = (await client.get(model_url)).json()
        except httpx.HTTPError:
            model = None
        return dict(**status, domain=True, llm=model, config=version, code=code)


@app.put("/memory")
async def memory(item: Memory, user=Depends(identity)):
    async with await connect() as db, db.transaction():
        number = await rag.remember(db, user["owner"], item.name, item.value)
        await db.execute("""INSERT INTO requests(id,owner,state) VALUES (%s,%s,'memory')""",
                         (uuid4(), user["owner"]))
        return dict(name=item.name, version=number, deleted=item.value is None)


@app.get("/traces")
async def traces(user=Depends(identity)):
    async with await connect() as db:
        return await (await db.execute("""SELECT id,session,started,state,trace->'ms' AS ms FROM requests
            WHERE owner=%s AND state!='memory' ORDER BY started DESC LIMIT 50""", (user["owner"],))).fetchall()


@app.get("/traces/{rid}")
async def trace(rid: UUID, user=Depends(identity)):
    async with await connect() as db:
        row = await one(db, "SELECT state,payload,answer,trace FROM requests WHERE owner=%s AND id=%s",
                        user["owner"], rid)
        if not row:
            raise HTTPException(404)
        return row


def event(kind, value):
    return "data: " + json.dumps({kind: value}, ensure_ascii=False) + "\n\n"


@app.post("/chat")
async def chat(msg: Message, request: Request, user=Depends(identity), x_drop: bool = Header(False)):
    start = perf_counter()
    db = await connect()
    owner = user["owner"]
    payload = msg.model_dump(mode="json")
    rid = str(uuid4())
    try:
        lock = await one(db, "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok", owner + "/" + msg.session)
        if not lock["ok"]:
            raise HTTPException(409, "dialog busy")
        old = await one(db, """INSERT INTO requests(id,owner,session,key,payload,state)
            VALUES (%s,%s,%s,%s,%s,'running') ON CONFLICT(owner,key) DO NOTHING RETURNING id""",
            rid, owner, msg.session, msg.key, Jsonb(payload))
        if not old:
            row = await one(db, "SELECT * FROM requests WHERE owner=%s AND key=%s", owner, msg.key)
            if row["payload"] != payload:
                raise HTTPException(409, "key reused")
            rid = str(row["id"])
            if row["state"] == "done":
                await db.close()
                return StreamingResponse(iter([event("id", rid), event("text", row["answer"]),
                                               event("state", "done")]), media_type="text/event-stream")
            await db.execute("UPDATE requests SET state='running' WHERE id=%s", (rid,))
    except BaseException:
        await db.close()
        raise

    async def stream():
        log = dict(id=rid, config=version, code=code, index=rag.index, scope=[user["tenant_id"], user["role"]],
                   tools=[], llm=[], first_ms=None)
        state = "cancelled"
        answer = ""
        try:
            yield event("id", rid)
            async with asyncio.timeout(cfg["timeout"] - elapsed(start) / 1000), slots:
                async for part in Agent(db, user, msg.session, log, x_drop).run(msg):
                    if await request.is_disconnected():
                        return
                    if part.strip() and log["first_ms"] is None:
                        log["first_ms"] = elapsed(start)
                    answer += part
                    yield event("text", part)
                state = "done" if answer.strip() else "error"
        except Exception as exc:
            state = "error"
            log["error"] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        finally:
            with anyio.CancelScope(shield=True):
                log["ms"] = elapsed(start)
                try:
                    await db.execute("UPDATE requests SET state=%s,answer=%s,trace=%s WHERE id=%s",
                                     (state, answer, Jsonb(log), rid))
                finally:
                    await db.close()
        yield event("state", state)

    return StreamingResponse(stream(), media_type="text/event-stream")
