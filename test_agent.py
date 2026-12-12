import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import engine
import rag
from agent import Message, chat
from bench import headers
from common import cfg, connect, identity, one

pytestmark = pytest.mark.asyncio
vector = json.dumps([1] + [0] * 383)


@pytest.fixture
def user(monkeypatch):
    monkeypatch.setattr(rag, "embed", AsyncMock(side_effect=lambda texts: [vector] * len(texts)))
    return dict(user_id="alice", tenant_id="aurora", role="user", space=str(uuid4()), owner=str(uuid4()) + "/alice")


async def test_documents(user):
    async with await connect() as db, db.transaction(force_rollback=True):
        doc = dict(document_id=str(uuid4()), title="Регламент", text="старый", scope="operator",
                   tenant_id="aurora", source_kind="manual", status="current", version=1)
        await db.execute("DELETE FROM docs")
        await rag.replace(db, [doc])
        await rag.replace(db, [dict(doc, version=2, text="новый")])
        await rag.replace(db, [dict(doc, version=2, text="новый")])
        assert not await rag.search(db, user, vector, "тест")
        assert not await rag.search(db, dict(user, tenant_id="other", role="operator"), vector, "тест")
        hits = await rag.search(db, dict(user, role="operator"), vector, "тест")
        assert len(hits) == 1 and hits[0]["version"] == 2 and "новый" in hits[0]["body"]


async def test_memory(user):
    async with await connect() as db, db.transaction(force_rollback=True):
        owner = user["owner"]
        for value in ("Linux", "Windows"):
            await rag.remember(db, owner, "os", value)
            assert (await rag.recall(db, owner, vector))[0]["value"] == value
        assert not await rag.recall(db, "other", vector)
        await rag.remember(db, owner, "os", None)
        assert not await rag.recall(db, owner, vector)
        assert (await one(db, "SELECT version FROM embeddings WHERE owner=%s", owner))["version"] == 2


async def test_contract(user):
    runner = engine.Agent(None, user, "s", {"tools": []})
    for name, args in [("sql", {}), ("create_ticket", {}), ("get_account", {"tenant_id": "other"}),
                       ("get_service_status", {"service_id": "bad"}), ("get_ticket", {"ticket_id": "url"})]:
        with pytest.raises(ValueError):
            await runner.tool(name, args)
    with pytest.raises(ValidationError):
        Message(session="s", key="x", proposal=uuid4(), text="да")
    with pytest.raises(HTTPException):
        identity("Bearer wrong", None, "")


async def test_permissions(user):
    async with httpx.AsyncClient(base_url="http://domain:8000") as client:
        for actor, ticket, status in [("alice", "T101", 403), ("olga", "T101", 200), ("olga", "T200", 403)]:
            response = await client.post("/get_ticket", headers=headers(user["space"], actor),
                                         json={"ticket_id": ticket})
            assert response.status_code == status


async def send(user, key, text=None, proposal=None, drop=False):
    request = AsyncMock()
    request.is_disconnected.return_value = False
    msg = Message(session="test", text=text, proposal=proposal, key=key)
    response = await chat(msg, request, user, drop)
    return [json.loads(line[6:]) async for line in response.body_iterator]


async def test_action(user):
    user["owner"] = user["space"] + "/alice"
    first = await send(user, "a", "Подготовь обращение: поиск сломан")
    old = first[1]["text"].split()[1]
    second = await send(user, "b", "Измени текст: не находится файл")
    current = second[1]["text"].split()[1]
    assert "недействительно" in (await send(user, "c", proposal=old))[1]["text"]
    assert "недействительно" in (await send(dict(user, owner=user["space"] + "/anton", user_id="anton"), "d", proposal=current))[1]["text"]
    async with await connect() as db:
        assert not await one(db, "SELECT id FROM tickets WHERE space=%s", user["space"])
        result = await send(user, "e", proposal=current, drop=True)
        assert result == await send(user, "e", proposal=current)
        assert result[1] == (await send(user, "f", proposal=current))[1]
        assert (await one(db, "SELECT count(*) n FROM tickets WHERE space=%s", user["space"]))["n"] == 1
        with pytest.raises(HTTPException) as exc:
            await send(user, "e", "да")
        assert exc.value.status_code == 409


@pytest.mark.parametrize("failure", [429, 503, "timeout", "partial"])
async def test_provider(monkeypatch, failure):
    def respond(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout")
        if failure == "partial":
            return httpx.Response(200, json=dict(text="часть", inputs=5, outputs=1, finish=None))
        return httpx.Response(failure)
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    log = {"llm": []}
    with pytest.raises(httpx.HTTPError):
        async for _ in engine.generate([], log):
            pass
    assert len(log["llm"]) == (1 if failure == "partial" else 2)


async def test_failures(user, monkeypatch):
    monkeypatch.setattr(rag, "search", AsyncMock(side_effect=ConnectionError()))
    result = await send(user, "vector", "Как вернуть файл?")
    assert result[-1]["state"] == "error"
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.ConnectError("offline")))
    result = await send(user, "http", "Покажи T100")
    assert result[-1]["state"] == "error"


async def test_disconnect(user):
    msg = Message(session="test", key="x", text="Как восстановить документ?")
    response = await chat(msg, AsyncMock(), user, False)
    rid = json.loads((await anext(response.body_iterator))[6:])["id"]
    with pytest.raises(HTTPException) as exc:
        await send(user, "other", "Что делать?")
    assert exc.value.status_code == 409
    await response.body_iterator.aclose()
    async with await connect() as db:
        row = await one(db, "SELECT state,trace FROM requests WHERE id=%s", rid)
        assert row["state"] == "cancelled" and row["trace"]["first_ms"] is None


async def test_limit(user, monkeypatch, tmp_path):
    monkeypatch.setitem(cfg, "max_tools", 0)
    result = await send(user, "limit", "Покажи T100")
    async with await connect() as db:
        row = await one(db, "SELECT state,trace FROM requests WHERE id=%s", result[0]["id"])
        assert row["state"] == "error" and row["trace"]["error"] == "tool limit"
        with (tmp_path / "limit.json").open("w") as out:
            json.dump(row, out, ensure_ascii=False, indent=2)


async def test_recovery(monkeypatch):
    responses = iter([httpx.Response(429), httpx.Response(200, json=dict(
        text="ответ", inputs=5, outputs=1, finish="stop"))])
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: next(responses))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport))
    log = {"llm": []}
    assert [part async for part in engine.generate([], log)] == ["ответ"]
    assert [call["state"] for call in log["llm"]] == [429, "stop"]


async def test_access_without_confirmation(user):
    async with httpx.AsyncClient(base_url="http://domain:8000") as client:
        auth = headers(user["space"], "alice")
        auth.pop("x-admin")
        auth.pop("x-space")
        response = await client.post("/create_ticket", headers=auth, json=dict(proposal=str(uuid4())))
        assert response.status_code == 403
    result = await send(user, "yes", "Подготовь заявку: сбой поиска")
    assert result[1]["text"].startswith("Черновик")
    assert all(name != "create_ticket" for name, args in engine.plan("да"))


async def test_changed_limits():
    from common import Hit
    doc = Hit(id="policy", version=8, chunk=0, kind="manual", score=1,
              body="Размер файла: Team — 2000 МиБ")
    assert "не превышает" in engine.check_size("1 ГиБ", [doc], "Team")
    assert "2048 МиБ превышает" in engine.check_size("2 ГиБ", [doc], "Team")
