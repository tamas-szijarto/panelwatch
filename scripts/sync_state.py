#!/usr/bin/env python3
"""Moves the pipeline datasets between this checkout and the PanelWatch server (paid data is not kept in the public repo).

  python scripts/sync_state.py pull     # before collect.py: restore data/{releases,post_cache,history}.json
  python scripts/sync_state.py push     # after collect.py: upload them
  python scripts/sync_state.py alerts   # evaluate Pro alert rules against the new data and send the e-mails

Env: PANELWATCH_URL (e.g. https://panelwatch.example), PANELWATCH_ADMIN_TOKEN.
"""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
NAMES = ("releases", "post_cache", "history")


def _req(method: str, path: str, body: bytes | None = None, timeout: int = 120):
    base = os.environ["PANELWATCH_URL"].rstrip("/")
    req = urllib.request.Request(base + path, data=body, method=method, headers={
        "Authorization": "Bearer " + os.environ["PANELWATCH_ADMIN_TOKEN"], "Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    DATA.mkdir(exist_ok=True)
    if cmd == "pull":
        for n in NAMES:
            try:
                (DATA / f"{n}.json").write_bytes(_req("GET", f"/api/admin/datasets/{n}").read())
                print(f"pulled {n}")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                print(f"{n}: not on the server yet (first run)")
    elif cmd == "push":
        for n in NAMES:
            p = DATA / f"{n}.json"
            if p.exists():
                _req("PUT", f"/api/admin/datasets/{n}", p.read_bytes())
                print(f"pushed {n}")
    elif cmd == "alerts":
        print(_req("POST", "/api/admin/alerts/run", b"{}").read().decode())
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
