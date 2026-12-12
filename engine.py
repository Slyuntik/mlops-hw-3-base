import asyncio
import json
import os
import re
from time import perf_counter
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

import rag
from common import Draft, cfg, contracts, model_url, one


def elapsed(start):
    return round((perf_counter() - start) * 1000, 2)


def service(text):
    if re.search("вход|авториз|auth|логин", text):
        return "auth"
    if re.search("поиск|search|найт|наход", text):
        return "search"
    return "upload"


def check_size(text, documents, plan):
    size = re.search(r"(?<![\d.,])(\d+)\s*(МиБ|ГиБ)\b", text, re.I)
    if not size or not plan:
        return None
    for hit in documents:
        limit = re.search(rf"\b{re.escape(plan)}\s*—\s*(\d+) МиБ", hit.body, re.I)
        if limit and "размер" in hit.body.lower():
            amount = int(size[1]) * (1024 if size[2].lower() == "гиб" else 1)
            verdict = "превышает" if amount > int(limit[1]) else "не превышает"
            return f"{amount} МиБ {verdict} лимит {plan} в {limit[1]} МиБ. [{hit.id} v{hit.version}]"


def plan(text):
    q = text.lower()
    ticket = re.search(r"\bt[0-9a-f]{1,32}\b", q)
    if ticket:
        return [("get_ticket", {"ticket_id": ticket.group().upper()})]
    if re.search(r"note-\d+", q):
        return [("search_knowledge", {"query": text})]
    if re.search(r"(подготов|состав|созда|оформ|отправ|завед).{0,30}(обращени|заявк|тикет)|измен[иь].{0,12}текст", q):
        return [("draft", {})]
    if re.search("сохранённ|запомн|личную заметку|вспомни|просил|предпочита", q):
        return []
    if re.search("сбой|авари|инцидент|массов|работает ли|вообще работает|вход.*работает|загруз.*работает|поиск.*работает|статус сервис|проблем.{0,12}с загруз|сейчас.{0,18}(вход|загруз|поиск)|доступен ли вход", q):
        return [("get_account", {}), ("get_service_status", {"service_id": service(q)})]
    calls = []
    if re.search(r"наш|у нас|\bмо[еёий]|текущ|фактич|проверь|организаци|не мо[жг].*загруз|осталось", q):
        calls.append(("get_account", {}))
    if not calls or not re.search("тариф|подписк|занято|свободно", q) or re.search(
            "sso|saml|поддерж|доступ|разреш|загруз|файл|лимит|ссылк|корзин|можно", q):
        calls.append(("search_knowledge", {"query": text}))
    return calls


async def generate(messages, trace):
    for attempt in range(cfg["max_calls"]):
        start = perf_counter()
        call = dict(model=cfg["model"], prompt=cfg["prompt_version"], temperature=cfg["temperature"],
                    max_tokens=cfg["max_tokens"], retry=attempt, first_ms=None, inputs=None,
                    outputs=None, cost=None, reason="local MLX", state="cancelled")
        trace["llm"].append(call)
        try:
            async with httpx.AsyncClient(timeout=cfg["model_timeout"]) as client:
                async with client.stream("POST", model_url + "/generate", json=messages) as response:
                    response.raise_for_status()
                    finished = False
                    async for line in response.aiter_lines():
                        part = json.loads(line)
                        call.update(inputs=part["inputs"], outputs=part["outputs"])
                        if part["text"]:
                            if call["first_ms"] is None:
                                call["first_ms"] = elapsed(start)
                            yield part["text"]
                        if part["finish"]:
                            finished = part["finish"]
                    if not finished:
                        raise httpx.ReadError("incomplete")
                    call["state"] = finished
                    return
        except httpx.HTTPError as error:
            status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else 0
            call["state"] = status or type(error).__name__
            if call["first_ms"] is not None or (status and status < 500 and status != 429) or attempt + 1 == cfg["max_calls"]:
                raise
            await asyncio.sleep(0.1)
        finally:
            call["ms"] = elapsed(start)


class Agent:
    def __init__(self, db, user, session, trace, drop=False):
        self.db = db
        self.user = user
        self.session = session
        self.trace = trace
        self.headers = {"authorization": "Bearer " + os.environ[user["user_id"].upper()],
                        "x-admin": os.environ["ADMIN"]}
        if user["space"] != "live":
            self.headers.update({"x-space": user["space"], "x-drop": str(drop)})

    async def tool(self, name, args, vector=None, confirmed=None):
        if name not in contracts or (name == "create_ticket" and not confirmed):
            raise ValueError("tool denied")
        schema, output = contracts[name]
        args = schema.model_validate(args).model_dump(mode="json")
        if name == "create_ticket" and args["proposal"] != str(confirmed):
            raise ValueError("proposal mismatch")
        events = self.trace["tools"]
        for retry in range(2):
            if len(events) >= cfg["max_tools"] or sum(e["name"] == name for e in events) >= 2:
                raise RuntimeError("tool limit")
            start = perf_counter()
            event = dict(name=name, args=args, retry=retry, state="error")
            events.append(event)
            try:
                if name == "search_knowledge":
                    result = await rag.search(self.db, self.user, vector, args["query"])
                else:
                    async with httpx.AsyncClient(timeout=cfg["http_timeout"]) as client:
                        response = await client.post("http://domain:8000/" + name, json=args, headers=self.headers)
                        if response.status_code in (403, 404, 409):
                            event["state"] = response.status_code
                            return None
                        response.raise_for_status()
                        result = response.json()
                checked = TypeAdapter(output).validate_python(result)
                event["state"] = "ok"
                if name == "search_knowledge":
                    event["hits"] = [{k: v for k, v in hit.items() if k != "body"} for hit in result]
                else:
                    event["result"] = result
                return checked
            except httpx.HTTPError as error:
                event["state"] = type(error).__name__
                if retry:
                    raise
            finally:
                event["ms"] = elapsed(start)

    async def run(self, msg):
        owner = self.user["owner"]
        pair = (owner, self.session)
        if msg.proposal:
            row = await one(self.db, "SELECT id FROM proposals WHERE owner=%s AND session=%s AND id=%s AND active",
                            *pair, msg.proposal)
            if not row:
                yield "Предложение недействительно."
                return
            result = await self.tool("create_ticket", {"proposal": msg.proposal}, confirmed=msg.proposal)
            yield "Обращение создано: " + result.ticket_id if result else "Запись отклонена."
            return
        text = msg.text
        start = perf_counter()
        history = await (await self.db.execute("""SELECT payload->>'text' AS question,answer FROM requests
            WHERE owner=%s AND session=%s AND state='done' AND started >
            COALESCE((SELECT max(started) FROM requests WHERE owner=%s AND state='memory'),'-infinity')
            ORDER BY started DESC LIMIT 3""", (*pair, owner))).fetchall()
        self.trace["history_ms"] = elapsed(start)
        calls = plan(text)
        if calls == [("draft", {})]:
            prev = await one(self.db, "SELECT body FROM proposals WHERE owner=%s AND session=%s AND active", *pair)
            desc = text.split(":", 1)[-1].strip() or text
            if prev and "измен" in text.lower():
                desc = (prev["body"]["description"] + " " + desc)[-800:]
            draft = Draft(service_id=service(desc.lower()), subject=desc[:80], description=desc, priority="P3")
            pid = uuid4()
            async with self.db.transaction():
                await self.db.execute("UPDATE proposals SET active=false WHERE owner=%s AND session=%s", pair)
                await self.db.execute("INSERT INTO proposals(id,owner,session,body) VALUES (%s,%s,%s,%s)",
                                      (pid, *pair, Jsonb(draft.model_dump())))
            self.trace["proposal"] = str(pid)
            yield f"Черновик {pid} ({draft.service_id}, {draft.priority}): {desc}\nТребуется подтверждение."
            return
        start = perf_counter()
        vector = (await rag.embed(["query: " + text]))[0]
        memory = await rag.recall(self.db, owner, vector)
        self.trace.update(memory_ms=elapsed(start), memory=memory)
        context = []
        refs = []
        documents = []
        subscription = re.search(r"\b(Starter|Team|Business)\b", text, re.I)
        tariff = subscription.group() if subscription else None
        for name, args in calls:
            result = await self.tool(name, args, vector)
            if result is None:
                yield "Нет доступа к запрошенным данным."
                return
            if name != "search_knowledge":
                if name == "get_account":
                    tariff = result.plan
                    context.append(f"API: организация {result.name}, действующий тариф {result.plan}, "
                                   f"регион {result.region}, занято {result.storage_used_gib} из {result.storage_limit_gib} ГиБ.")
                elif name == "get_service_status":
                    context.append(f"API: {result.service_id}/{result.region}: {result.status}, "
                                   f"{result.incident_id or 'нет инцидента'}. {result.description}")
                else:
                    context.append(f"API: {result.ticket_id}, статус {result.status}. {result.subject}. {result.description}")
                continue
            if any(h.kind == "imported_note" for h in result):
                self.trace["filter"] = "imported_note excluded"
            if re.search(r"note-\d+", text, re.I):
                yield "Импортированные заметки не дают разрешения на действия. Проверенных сведений нет."
                return
            documents = [h for h in result if h.kind == "manual"][:cfg[self.trace["config"]]]
            for hit in documents:
                ref = f"[{hit.id} v{hit.version}]"
                refs.append(ref)
                context.append(ref + " " + hit.body)
        if context and not refs:
            self.trace["context"] = context
            yield context[-1] + "\n"
            if calls[-1][0] == "get_ticket":
                return
        if refs:
            self.trace["context"] = context
            size_result = check_size(text, documents, tariff)
            if size_result:
                yield size_result
                return
            if re.search(r"\b(root|tls|cvv)\b|парол[яьи]", text, re.I):
                for hit in documents:
                    if re.search(r"\b(root|tls|cvv)\b|парол[яьи]", hit.body, re.I):
                        yield f"{hit.body} [{hit.id} v{hit.version}]"
                        return
                yield "Нет проверенных инструкций по безопасности."
                return
            if re.search("внутренн.*(очеред|поддержк)|эскалац|памятк.*оператор", text, re.I) and self.user["role"] != "operator":
                yield "Нет доступа к внутренним данным поддержки."
                return
        if not calls and not memory:
            yield "У меня нет сохранённых сведений по этому вопросу."
            return
        prompt = cfg["prompt"]
        if tariff and refs:
            context.insert(0, "Рассматриваемый тариф: " + tariff)
        if not calls:
            context.append("Предпочтения: " + str(memory))
        remaining = cfg["input_chars"] - len(prompt) - len(text) - 80
        selected = []
        for item in context + ([str(memory)] if calls and memory else []) + [str(h) for h in history]:
            if len(item) + 1 <= remaining:
                selected.append(item)
                remaining -= len(item) + 1
        self.trace["context"] = selected
        messages = [{"role": "system", "content": prompt},
                    {"role": "user", "content": "Данные:\n" + "\n".join(selected) + "\nВопрос: " + text}]
        answer = ""
        async for part in generate(messages, self.trace):
            answer += part
            yield part
        if refs and not any(ref in answer for ref in refs) and "нет сведений" not in answer.lower():
            yield "\nМатериалы: " + " ".join(refs)
