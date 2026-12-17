#!/usr/bin/env python3
"""Stage 1 on a branch, over HTTP: reset, three sick calls, eligible list per issue. Usage: branch_demo.py [base_url] [branch]"""
import json
import sys
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BRANCH = sys.argv[2] if len(sys.argv) > 2 else "stage1"


def call(method, path, body=None, branch=True):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"X-Branch": BRANCH} if branch else {})})
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code} {e.read().decode()}")


print("create branch:", call("POST", "/api/branches", {"name": BRANCH}, branch=False))
print("ResetDemo:", call("POST", "/api/actions/ResetDemo", {}))
elves = {e["elf_name"]: e["elf_id"] for e in call("GET", "/api/datasets/elves")}
issue_ids = []
for name in ("Tinsel", "Ivy Lindqvist", "Sprig Calloway"):
    r = call("POST", "/api/actions/MarkElfSick", {"elf_id": elves[name], "start_date": "2026-12-19"})
    print(f"MarkElfSick {name}: issues {r['issue_ids']}")
    issue_ids += r["issue_ids"]
print()
for iid in issue_ids:
    e = call("GET", f"/api/issues/{iid}/eligible")
    p = e["position"]
    sick = next(i for i in call("GET", "/api/datasets/staffing_issues") if i["issue_id"] == iid)["reported_elf_id"]
    sick_name = next(k for k, v in elves.items() if v == sick)
    print(f"Issue {iid}: {p['work_center']} {p['shift']} Sat Dec 19 (needs {p['required_skill']} L{p['min_level']}+; {sick_name} is sick)")
    print(f"  eligible ({len(e['eligible'])}): " + (", ".join(f"{x['name']} (L{x['skill_level']})" for x in e["eligible"]) or "NONE"))
    near = [x for x in e["ineligible"] if x["skill_level"] >= x["min_level"]]
    print(f"  skilled but blocked ({len(near)}): " + "; ".join(f"{x['name']}: {x['failed'][0]['detail']}" for x in near))
print("\nbranch diff vs main (tables changed):", {t: {k: v for k, v in d.items() if k in ('added', 'removed', 'changed')}
                                                  for t, d in call("GET", f"/api/branches/{BRANCH}/diff", branch=False).items()})
