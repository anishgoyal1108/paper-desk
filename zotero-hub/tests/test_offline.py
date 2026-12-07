"""Offline checks for zotero-hub: a synthetic vault with a custom [layout], no Zotero, no network.

Runs the commands that only read the vault (lint, lens-chain, card check) and the layout loader.
    python3 tests/test_offline.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
HUB = HERE / "zotero_hub.py"
FAILS = []


def check(label, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def category(name, parent_link, ask):
    return (f'---\ntype: "category"\nname: "{name}"\nparent: "{parent_link}"\nstatus: "active"\ncreated_by: "user"\n'
            f'zotero_key: ""\nlens_hash: ""\n---\n# {name}\n\n## Classify when\nPapers about {name.lower()}.\n\n'
            f"## Ask\n{ask}\n\n## Answer rules\n\n## Lessons\n\n## Changelog\n- 2026-01-01 created by user\n")


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    vault = tmp / "vault"
    cats = vault / "Notes/Cats"
    cats.mkdir(parents=True)
    for f in ("_Base.md", "_Classifier.md"):
        (cats / f).write_text((HERE / "starter" / f).read_text())
    (cats / "Graph Learning.md").write_text(category("Graph Learning", "", "1. **Graph type**: What kind of graphs does it use?"))
    (cats / "Spectral methods.md").write_text(category("Spectral methods", "[[Notes/Cats/Graph Learning|Graph Learning]]",
                                                       "1. **Filter**: Which spectral filter does it use?"))
    conf = tmp / "config.toml"
    conf.write_text(f'vault = {json.dumps(str(vault))}\nvault_name = "vault"\nuser_id = 1\nkey_file = {json.dumps(str(tmp / "nokey"))}\n'
                    f'obsidian_cli = "/bin/false"\n\n[layout]\nresearch = "Notes"\ncategories = "Notes/Cats"\nhub = "Notes/_hub"\n')
    env = {"HOME": str(tmp), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1",
           "ZOTERO_HUB_CONFIG": str(conf), "ZOTERO_HUB_CACHE": str(tmp / "cache"), "ZOTERO_HUB_STATE": str(tmp / "state"),
           "ZOTERO_HUB_LENS": str(tmp / "lens"), "ZOTERO_HUB_API": "http://127.0.0.1:9"}

    def hub(*args):
        return subprocess.run([sys.executable, "-B", str(HUB), *args], capture_output=True, text=True, env=env, cwd=tmp, timeout=60)

    r = subprocess.run([sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import zotero_hub as h; "
                        "print(h.CATS, h.LIT, h.HUB_DIR, h.INTAKE_REL, h.RESEARCH_REL, h.LIVE_TEMPLATE_REL, sep='|')", str(HERE)],
                       capture_output=True, text=True, env=env, timeout=60)
    check("layout comes from the config's [layout] table, defaults fill the rest",
          r.stdout.strip() == "Notes/Cats|Notes/Literature|Notes/_hub|Notes/_PDF intake|Notes/Papers|Templates/ZotFlow/Source Note.md",
          r.stdout + r.stderr)

    r = hub("lint")
    check("lint passes on the starter files and two categories", r.returncode == 0, r.stdout + r.stderr)

    r = hub("lens-chain", "Spectral methods", "--json")
    try:
        chain = json.loads(r.stdout)
    except ValueError:
        chain = {}
    labels = [x.get("label") for x in chain.get("rows", [])]
    check("lens-chain merges parent rows, category rows and the last row", labels == ["Graph type", "Filter", "Catch"], r.stdout + r.stderr)

    def card(rows):
        p = tmp / "card.json"
        p.write_text(json.dumps({"tldr": "A short synthetic summary.", "model": "test",
                                 "rows": [{"label": l, "answer": a, "evidence": None if a.startswith("Not stated") else {"quote": "x", "page": 1}}
                                          for l, a in rows]}))
        return hub("card", "check", str(p), "--category", "Spectral methods")

    r = card([("Graph type", "Undirected citation graphs."), ("Filter", "Chebyshev polynomials of order 3."), ("Catch", "One dataset only.")])
    check("card check accepts a card that follows the chain", r.returncode == 0, r.stdout + r.stderr)
    r = card([("Graph type", "Undirected citation graphs."), ("Catch", "One dataset only.")])
    check("card check rejects a card with a missing row", r.returncode != 0, r.stdout + r.stderr)
    r = card([("Graph type", " ".join(["word"] * 30)), ("Filter", "Chebyshev."), ("Catch", "One dataset only.")])
    check("card check rejects an answer over 15 words", r.returncode != 0, r.stdout + r.stderr)

    (cats / "Broken.md").write_text(category("Broken", "[[Notes/Cats/Nowhere|Nowhere]]", "1. not a row"))
    r = hub("lint", str(cats / "Broken.md"))
    check("lint reports a bad parent link and a malformed Ask row", r.returncode != 0 and "Broken.md" in (r.stdout + r.stderr), r.stdout + r.stderr)

print("\n" + (f"{len(FAILS)} FAILED" if FAILS else "ALL PASSED"))
sys.exit(1 if FAILS else 0)
