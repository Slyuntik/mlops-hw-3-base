import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from psycopg.types.json import Jsonb

from common import Account, Create, Draft, Empty, Service, Status, Ticket, TicketId, connect, identity, one

app = FastAPI()
state = json.loads(Path("data/service_state.json").read_text())


@app.get("/health")
async def health():
    async with await connect() as db:
        return await one(db, "SELECT 1 AS ok")


@app.post("/get_account")
def account(args: Empty, user=Depends(identity)) -> Account:
    return Account(**next(a for a in state["accounts"] if a["tenant_id"] == user["tenant_id"]))


@app.post("/get_service_status")
def status(args: Service, user=Depends(identity)) -> Status:
    region = account(Empty(), user).region
    for row in state["service_statuses"]:
        if row["service_id"] == args.service_id and row["region"] == region:
            return Status(**row)
    raise HTTPException(404)


@app.post("/get_ticket")
async def read(args: TicketId, user=Depends(identity)) -> Ticket:
    async with await connect() as db:
        row = await one(db, "SELECT body FROM tickets WHERE space=%s AND id=%s",
                        user["space"], args.ticket_id)
    body = row["body"] if row else next((t for t in state["tickets"] if t["ticket_id"] == args.ticket_id), None)
    if not body or body["tenant_id"] != user["tenant_id"] or (
            user["role"] != "operator" and body["user_id"] != user["user_id"]):
        raise HTTPException(403)
    return Ticket(**body)


@app.post("/create_ticket", response_model=Ticket)
async def create(args: Create, user=Depends(identity), x_admin: str = Header(""),
                 x_drop: bool = Header(False)):
    if x_admin != os.environ["ADMIN"]:
        raise HTTPException(403)
    async with await connect() as db:
        proposal = await one(db, "SELECT body FROM proposals WHERE id=%s AND owner=%s AND active",
                             args.proposal, user["owner"])
        if not proposal:
            raise HTTPException(409)
        ticket = Ticket(**Draft(**proposal["body"]).model_dump(), user_id=user["user_id"],
                        tenant_id=user["tenant_id"], status="open", ticket_id="T" + args.proposal.hex.upper())
        inserted = await one(db, """INSERT INTO tickets VALUES (%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING id""", user["space"], ticket.ticket_id, Jsonb(ticket.model_dump()))
    if inserted and x_drop and user["space"] != "live":
        return StreamingResponse(iter(()), headers={"Content-Length": "1"})
    return await read(TicketId(ticket_id=ticket.ticket_id), user)
