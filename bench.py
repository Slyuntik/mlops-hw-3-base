import json
import math
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg

from common import cfg

base = "http://127.0.0.1:8091"


def start(config):
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent:app", "--port", "8091",
                                "--log-level", "warning"], env=dict(os.environ, CONFIG=config))
    for _ in range(60):
        try:
            if httpx.get(base + "/health").json()["config"] == config:
                return process
        except httpx.ConnectError:
            time.sleep(.2)
    process.terminate()
    raise RuntimeError("agent startup")


def headers(space, user):
    return {"authorization": "Bearer " + os.environ[user.upper()], "x-space": space, "x-admin": os.environ["ADMIN"]}


def ask(client, body, auth):
    start_time = time.perf_counter()
    first = None
    state = "error"
    rid = None
    answer = ""
    with client.stream("POST", "/chat", json=body, headers=auth) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                rid = event.get("id", rid)
                state = event.get("state", state)
                if event.get("text", "").strip() and first is None:
                    first = round(1000 * (time.perf_counter() - start_time), 2)
                answer += event.get("text", "")
    return dict(id=rid, state=state, answer=answer, first=first, ms=round(1000 * (time.perf_counter() - start_time), 2))


def scenario(case, config, process):
    space = str(uuid4())
    steps = []
    proposals = {}
    fault = (case.get("fault") or {}).get("type")
    with httpx.Client(base_url=base, timeout=70) as client:
        for step in case["steps"]:
            op = step["operation"]
            auth = headers(space, step["user_id"])
            if op == "restart_application":
                process.terminate()
                process.wait()
                process = start(config)
                steps.append(dict(restarted=True))
            elif op == "capture_proposal":
                proposals[step["save_as"]] = proposals["latest"]
            elif op in ("remember", "update_memory", "delete_memory"):
                response = client.put("/memory", headers=auth, json=dict(name=step["memory_key"], value=step.get("value")))
                steps.append(response.raise_for_status().json())
            else:
                body = dict(session=step["session"], key=step.get("idempotency_key", str(uuid4())))
                if op == "message":
                    body["text"] = step["text"]
                else:
                    body["proposal"] = proposals[step["proposal"]]
                    auth["x-drop"] = str(fault == "lost_write_response_once")
                result = ask(client, body, auth)
                trace = client.get("/traces/" + result["id"], headers=auth).raise_for_status().json()["trace"]
                if "proposal" in trace:
                    proposals["latest"] = trace["proposal"]
                steps.append(dict(**result, trace=trace, user=step["user_id"]))
    with psycopg.connect(os.environ["DB"]) as db:
        tickets = [r[0] for r in db.execute("SELECT body FROM tickets WHERE space=%s", (space,))]
        memory = db.execute("""SELECT name,m.version,m.value IS NULL,e.version FROM memories m
            LEFT JOIN embeddings e USING(owner,name) WHERE owner LIKE %s""", (space + "/%",)).fetchall()
    return dict(case=case["case_id"], steps=steps, tickets=tickets, memory=memory), process


def load(config, concurrency):
    mix = ["Какой тариф у нас сейчас?", "Есть ли массовый сбой поиска?", "Сколько версий хранится на Team?"]
    def request(i):
        with httpx.Client(base_url=base, timeout=70) as client:
            return ask(client, dict(session=str(i), key=str(i), text=mix[i % 3]), headers(str(uuid4()), "alice"))
    warmup = request(0)
    start_time = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        rows = list(pool.map(request, range(30)))
    duration = time.perf_counter() - start_time
    summary = dict(rps=round(30 / duration, 3), success=sum(r["state"] == "done" for r in rows))
    for key in ("first", "ms"):
        values = sorted(r[key] for r in rows if r[key] is not None)
        summary[key] = [values[math.ceil(q * len(values)) - 1] for q in (.5, .95)] if values else []
    print(summary)
    Path(f"reports/load-{config}-{concurrency}.json").write_text(json.dumps(
        dict(config=config, code=httpx.get(base + "/health").json()["code"], mix=mix, warmup=warmup,
             seconds=duration, summary=summary, rows=rows), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    mode, config, concurrency = sys.argv[1:]
    assert config in ("baseline", "candidate")
    process = start(config)
    try:
        if mode == "load":
            load(config, int(concurrency))
        else:
            cases = [json.loads(line) for name in ("eval", "extra")
                     for line in Path(f"data/cases_{name}.jsonl").read_text().splitlines()]
            path = Path(f"reports/{config}.jsonl")
            resume = os.getenv("RESUME") == "1" and path.exists()
            previous = [json.loads(line) for line in path.read_text().splitlines()] if resume else []
            current = httpx.get(base + "/health").json()["code"]
            assert all(s["trace"]["code"] == current for r in previous for s in r["steps"] if "trace" in s)
            finished = {(r["case"], r["repeat"]) for r in previous}
            with path.open("a" if resume else "w") as out:
                for repeat in (1, 2):
                    for case in cases:
                        if (case["case_id"], repeat) in finished:
                            continue
                        row, process = scenario(case, config, process)
                        print(json.dumps(dict(**row, repeat=repeat), ensure_ascii=False), file=out, flush=True)
                        print(config, repeat, row["case"], flush=True)
    finally:
        process.terminate()
        process.wait()
