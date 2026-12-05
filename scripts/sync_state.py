#!/usr/bin/env python3
"""Moves the pipeline datasets between this checkout and the private Supabase Storage bucket `datasets`
(paid data is not kept in the public repo).

  python scripts/sync_state.py pull     # before collect.py: restore data/{releases,post_cache,history}.json
  python scripts/sync_state.py push     # after collect.py: upload them
  python scripts/sync_state.py alerts   # evaluate Pro alert rules against the new data and send the e-mails

Env: SUPABASE_URL (https://<ref>.supabase.co), SUPABASE_SERVICE_ROLE_KEY (secret: never put it in the page).
"""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
NAMES = ("releases", "post_cache", "history")


def _req(method: str, path: str, body: bytes | None = None, extra: dict | None = None, timeout: int = 120):
    base = os.environ["SUPABASE_URL"].rstrip("/")
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"Authorization": "Bearer " + key, "apikey": key, "Content-Type": "application/json", **(extra or {})}
    return urllib.request.urlopen(urllib.request.Request(base + path, data=body, method=method, headers=headers), timeout=timeout)


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    DATA.mkdir(exist_ok=True)
    if cmd == "pull":
        for n in NAMES:
            try:
                (DATA / f"{n}.json").write_bytes(_req("GET", f"/storage/v1/object/authenticated/datasets/{n}.json").read())
                print(f"pulled {n}")
            except urllib.error.HTTPError as e:
                if e.code not in (400, 404):  # Storage answers 400/404 "Object not found" on the first run
                    raise
                print(f"{n}: not in the bucket yet (first run)")
    elif cmd == "push":
        for n in NAMES:
            p = DATA / f"{n}.json"
            if p.exists():
                _req("POST", f"/storage/v1/object/datasets/{n}.json", p.read_bytes(), {"x-upsert": "true"})
                print(f"pushed {n}")
    elif cmd == "alerts":
        print(_req("POST", "/functions/v1/alerts-run", b"{}").read().decode())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
