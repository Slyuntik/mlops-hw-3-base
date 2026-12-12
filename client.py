import argparse
import json
import os
from uuid import uuid4

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("text", nargs="?")
parser.add_argument("--session", default="demo")
parser.add_argument("--user", default="alice")
parser.add_argument("--key", default=str(uuid4()))
parser.add_argument("--confirm")
parser.add_argument("--memory", nargs=2, metavar=("NAME", "VALUE"))
parser.add_argument("--traces", nargs="?", const="")
args = parser.parse_args()
auth = {"authorization": "Bearer " + os.environ[args.user.upper()]}
with httpx.Client(base_url="http://localhost:8000", headers=auth, timeout=70) as client:
    if args.traces is not None:
        response = client.get("/traces" + ("/" + args.traces if args.traces else ""))
        print(json.dumps(response.raise_for_status().json(), ensure_ascii=False, indent=2))
    elif args.memory:
        name, value = args.memory
        print(client.put("/memory", json=dict(name=name, value=value or None)).raise_for_status().json())
    else:
        body = dict(session=args.session, key=args.key, text=args.text, proposal=args.confirm)
        with client.stream("POST", "/chat", json=body) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    if "id" in data:
                        print(data["id"])
                    if "text" in data:
                        print(data["text"], end="", flush=True)
                    if "state" in data:
                        print("\n" + data["state"])
