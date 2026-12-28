"""Live Forgejo 17 test harness shared by cases.py and kill.py."""
import datetime
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

URL = os.environ.get("FORGE", "http://localhost:17940")
T0 = time.time()


def tok(u):
    return open(f"/tok/{u}").read().strip()


def api(m, p, d=None, user="dev", raw=False):
    r = urllib.request.Request(
        f"{URL}/api/v1/{p}",
        method=m,
        data=None if d is None else json.dumps(d).encode(),
        headers={"Authorization": "token " + tok(user), "Content-Type": "application/json"},
    )
    try:
        b = urllib.request.urlopen(r, timeout=60).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code} {e.read().decode(errors='replace')[:200]}") from None
    return b.decode(errors="replace") if raw else json.loads(b) if b else None


FORGEJO_CHECK = """on:
  workflow_dispatch:
jobs:
  check:
    runs-on: ci
    steps:
      - name: run
        id: run
        run: |
          rm -f "$RUNNER_TEMP/verdict.json"
          git init -q .
          git -c http.extraHeader="Authorization: token ${{ github.token }}" fetch -q --depth=1 "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" "$GITHUB_SHA"
          git checkout -q FETCH_HEAD
          if ./check; then
            echo '{"verdict":"pass"}' > "$RUNNER_TEMP/verdict.json"
            exit 0
          else
            rc=$?
            echo '{"verdict":"fail"}' > "$RUNNER_TEMP/verdict.json"
            exit $rc
          fi
      - name: verify
        if: steps.run.outcome == 'success'
        run: python3 -c "import json,os,sys; p=os.path.join(os.environ['RUNNER_TEMP'],'verdict.json'); sys.exit(0 if os.path.exists(p) and json.load(open(p)).get('verdict')=='pass' else 1)"
      - name: retryable
        if: failure()
        run: python3 -c "import json,os,sys; p=os.path.join(os.environ['RUNNER_TEMP'],'verdict.json'); v=json.load(open(p)).get('verdict') if os.path.exists(p) else None; sys.exit(1 if v=='fail' else 0)"
"""

CHECK_SCRIPT = """#!/bin/bash
sleep $(cat secs)
for f in bad-*; do [ ! -e "$f" ] || { echo "test_$f failed"; exit 1; }; done
[ ! -e left ] || [ ! -e right ] || { echo "test_pair failed"; exit 1; }
echo "passed"
"""


class Proj:
    def __init__(s, name, secs="2", files=None):
        s.name, s.r, s.d, s.t = f"dev/{name}", f"repos/dev/{name}", f"/work/{name}", {}
        api("POST", "user/repos", {"name": name, "private": True, "default_branch": "main"})
        api(
            "PATCH",
            s.r,
            {
                "allow_fast_forward_only_merge": True,
                "allow_manual_merge": True,
                "autodetect_manual_merge": False,
            },
        )
        api("PUT", f"{s.r}/collaborators/lander", {"permission": "write"})
        api("PUT", f"{s.r}/collaborators/boss", {"permission": "admin"})
        for l in ("hold", "priority", "first", "preserve-commits", "allow-workflow-edit"):
            api("POST", f"{s.r}/labels", {"name": l, "color": "#cc0000"})
        os.makedirs(s.d, exist_ok=True)
        s.git("init", "-qb", "main")
        s.git("remote", "add", "origin", f"http://dev:{tok('dev')}@localhost:17940/{s.name}.git")
        s.write(files or {".forgejo/workflows/check.yml": FORGEJO_CHECK})
        s.write({"check": CHECK_SCRIPT, "secs": secs, "same": "start\n"})
        s.commit("start")
        s.git("push", "-q", "origin", "main")
        # Until Forgejo has recorded this push, it makes the next branch pushed the default one.
        if not until(lambda: not api("GET", s.r)["empty"], 60):
            raise RuntimeError(f"{s.name}: Forgejo never recorded the push to main")
        s.start = s.git("rev-parse", "HEAD")
        api(
            "POST",
            f"{s.r}/branch_protections",
            {
                "rule_name": "main",
                "enable_push": True,
                "enable_push_whitelist": True,
                "push_whitelist_usernames": ["boss"],
                "enable_merge_whitelist": True,
                "merge_whitelist_usernames": ["lander"],
                "block_on_outdated_branch": True,
            },
        )

    def git(s, *a, ok=True):
        r = subprocess.run(
            ["git", "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", *a],
            cwd=s.d,
            capture_output=True,
            text=True,
        )
        if ok and r.returncode:
            raise RuntimeError(r.stderr.replace(tok("dev"), "***").replace(tok("boss"), "***"))
        return r.stdout.strip() if ok else (r.returncode, r.stderr.replace(tok("dev"), "***").strip())

    def write(s, files):
        for f, t in files.items():
            p = f"{s.d}/{f}"
            if t is None:
                os.remove(p)
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "w").write(t)
            os.chmod(p, 0o755 if t.startswith("#!") else 0o644)

    def commit(s, msg):
        s.git("add", "-A")
        s.git("commit", "-q", "--allow-empty", "-m", msg)

    def pr(s, b, *commits, base=None, labels=(), onto="main"):
        s.git("checkout", "-qf", "-B", b, base or s.start)
        s.git("clean", "-qfd")
        for i, f in enumerate(commits):
            s.write(f)
            s.commit(f"{b}: part {i + 1}")
        s.git("push", "-q", "origin", f"HEAD:refs/heads/{b}")

        def new():
            try:
                return api("POST", f"{s.r}/pulls", {"head": b, "base": onto, "title": b})["number"]
            except RuntimeError:
                return None

        pushed = time.time()
        n = until(new, 20, 0.5)
        s.t[n] = pushed
        if labels:
            s.label(n, *labels)
        return n

    def more(s, b, files, *opt):
        s.git("checkout", "-qf", b)
        s.write(files)
        s.commit(f"{b}: more")
        return s.git("push", "-q", *opt, "origin", f"HEAD:refs/heads/{b}", ok=False)

    def outside(s, files, msg="outside: push to main"):
        s.git("fetch", "-q", "origin", "main")
        s.git("checkout", "-qf", "-B", "admin", "FETCH_HEAD")
        s.write(files)
        s.commit(msg)
        s.git("push", "-q", f"http://boss:{tok('boss')}@localhost:17940/{s.name}.git", "HEAD:refs/heads/main")
        return s.git("rev-parse", "HEAD")

    def label(s, n, *l):
        all_labels = {x["name"]: x["id"] for x in api("GET", f"{s.r}/labels")}
        api("POST", f"{s.r}/issues/{n}/labels", {"labels": [all_labels[x] for x in l]}, user="boss")

    def unlabel(s, n, l):
        api(
            "PUT",
            f"{s.r}/issues/{n}/labels",
            {"labels": [x["id"] for x in s.get(n)["labels"] if x["name"] != l]},
            user="boss",
        )

    def get(s, n):
        return api("GET", f"{s.r}/pulls/{n}")

    def says(s, n):
        got = api("GET", f"{s.r}/commits/{s.get(n)['head']['sha']}/statuses?limit=50") or []
        got = [x for x in got if x["context"] == "landing"]
        return max(got, key=lambda x: x["id"])["description"] if got else "(nothing)"

    def runs(s):
        out, p = [], 1
        while got := api("GET", f"{s.r}/actions/runs?limit=50&page={p}")["workflow_runs"]:
            out += got
            p += 1
        return sorted(out, key=lambda r: r["id"])


def until(f, limit=120, every=0.25):
    t = time.time()
    while time.time() - t < limit:
        if x := f():
            return x
        time.sleep(every)
    return None


def when(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
