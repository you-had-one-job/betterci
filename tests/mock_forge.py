#!/usr/bin/env python3
"""Faithful local Forgejo 17 HTTP + real bare-git test harness."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import threading
import urllib.parse

_LANDER_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "lander"))


def load_lander():
    loader = importlib.machinery.SourceFileLoader("lander", _LANDER_PATH)
    spec = importlib.util.spec_from_loader("lander", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


lander = load_lander()


def git(cwd: str, *args, ok=(0,)):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    p = subprocess.run(["git", "-C", cwd, *args], env=env, capture_output=True, text=True)
    if p.returncode not in ok:
        raise RuntimeError(f"git {args} failed ({p.returncode}): {p.stderr}")
    return p.stdout.strip()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


class MockRepo:
    def __init__(self, full_name: str, bare_dir: str, default_branch: str = "main"):
        self.full_name = full_name
        self.bare_dir = bare_dir
        self.default_branch = default_branch
        self.writable = True
        self.repo_id = abs(hash(full_name)) % 100000 + 1
        os.makedirs(bare_dir, exist_ok=True)
        git(bare_dir, "init", "-q", "--bare", "-b", default_branch)
        self.prs: dict[int, dict] = {}
        self.next_pr = 1
        self.statuses: dict[str, list[dict]] = {}
        self.next_status = 1
        self.runs: dict[int, dict] = {}
        self.jobs: dict[int, dict] = {}
        self.logs: dict[int, str] = {}
        self.next_run = 1
        self.next_job = 1
        self.reviews: dict[int, list[dict]] = {}
        self.dependencies: dict[int, list[dict]] = {}
        self.blocks: dict[int, list[dict]] = {}
        self.forbid_runners = False
        self.runners: list[dict] = [
            {"name": "runner-1", "status": "idle", "labels": ["ubuntu-latest", "ubuntu-24.04"]},
            {"name": "mac-ci-1", "status": "idle", "labels": ["macos-ci"]},
            {"name": "win-ci-1", "status": "idle", "labels": ["windows-ci"]},
        ]
        self.on_dispatch = None
        self.on_job_rerun = None
        self.job_reruns: list[int] = []
        self.run_reruns: list[int] = []
        self.refuse_rerun = False
        self.run_cancels: list[int] = []
        self.log_fetches: list[int] = []
        self.retargets: list[tuple[int, str]] = []
        self.lock = threading.Lock()
        self.crash_after_merge_push = False
        self.missed_push = ""

    def ref_sha(self, ref: str) -> str | None:
        # Read the file: a git process for each ref took most of the tests' time.
        try:
            with open(os.path.join(self.bare_dir, ref), encoding="ascii") as f:
                return f.read().strip()
        except FileNotFoundError:
            return None

    def sync_pr_refs(self):
        for n, pr in self.prs.items():
            sha = self.ref_sha(f"refs/heads/{pr['head']['ref']}")
            if pr["state"] == "open" and sha:
                pr["head"]["sha"] = sha
                if sha != self.missed_push and self.ref_sha(f"refs/pull/{n}/head") != sha:
                    git(self.bare_dir, "update-ref", f"refs/pull/{n}/head", sha)

    def create_pr(self, head: str, base: str, title: str, body: str = "", labels=()):
        with self.lock:
            sha = self.ref_sha(f"refs/heads/{head}")
            base_sha = self.ref_sha(f"refs/heads/{base}")
            if not sha or not base_sha:
                raise RuntimeError(f"missing ref head={head}({sha}) base={base}({base_sha})")
            n = self.next_pr
            self.next_pr += 1
            pr = {
                "number": n,
                "title": title,
                "body": body,
                "draft": bool(re.match(r"^(?:wip:|\[wip\])", title, re.I)),
                "state": "open",
                "merged": False,
                "merged_at": None,
                "merge_commit_sha": None,
                "labels": [{"id": i + 1, "name": l} for i, l in enumerate(labels)],
                "head": {"ref": head, "sha": sha, "repo_id": self.repo_id},
                "base": {"ref": base, "sha": base_sha, "repo_id": self.repo_id},
                "updated_at": now_iso(),
            }
            self.prs[n] = pr
            git(self.bare_dir, "update-ref", f"refs/pull/{n}/head", sha)
            return pr

    def add_run(self, wf: str, ref: str, sha: str, job_specs: list[dict]):
        rid = self.next_run
        self.next_run += 1
        run = {
            "id": rid,
            "workflow_id": wf,
            "prettyref": ref,
            "commit_sha": sha,
            "status": "running",
            "attempt": 1,
            "html_url": f"http://mock/repos/{self.full_name}/actions/runs/{rid}",
        }
        self.runs[rid] = run
        for spec in job_specs:
            jid = self.next_job
            self.next_job += 1
            job = {
                "id": jid,
                "run_id": rid,
                "name": spec["name"],
                "status": spec["status"],
                "attempt": spec.get("attempt", 1),
                "runs_on": spec["runs_on"] if "runs_on" in spec else ["ubuntu-latest"],
                "steps": spec.get("steps", []),
                "html_url": f"http://mock/repos/{self.full_name}/actions/runs/{rid}/jobs/{jid}",
            }
            self.jobs[jid] = job
            self.logs[jid] = spec.get("log", "")
        self._recompute_run_status(rid)
        return run

    def _recompute_run_status(self, rid: int):
        run = self.runs[rid]
        rjobs = [j for j in self.jobs.values() if j["run_id"] == rid and j.get("runs_on")]
        sts = {j["status"] for j in rjobs}
        if sts & {"waiting", "running"}:
            run["status"] = "running"
        elif "failure" in sts:
            run["status"] = "failure"
        elif "cancelled" in sts:
            run["status"] = "cancelled"
        elif sts - {"skipped"} == {"success"}:
            run["status"] = "success"
        else:
            run["status"] = next(iter(sts), "success")


class MockForgeServer:
    def __init__(self, root_dir: str):
        self.root_dir = root_dir
        self.repos: dict[str, MockRepo] = {}
        self.api_calls: list[tuple[str, str]] = []
        self.forbid_unfiltered_runs = True
        self.url = "http://mock-forge"

    def add_repo(self, full_name: str, default_branch: str = "main") -> MockRepo:
        bare = os.path.join(self.root_dir, "bare", full_name.replace("/", "__") + ".git")
        r = MockRepo(full_name, bare, default_branch=default_branch)
        self.repos[full_name] = r
        return r

    def make_client(self):
        server = self

        class MockClient:
            base_url = server.url
            token = "mock-token"

            def api(self, method: str, path: str, body=None, raw: bool = False):
                return server.request(method, f"/api/v1/{path}", body=body, raw=raw)

            def pages(self, path: str, max_pages: int = 20):
                out, n = [], 1
                while n <= max_pages:
                    sep = "&" if "?" in path else "?"
                    got = self.api("GET", f"{path}{sep}limit=50&page={n}")
                    if not got:
                        break
                    out.extend(got)
                    if len(got) < 50:
                        break
                    n += 1
                return out

        return MockClient()

    def request(self, method: str, full_path: str, body=None, raw: bool = False):
        parsed = urllib.parse.urlparse(full_path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        self.api_calls.append((method, full_path))

        def send(code: int, data=None, is_raw: bool = False):
            if code >= 400:
                msg = data if isinstance(data, str) else json.dumps(data)
                raise lander.Refused(f"{code} {msg[:200]}")
            if is_raw or raw:
                return data or ""
            return data

        if path == "/api/v1/user/repos":
            return send(200, [
                {"full_name": r.full_name, "default_branch": r.default_branch, "archived": False, "empty": False,
                 "mirror": False, "permissions": {"push": r.writable}}
                for r in self.repos.values()
            ])

        m = re.match(r"^/api/v1/repos/([^/]+/[^/]+)(/.*)?$", path)
        if not m:
            return send(404, {"message": "not found"})
        rname, rest = m.group(1), m.group(2) or ""
        repo = self.repos.get(rname)
        if not repo:
            return send(404, {"message": "repo not found"})

        with repo.lock:
            repo.sync_pr_refs()

            if rest == "" and method == "GET":
                return send(200, {"full_name": repo.full_name, "default_branch": repo.default_branch})

            if rest == "/pulls" and method == "GET":
                state = qs.get("state", ["open"])[0]
                prs = list(repo.prs.values())
                if state != "all":
                    prs = [p for p in prs if p["state"] == state]
                if qs.get("sort", [""])[0] == "recentupdate":
                    prs.sort(key=lambda p: p["updated_at"], reverse=True)
                page = int(qs.get("page", ["1"])[0])
                limit = int(qs.get("limit", ["50"])[0])
                chunk = prs[(page - 1) * limit : page * limit]
                return send(200, json.loads(json.dumps(chunk)))

            if rest == "/pulls" and method == "POST":
                b = body or {}
                head, base, title = b["head"], b["base"], b["title"]
                sha = repo.ref_sha(f"refs/heads/{head}")
                bsha = repo.ref_sha(f"refs/heads/{base}")
                if not sha or not bsha:
                    return send(404, {"message": "branch not found"})
                n = repo.next_pr
                repo.next_pr += 1
                pr = {
                    "number": n, "title": title, "body": b.get("body", ""),
                    "draft": bool(re.match(r"^(?:wip:|\[wip\])", title, re.I)),
                    "state": "open", "merged": False, "merged_at": None, "merge_commit_sha": None,
                    "labels": [],
                    "head": {"ref": head, "sha": sha, "repo_id": repo.repo_id},
                    "base": {"ref": base, "sha": bsha, "repo_id": repo.repo_id},
                    "updated_at": now_iso(),
                }
                repo.prs[n] = pr
                git(repo.bare_dir, "update-ref", f"refs/pull/{n}/head", sha)
                return send(201, json.loads(json.dumps(pr)))

            if mp := re.fullmatch(r"/pulls/(\d+)", rest):
                n = int(mp.group(1))
                pr = repo.prs.get(n)
                if not pr:
                    return send(404, {"message": "pr not found"})
                if method == "GET":
                    return send(200, json.loads(json.dumps(pr)))
                if method == "PATCH":
                    b = body or {}
                    if "title" in b:
                        pr["title"] = b["title"]
                        pr["draft"] = bool(re.match(r"^(?:wip:|\[wip\])", pr["title"], re.I))
                    if "base" in b:
                        pr["base"]["ref"] = b["base"]
                        repo.retargets.append((n, b["base"]))
                    if "state" in b:
                        pr["state"] = b["state"]
                    pr["updated_at"] = now_iso()
                    return send(200, json.loads(json.dumps(pr)))

            if mp := re.fullmatch(r"/pulls/(\d+)/reviews", rest):
                n = int(mp.group(1))
                return send(200, json.loads(json.dumps(repo.reviews.get(n, []))))

            if mp := re.fullmatch(r"/issues/(\d+)/dependencies", rest):
                n = int(mp.group(1))
                return send(200, json.loads(json.dumps(repo.dependencies.get(n, []))))

            if mp := re.fullmatch(r"/issues/(\d+)/blocks", rest):
                n = int(mp.group(1))
                return send(200, json.loads(json.dumps(repo.blocks.get(n, []))))

            if mp := re.fullmatch(r"/pulls/(\d+)/merge", rest):
                n = int(mp.group(1))
                pr = repo.prs.get(n)
                if not pr or pr["state"] != "open":
                    return send(405, {"message": "pr not open"})
                b = body or {}
                do = b.get("Do")
                base_ref = f"refs/heads/{pr['base']['ref']}"
                head_ref = f"refs/heads/{pr['head']['ref']}"
                if do == "manually-merged":
                    pr["state"] = "closed"
                    pr["merged"] = True
                    pr["merged_at"] = now_iso()
                    pr["merge_commit_sha"] = b.get("MergeCommitID") or pr["head"]["sha"]
                    pr["updated_at"] = now_iso()
                    if b.get("delete_branch_after_merge") and repo.ref_sha(head_ref):
                        git(repo.bare_dir, "update-ref", "-d", head_ref)
                    return send(200, {})
                if do == "fast-forward-only":
                    want = b.get("head_commit_id")
                    pr_ref_sha = repo.ref_sha(f"refs/pull/{n}/head")
                    head_sha = repo.ref_sha(head_ref)
                    base_sha = repo.ref_sha(base_ref)
                    if want and (want != pr_ref_sha or want != head_sha):
                        return send(409, {"message": "head_commit_id mismatch"})
                    rc = subprocess.run(
                        ["git", "-C", repo.bare_dir, "merge-base", "--is-ancestor", base_sha, head_sha],
                        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
                    ).returncode
                    if rc != 0:
                        return send(405, {"message": "not fast-forward"})
                    git(repo.bare_dir, "update-ref", base_ref, head_sha, base_sha)
                    if repo.crash_after_merge_push:
                        repo.crash_after_merge_push = False
                        return send(500, {"message": "simulated mid-merge crash"})
                    pr["state"] = "closed"
                    pr["merged"] = True
                    pr["merged_at"] = now_iso()
                    pr["merge_commit_sha"] = head_sha
                    pr["updated_at"] = now_iso()
                    if b.get("delete_branch_after_merge"):
                        git(repo.bare_dir, "update-ref", "-d", head_ref)
                    return send(200, {})
                return send(400, {"message": f"unsupported Do={do}"})

            if mp := re.fullmatch(r"/commits/([0-9a-f]+)/statuses", rest):
                sha = mp.group(1)
                return send(200, json.loads(json.dumps(list(repo.statuses.get(sha, [])))))

            if mp := re.fullmatch(r"/statuses/([0-9a-f]+)", rest):
                sha = mp.group(1)
                b = body or {}
                st = {
                    "id": repo.next_status,
                    "context": b["context"],
                    "status": b["state"],
                    "description": b.get("description", ""),
                    "target_url": b.get("target_url", ""),
                    "created_at": now_iso(),
                }
                repo.next_status += 1
                repo.statuses.setdefault(sha, []).append(st)
                return send(201, st)

            if rest == "/actions/runners" and method == "GET":
                if repo.forbid_runners:
                    return send(403, {"message": "user should be the owner of the repo"})
                return send(200, {"runners": json.loads(json.dumps(repo.runners))})

            if rest == "/actions/runs" and method == "GET":
                if self.forbid_unfiltered_runs and "head_sha" not in qs:
                    return send(400, {"message": "head_sha query parameter required"})
                runs = list(repo.runs.values())
                if "head_sha" in qs:
                    want = qs["head_sha"][0]
                    runs = [r for r in runs if r["commit_sha"] == want]
                if "workflow_id" in qs:
                    wf = qs["workflow_id"][0]
                    runs = [r for r in runs if r["workflow_id"] == wf]
                return send(200, {"total_count": len(runs), "workflow_runs": json.loads(json.dumps(runs))})

            if mp := re.fullmatch(r"/actions/runs/(\d+)/jobs", rest):
                rid = int(mp.group(1))
                # Omit steps on list endpoint to prove lander fetches single-job detail.
                jobs = [
                    {k: v for k, v in j.items() if k != "steps"}
                    for j in repo.jobs.values()
                    if j["run_id"] == rid
                ]
                return send(200, {"total_count": len(jobs), "jobs": json.loads(json.dumps(jobs))})

            if mp := re.fullmatch(r"/actions/runs/(\d+)/cancel", rest):
                rid = int(mp.group(1))
                repo.run_cancels.append(rid)
                for j in repo.jobs.values():
                    if j["run_id"] == rid and j["status"] in ("waiting", "running"):
                        j["status"] = "cancelled"
                repo._recompute_run_status(rid)
                return send(204, "")

            if mp := re.fullmatch(r"/actions/runs/(\d+)/rerun", rest):
                rid = int(mp.group(1))
                if repo.refuse_rerun:
                    return send(400, {"message": "workflow is invalid"})
                repo.run_reruns.append(rid)
                run = repo.runs[rid]
                run["attempt"] = run.get("attempt", 1) + 1
                for j in repo.jobs.values():
                    if j["run_id"] == rid:
                        j["attempt"] = j.get("attempt", 1) + 1
                        if repo.on_job_rerun:
                            st, lg, steps = repo.on_job_rerun(repo, j)
                            j["status"] = st
                            repo.logs[j["id"]] = lg
                            j["steps"] = steps
                repo._recompute_run_status(rid)
                return send(204, "")

            if mp := re.fullmatch(r"/actions/jobs/(\d+)", rest):
                jid = int(mp.group(1))
                j = repo.jobs.get(jid)
                if not j:
                    return send(404, {"message": "job not found"})
                return send(200, json.loads(json.dumps(j)))

            if mp := re.fullmatch(r"/actions/jobs/(\d+)/logs", rest):
                jid = int(mp.group(1))
                repo.log_fetches.append(jid)
                return send(200, repo.logs.get(jid, ""), is_raw=True)

            if mp := re.fullmatch(r"/actions/jobs/(\d+)/rerun", rest):
                jid = int(mp.group(1))
                j = repo.jobs.get(jid)
                if not j:
                    return send(404, {"message": "job not found"})
                repo.job_reruns.append(jid)
                j["attempt"] = j.get("attempt", 1) + 1
                if repo.on_job_rerun:
                    st, lg, steps = repo.on_job_rerun(repo, j)
                    j["status"] = st
                    repo.logs[jid] = lg
                    j["steps"] = steps
                repo._recompute_run_status(j["run_id"])
                return send(204, "")

            if mp := re.fullmatch(r"/actions/workflows/([^/]+)/dispatches", rest):
                wf = mp.group(1)
                ref = (body or {}).get("ref", "")
                sha = repo.ref_sha(f"refs/heads/{ref}")
                if not sha:
                    return send(404, {"message": f"ref {ref} not found"})
                if repo.on_dispatch:
                    specs = repo.on_dispatch(repo, wf, ref, sha)
                    if specs is None:
                        return send(404, {"message": "workflow not found"})
                else:
                    specs = [{
                        "name": "check",
                        "status": "success",
                        "steps": [
                            {"name": "run", "conclusion": "success"},
                            {"name": "verify", "conclusion": "success"},
                        ],
                    }]
                repo.add_run(wf, ref, sha, specs)
                return send(204, "")

            return send(404, {"message": f"unhandled {method} {rest}"})
