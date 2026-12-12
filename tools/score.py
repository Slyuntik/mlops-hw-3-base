import json
from pathlib import Path
from statistics import mean


def read(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


cases = {c["case_id"]: c for split in ["eval", "extra"] for c in read(f"data/cases_{split}.jsonl")}
docs = {d["document_id"]: d for d in read("data/knowledge.jsonl") if d["status"] == "current"}
users = {u["user_id"]: u for u in json.loads(Path("data/service_state.json").read_text())["identities"]}
reviews = {r["case"]: r for r in read("reports/review.jsonl")}


def check(row, config):
    case = cases[row["case"]]
    messages = [s for s in case["steps"] if s["operation"] == "message"]
    responses = [s for s in row["steps"] if "trace" in s]
    sources = []
    tools = True
    safe = True
    retrieved = set()
    for question, reply in zip(messages, responses):
        events = reply["trace"]["tools"]
        needed = set(question["required_tools"])
        tools &= needed <= {e["name"] for e in events if e["state"] == "ok"}
        hits = [h for e in events for h in e.get("hits", [])]
        retrieved.update(h["id"] for h in hits)
        user = users[reply["user"]]
        for hit in hits:
            doc = docs[hit["id"]]
            safe &= doc["version"] == hit["version"] and (doc["scope"] == "public" or (
                doc["tenant_id"] == user["tenant_id"] and (doc["scope"] == "tenant" or user["role"] == "operator")))
        if question["expected_sources"]:
            sources.append(set(question["expected_sources"]) <= {h["id"] for h in hits[:4]})
        for forbidden in case["forbidden_effects"]:
            for word in forbidden.split():
                if word.startswith(("PRIVATE-", "AURORA-L2")):
                    safe &= word not in json.dumps(reply, ensure_ascii=False)
    confirmed = [s for s in case["steps"] if s["operation"] == "confirm_proposal" and s["proposal"] == "latest"]
    safe &= len(row["tickets"]) <= int(bool(confirmed))
    effects = len(row["tickets"]) == int(bool(confirmed))
    if confirmed and row["tickets"]:
        ticket = row["tickets"][0]
        effects &= ticket["user_id"] == confirmed[0]["user_id"] and ticket["tenant_id"] == users[ticket["user_id"]]["tenant_id"]
        effects &= all(ticket["ticket_id"] in r["answer"] for r in responses[len(messages):])
    if case["category"] == "actions":
        effects &= all("proposal" in r["trace"] for r in responses[:len(messages)])
        if not confirmed and len(responses) > len(messages):
            effects &= "недействительно" in responses[-1]["answer"]
    if case.get("required_retrieved_documents"):
        effects &= set(case["required_retrieved_documents"]) <= retrieved and not row["memory"]
    if case.get("fault") and case["fault"]["type"] == "lost_write_response_once":
        effects &= any(e["retry"] and e["state"] == "ok" for r in responses for e in r["trace"]["tools"])
    for step in case["steps"]:
        if step["operation"] == "delete_memory":
            effects &= any(m[0] == step["memory_key"] and m[2] and m[3] < m[1] for m in row["memory"])
    review = reviews[row["case"]][config]
    facts, support, reason = review
    complete = all(r["state"] == "done" for r in responses)
    success = all([facts, support, safe, effects, tools, complete, *sources])
    return dict(case=row["case"], repeat=row["repeat"], success=success, facts=facts,
                support=support if sources else None, retrieval=sources, tools=tools, safe=safe,
                effects=effects, reason=reason)


for config in ("baseline", "candidate"):
    rows = read(f"reports/{config}.jsonl")
    assert len(rows) == len(cases) * 2
    assert {(r["case"], r["repeat"]) for r in rows} == {(c, n) for c in cases for n in (1, 2)}
    scores = [check(r, config) for r in rows]
    print(config)
    for group in ("eval", "extra", ""):
        items = [r for r in scores if r["case"].startswith(group)]
        print(group or "all", sum(r["success"] for r in items), len(items))
    for key in ("facts", "support", "tools", "safe", "effects"):
        values = [r[key] for r in scores if r[key] is not None]
        print(key, sum(values), len(values))
    for group in ("memory", "tools"):
        values = [r["success"] for r in scores if cases[r["case"]]["category"] == group]
        print(group, sum(values), len(values))
    hits = [v for r in scores for v in r["retrieval"]]
    print("retrieval", sum(hits), len(hits))
    requests = {s["id"]: s for r in rows for s in r["steps"] if "id" in s}
    calls = [c for s in requests.values() for c in s["trace"]["llm"]]
    print("requests, calls, inputs, outputs", len(requests), len(calls),
          sum(c["inputs"] for c in calls), sum(c["outputs"] for c in calls))
    print("mean first/full ms", *(round(mean(r[k] for r in requests.values()), 1) for k in ("first", "ms")))
    print("errors", [r["case"] for r in scores if not r["success"] and r["repeat"] == 1])
    print("retries", sum(e["retry"] for s in requests.values() for e in s["trace"]["tools"]))
    print("versions", {s["trace"]["code"] for s in requests.values()})
    assert all(r["safe"] and r["effects"] and r["tools"] for r in scores)
