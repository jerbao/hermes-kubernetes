"""Measure the skill selector against labelled requests.

usage: python3 -m aegis.eval_skills LABELS.jsonl CATALOG.json [INTENTS.json]
LABELS rows: {"n", "text", "previous", "need": "<skill>|none"}; CATALOG rows: {"name", "description", "body", "mtime"};
INTENTS: {"<n>": "<keyword line>"}; rows without one use the request as written (the selector's fallback).
"""

import json
import sys
import tempfile
from pathlib import Path

from .gates.skills import Index


def score(rows, cut):
    need = [r for r in rows if r["need"] != "none"]
    none = [r for r in rows if r["need"] == "none"]
    hit = sum(r["need"] in [n for n, s in r["top"] if s > cut] for r in need)
    false = sum(any(s > cut for _, s in r["top"]) for r in none)
    return hit / (len(need) or 1), false / (len(none) or 1), len(need), len(none)


def main(labels, catalog, intents=None):
    rows = [
        json.loads(line)
        for line in Path(labels).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    cat = json.loads(Path(catalog).read_text(encoding="utf-8"))
    query = json.loads(Path(intents).read_text(encoding="utf-8")) if intents else {}
    with tempfile.TemporaryDirectory() as tmp:
        index = Index.load(Path(tmp) / "i.json", cat)
    for r in rows:
        r["top"] = index.top(query.get(str(r["n"])) or r["text"][:500])
    mode = (
        f"intent ({sum(str(r['n']) in query for r in rows)}/{len(rows)})"
        if query
        else "fallback (request as written)"
    )
    # cut picked on the same data: highest hit@3 whose false-suggestion rate stays <= 10%
    cuts = sorted({0.0} | {s for r in rows for _, s in r["top"]})
    ok = [c for c in cuts if score(rows, c)[1] <= 0.10]
    best = max(ok, key=lambda c: score(rows, c)[0]) if ok else cuts[-1]
    for name, cut in (("score > 0", 0.0), (f"score > {best}", best)):
        hit, false, nn, nz = score(rows, cut)
        print(
            f"{mode} | {name}: hit@3 {hit:.1%} (need={nn}, meta >=80%) | falsa {false:.1%} (none={nz}, meta <=10%)"
        )


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
