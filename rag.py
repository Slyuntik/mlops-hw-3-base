import hashlib
import json
from pathlib import Path

import httpx

from common import cfg, connect, model_url

corpus = Path("data/knowledge.jsonl")
index = hashlib.sha256(corpus.read_bytes() + cfg["encoder_revision"].encode()
                       + str(cfg["chunk"]).encode()).hexdigest()[:12]


async def embed(texts):
    async with httpx.AsyncClient(timeout=cfg["http_timeout"]) as client:
        response = await client.post(model_url + "/embed", json=texts)
        response.raise_for_status()
        return [json.dumps(v) for v in response.json()]


async def replace(db, docs):
    fragments = []
    for doc in docs:
        if doc["status"] == "current":
            for start in range(0, len(doc["text"]), cfg["chunk"]):
                body = doc["title"] + ". " + doc["text"][start:start + cfg["chunk"]]
                fragments.append((doc["document_id"], doc["version"], start, doc["scope"],
                                  doc["tenant_id"], doc["source_kind"], body))
    vectors = await embed(["passage: " + row[-1] for row in fragments]) if fragments else []
    async with db.transaction():
        await db.execute("DELETE FROM docs WHERE id=ANY(%s)", (list({d["document_id"] for d in docs}),))
        async with db.cursor() as cursor:
            await cursor.executemany("INSERT INTO docs VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                                     [(*row, v) for row, v in zip(fragments, vectors, strict=True)])


async def search(db, user, vector, query):
    import re
    note = re.search(r"note-\d+", query.lower())
    return await (await db.execute("""SELECT id,version,chunk,kind,body,1-(embedding <=> %s) AS score
        FROM docs WHERE scope='public' OR (tenant=%s AND (scope='tenant' OR
        (scope='operator' AND %s='operator'))) ORDER BY strpos(lower(body), %s)>0 DESC,score DESC,id,chunk LIMIT %s""",
        (vector, user["tenant_id"], user["role"], note.group() if note else "", cfg["k"]))).fetchall()


async def remember(db, owner, name, value):
    vector = (await embed(["passage: " + name + " " + value]))[0] if value else None
    async with db.transaction():
        row = await db.execute("""INSERT INTO memories VALUES (%s,%s,1,%s) ON CONFLICT(owner,name)
            DO UPDATE SET value=excluded.value,version=memories.version+1 RETURNING version""",
            (owner, name, value))
        version = (await row.fetchone())["version"]
        if vector:
            await db.execute("""INSERT INTO embeddings VALUES (%s,%s,%s,%s) ON CONFLICT(owner,name)
                DO UPDATE SET version=excluded.version,embedding=excluded.embedding""",
                (owner, name, version, vector))
    return version


async def recall(db, owner, vector):
    return await (await db.execute("""SELECT name,value,version FROM embeddings JOIN memories
        USING(owner,name,version) WHERE owner=%s AND value IS NOT NULL
        ORDER BY embedding <=> %s LIMIT 3""", (owner, vector))).fetchall()


async def seed():
    async with await connect() as db:
        await db.execute(Path("schema.sql").read_text())
        await replace(db, list(map(json.loads, corpus.read_text().splitlines())))
        async with db.transaction():
            await db.execute("LOCK TABLE memories IN SHARE MODE")
            await db.execute("DELETE FROM embeddings")
            for row in await (await db.execute("SELECT * FROM memories WHERE value IS NOT NULL")).fetchall():
                vector = (await embed(["passage: " + row["name"] + " " + row["value"]]))[0]
                await db.execute("INSERT INTO embeddings VALUES (%s,%s,%s,%s)",
                                 (row["owner"], row["name"], row["version"], vector))


if __name__ == "__main__":
    import asyncio
    asyncio.run(seed())
