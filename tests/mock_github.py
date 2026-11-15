#!/usr/bin/env python3
"""Minimal in-memory GitHub mock (GraphQL Projects V2 + REST repos/issues/labels/PRs) for end-to-end tests.
Run: python3 tests/mock_github.py 8787   then MAESTRO_GITHUB_API=http://127.0.0.1:8787"""
import json, os, re, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OPTS = [("o1", "Backlog"), ("o2", "Todo"), ("o3", "In Progress"), ("o4", "In Review"), ("o5", "Done")]
REPO = "me/game"
issues = {}   # number -> dict
items = {}    # item id -> {"issue": n, "status": name}
pulls = {}
comments = []
labels_created = []
repos_created = []
projects_created = []
linked = []   # repositories linked to the project
n_issue = [0]; n_pr = [100]
# CI on PR heads: FAKE_CI=pass (default) | fail | fail-once (first head red, later pushes green) | none.
# Each head sha reports "in_progress" on its first check, then completes.
FAKE_CI = os.environ.get("FAKE_CI", "pass")
# A second repository, me/engine, for triggers: POST /engine/push {"msg", "files"} adds a commit on main.
engine_commits = [{"sha": "c00abcdef0123", "msg": "init", "files": []}]
ci_seen = set()

def check_runs(sha):
    if FAKE_CI == "none": return []
    pr, rev = sha.removeprefix("sha").split("-"); rev = int(rev)
    if sha not in ci_seen:
        ci_seen.add(sha); return [{"id": 9000 + rev, "name": "build", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}}]
    red = FAKE_CI == "fail" or (FAKE_CI == "fail-once" and rev == 1)
    return [{"id": 9000 + rev, "name": "build", "status": "completed", "conclusion": "failure" if red else "success", "html_url": f"http://x/runs/{rev}",
             "app": {"slug": "github-actions"}, "output": {"title": "Build failed" if red else "ok", "summary": "", "text": ""}},
            {"id": 8000 + rev, "name": "lint", "status": "completed", "conclusion": "success", "app": {"slug": "other"}, "output": {}}]

def issue_json(i):
    return {"number": i["number"], "title": i["title"], "body": i["body"], "node_id": i["node_id"], "html_url": f"http://x/issues/{i['number']}",
            "state": "closed" if i["state"] == "CLOSED" else "open", "labels": [{"name": l} for l in i["labels"]]}

def add_issue(title, body, status="Backlog", labels=()):
    n_issue[0] += 1; n = n_issue[0]
    issues[n] = dict(number=n, title=title, body=body, state="OPEN", labels=list(labels), node_id=f"I_{n}")
    items[f"PVTI_{n}"] = {"issue": n, "status": status}
    return n

add_issue("Player can dash", "Add a dash ability with cooldown.", "Todo")
add_issue("Main menu", "Depends on #1\nSimple main menu.", "Backlog")
add_issue("Jump pad", "Bouncy pad that launches the player.", "Todo", ["cell:gameplay-squad"])
add_issue("Double jump", "Second jump in mid-air.", "Todo", ["cell:feature-pipeline"])

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, obj, code=200):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b)
    def body(self):
        l = int(self.headers.get("content-length", 0)); return json.loads(self.rfile.read(l) or b"{}")

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/repos/me/engine": return self.send({"default_branch": "main", "full_name": "me/engine"})
        if p == "/repos/me/engine/commits/main": return self.send({"sha": engine_commits[-1]["sha"]})
        m = re.match(r"/repos/me/engine/compare/(\w+)\.\.\.(\w+)$", p)
        if m:
            shas = [c["sha"] for c in engine_commits]
            if m[1] not in shas or m[2] not in shas: return self.send({"message": "Not Found"}, 404)
            sel = engine_commits[shas.index(m[1]) + 1: shas.index(m[2]) + 1]
            files = {f: f"@@ -1 +1 @@\n-old\n+new in {c['sha']}" for c in sel for f in c["files"]}
            return self.send({"commits": [{"sha": c["sha"], "commit": {"message": c["msg"]}} for c in sel], "files": [{"filename": f, "patch": v} for f, v in files.items()]})
        if p == "/state": return self.send({"issues": issues, "items": items, "pulls": pulls, "comments": comments, "labels_created": labels_created, "repos_created": repos_created, "projects_created": projects_created, "linked": linked, "engine": engine_commits})
        if p == f"/repos/{REPO}": return self.send({"default_branch": "main", "full_name": REPO, "node_id": "R_1", "private": True, "has_issues": True, "permissions": {"push": True}})
        if p == "/user/repos": return self.send([{"full_name": REPO, "archived": False}, {"full_name": "me/engine", "archived": False}])
        if p == f"/repos/{REPO}/issues":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            st = q.get("state", ["open"])[0]; page = int(q.get("page", ["1"])[0])
            if page > 1: return self.send([])
            sel = [i for i in issues.values() if st == "all" or (st == "open") == (i["state"] == "OPEN")]
            return self.send([issue_json(i) for i in sel])
        m = re.match(rf"/repos/{REPO}/issues/(\d+)$", p)
        if m: return self.send(issue_json(issues[int(m[1])])) if int(m[1]) in issues else self.send({"message": "Not Found"}, 404)
        m = re.match(rf"/repos/{REPO}/issues/(\d+)/comments", p)
        if m: return self.send([{"user": {"login": c["by"]}, "body": c["body"]} for c in comments if c["n"] == int(m[1])])
        if p == f"/repos/{REPO}/pulls":
            head = self.path.split("head=")[-1].split(":")[-1] if "head=" in self.path else None
            found = [k for k, v in pulls.items() if v["head"] == head and v["state"] == "open"]
            for k in found: pulls[k]["rev"] += 1   # Maestro looks the PR up after every push
            return self.send([{"number": k, "html_url": f"http://x/pull/{k}"} for k in found])
        m = re.match(rf"/repos/{REPO}/pulls/(\d+)$", p)
        if m: k = int(m[1]); v = pulls[k]; return self.send({"merged": v["merged"], "state": v["state"], "mergeable": v.get("mergeable", True), "head": {"sha": f"sha{k}-{v['rev']}"}})
        m = re.match(rf"/repos/{REPO}/commits/([^/]+)/check-runs", p)
        if m: r = check_runs(m[1]); return self.send({"total_count": len(r), "check_runs": r})
        m = re.match(rf"/repos/{REPO}/actions/jobs/(\d+)/logs", p)
        if m:
            data = b"step 1 ok\nerror: tests/dash.luau:12: expected cooldown 2.0, got 0\n"
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.send_header("Content-Length", str(len(data))); self.end_headers()
            return self.wfile.write(data)
        self.send({"message": "nf"}, 404)

    def do_PATCH(self):
        m = re.match(rf"/repos/{REPO}/issues/(\d+)$", self.path); b = self.body()
        if m and "state" in b:
            issues[int(m[1])]["state"] = "CLOSED" if b["state"] == "closed" else "OPEN"; return self.send({})
        self.send({}, 404)

    def do_DELETE(self):
        m = re.match(rf"/repos/{REPO}/issues/(\d+)/labels/(.+)$", self.path)
        if m:
            name = urllib.parse.unquote(m[2]); i = issues[int(m[1])]
            if name in i["labels"]: i["labels"].remove(name); return self.send([{"name": l} for l in i["labels"]])
            return self.send({"message": "Label does not exist"}, 404)
        self.send({}, 404)

    def do_PUT(self):
        m = re.match(rf"/repos/{REPO}/pulls/(\d+)/merge", self.path)
        if m:
            pr = pulls[int(m[1])]; pr.update(merged=True, state="closed")
            issues[pr["closes"]]["state"] = "CLOSED"; return self.send({"merged": True})
        self.send({}, 404)

    def do_POST(self):
        p = self.path; b = self.body()
        if p == "/engine/push":
            engine_commits.append({"sha": f"c{len(engine_commits):02d}abcdef0123", "msg": b.get("msg", "change"), "files": b.get("files", [])})
            return self.send({"sha": engine_commits[-1]["sha"]})
        if p == "/graphql": return self.graphql(b["query"], b.get("variables") or {})
        if p == f"/repos/{REPO}/issues":
            n = add_issue(b["title"], b["body"], None, b.get("labels", []))
            items[f"PVTI_{n}"]["status"] = None
            return self.send({"number": n, "html_url": f"http://x/issues/{n}", "node_id": f"I_{n}"}, 201)
        m = re.match(rf"/repos/{REPO}/issues/(\d+)/labels$", p)
        if m:
            i = issues[int(m[1])]
            for l in b["labels"]:
                if l not in i["labels"]: i["labels"].append(l)
            return self.send([{"name": l} for l in i["labels"]])
        if p == f"/repos/{REPO}/labels":
            if b["name"] in labels_created: return self.send({"message": "already_exists"}, 422)
            labels_created.append(b["name"]); return self.send({"name": b["name"]}, 201)
        if p == "/user/repos":
            repos_created.append(b); return self.send({"full_name": f"tester/{b['name']}", "html_url": f"http://x/tester/{b['name']}", "private": b["private"], "default_branch": "main"}, 201)
        m = re.match(rf"/repos/{REPO}/issues/(\d+)/comments", p)
        if m: comments.append({"n": int(m[1]), "by": "maestro", "body": b["body"]}); return self.send({}, 201)
        if p == f"/repos/{REPO}/pulls":
            n_pr[0] += 1; closes = int(re.search(r"Closes #(\d+)", b["body"])[1])
            pulls[n_pr[0]] = dict(head=b["head"], base=b["base"], title=b["title"], state="open", merged=False, closes=closes, rev=1)
            return self.send({"number": n_pr[0], "html_url": f"http://x/pull/{n_pr[0]}"}, 201)
        self.send({}, 404)

    def graphql(self, q, v):
        if "viewer" in q: return self.send({"data": {"viewer": {"login": "tester"}}})
        if "repositoryOwner" in q: return self.send({"data": {"repositoryOwner": {"id": "U_1"}}})
        if "createProjectV2" in q:
            projects_created.append(v["t"]); return self.send({"data": {"createProjectV2": {"projectV2": {"id": "PVT_1", "number": 1, "url": "http://x/p/1"}}}})
        if "linkProjectV2ToRepository" in q: return self.send({"data": {"linkProjectV2ToRepository": {"repository": {"id": "R_1"}}}})
        if "options{ name color" in q: return self.send({"data": {"node": {"options": [{"name": n, "color": "GRAY", "description": ""} for _, n in OPTS]}}})
        if "updateProjectV2Field(" in q: return self.send({"data": {"updateProjectV2Field": {"projectV2Field": {"id": "F_status"}}}})
        if "projectV2(number" in q:
            kind = "organization" if "organization(" in q else "user"
            if kind == "organization": return self.send({"data": {"organization": None}, "errors": [{"message": "no org"}]})
            return self.send({"data": {"user": {"projectV2": {"id": "PVT_1", "title": "Game board", "url": "http://x/p/1",
                "repositories": {"nodes": [{"nameWithOwner": r} for r in linked]},
                "fields": {"nodes": [{}, {"id": "F_status", "name": "Status", "options": [{"id": i, "name": n} for i, n in OPTS]}]}}}}})
        if "items(first" in q:
            nodes = []
            for iid, it in items.items():
                i = issues[it["issue"]]
                nodes.append({"id": iid, "isArchived": False, "fieldValueByName": {"name": it["status"]} if it["status"] else None,
                    "content": {"__typename": "Issue", "id": i["node_id"], "number": i["number"], "title": i["title"], "body": i["body"],
                        "state": i["state"], "url": f"http://x/issues/{i['number']}", "labels": {"nodes": [{"name": l} for l in i["labels"]]},
                        "repository": {"nameWithOwner": REPO}}})
            return self.send({"data": {"node": {"items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}})
        if "updateProjectV2ItemFieldValue" in q:
            items[v["i"]]["status"] = dict(OPTS)[v["o"]]; return self.send({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": v["i"]}}}})
        if "repository(owner" in q:
            r = f"{v['o']}/{v['n']}"
            return self.send({"data": {"repository": {"id": f"R_{r}"} if r == REPO else None}})
        if "linkProjectV2ToRepository" in q:
            r = v["r"][2:]
            if r not in linked: linked.append(r)
            return self.send({"data": {"linkProjectV2ToRepository": {"repository": {"id": v["r"]}}}})
        if "addProjectV2ItemById" in q:
            n = int(v["c"].split("_")[1]); return self.send({"data": {"addProjectV2ItemById": {"item": {"id": f"PVTI_{n}"}}}})
        self.send({"errors": [{"message": "unknown query"}]})

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8787), H).serve_forever()
