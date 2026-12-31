#!/usr/bin/env python3
"""Refuse to publish anything but the locked demo data. Stdlib only.

Everything under web/public/ is served to anyone. The engagement guard looks for
a client config file and never at data, so a client's results copied in here
would pass it. This check allows web/public/data/ to hold the eight locked demo
files, unchanged, and nothing else, and allows no table or page elsewhere under
web/public/.

Runs before the build in deploy.yml and in the pre-push hook. When the demo is
regenerated on purpose, update LOCKED in the same commit, on a logged approval.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent.parent / "web" / "public"

# SHA-256 of each file's canonical JSON, so line endings don't matter.
LOCKED = {
    "buffer_scenarios.json": "f1be7c40b68f207c65c336ba50f0b38fefbbecb7ddf06f1e42c6e4d732fdd437",
    "cost_by_month.json": "8510551b8d972549db4127dae256403d0250446d2b13b2e91778ae8ac25ffdd9",
    "cost_by_retailer.json": "8371f7a3b471c9b3dcfcdbaf407d49e77d744087ccafd7b04919ec5c11a9ed7a",
    "cost_by_sku.json": "8a98d5db89b40a0ed81251b97ac7eb2bdd7cf7cc02d284612d27229c5888f520",
    "cost_summary.json": "13b877fd90b125b698e9bb7fc5dcb58c31a3099997d0476affcd98ba63b17f03",
    "meta.json": "ba2960af1378a967dcc19d2ded40d192c50ad47b7fa4162c28cc7dd9be1ec411",
    "orders_by_month.json": "ad9830aac0bdbd972314269ab0f5b6b2c4a5f8bd0a3351f3809eaeb59443940c",
    "validation.json": "ffab4a2fbfa3387505b8f515d77274ea2f8272d686571dfd257368adeddb1437",
}
RESULT_TYPES = {".csv", ".htm", ".html", ".json", ".pdf", ".tsv", ".txt", ".xls", ".xlsx", ".db"}


def digest(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def problems(public: Path = PUBLIC) -> list[str]:
    out = []
    data = public / "data"
    for path in sorted(p for p in public.rglob("*") if p.is_file()):
        name = path.relative_to(public).as_posix()
        if data in path.parents:
            if path.relative_to(data).as_posix() not in LOCKED:
                out.append(f"{name}: not one of the locked demo files")
        elif path.suffix.lower() in RESULT_TYPES:
            out.append(f"{name}: a results file outside data/")
    for name, want in LOCKED.items():
        path = data / name
        if not path.is_file():
            out.append(f"data/{name}: missing")
            continue
        try:
            same = digest(path) == want
        except ValueError:
            same = False
        if not same:
            out.append(f"data/{name}: changed")
    return out


def main() -> int:
    found = problems()
    if found:
        print("PUBLISH CHECK: web/public/ holds something other than the locked demo data.", file=sys.stderr)
        for line in found:
            print(f"  {line}", file=sys.stderr)
        print("Client results belong in client-output/, never here.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
