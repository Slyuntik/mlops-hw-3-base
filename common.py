import json
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import Header, HTTPException
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

cfg = json.loads(Path("config.json").read_text())
model_url = os.environ["MODEL_URL"]
identities = json.loads(Path("data/service_state.json").read_text())["identities"]


async def connect():
    return await psycopg.AsyncConnection.connect(os.environ["DB"], autocommit=True, row_factory=dict_row)


async def one(db, sql, *params):
    return await (await db.execute(sql, params)).fetchone()


def identity(authorization: str = Header(), x_space: UUID | None = Header(None),
             x_admin: str = Header("")):
    if x_space and x_admin != os.environ["ADMIN"]:
        raise HTTPException(403)
    for user in identities:
        if authorization == "Bearer " + os.environ[user["user_id"].upper()]:
            space = str(x_space or "live")
            return dict(**user, space=space, owner=space + "/" + user["user_id"])
    raise HTTPException(401)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Empty(Strict):
    pass


class Query(Strict):
    query: str = Field(min_length=1, max_length=800)


class Service(Strict):
    service_id: Literal["auth", "upload", "search"]


class TicketId(Strict):
    ticket_id: str = Field(pattern=r"^T[0-9A-F]{1,32}$")


class Draft(Service):
    subject: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=800)
    priority: Literal["P1", "P2", "P3"]


class Create(Strict):
    proposal: UUID


class Ticket(Draft, TicketId):
    user_id: str
    tenant_id: str
    status: str


class Account(Strict):
    tenant_id: str
    name: str
    region: str
    plan: str
    storage_used_gib: int
    storage_limit_gib: int


class Status(Service):
    region: str
    incident_id: str | None
    status: str
    description: str


class Hit(Strict):
    id: str
    version: int
    chunk: int
    score: float
    kind: str
    body: str


contracts = {"get_account": (Empty, Account), "get_ticket": (TicketId, Ticket),
             "get_service_status": (Service, Status), "create_ticket": (Create, Ticket),
             "search_knowledge": (Query, list[Hit])}
