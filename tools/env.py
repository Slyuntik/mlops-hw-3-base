from pathlib import Path
from secrets import token_hex

with Path(".env").open("x") as f:
    for name in ("ALICE", "ANTON", "BORIS", "OLGA", "ADMIN"):
        print(f"{name}={token_hex(24)}", file=f)
