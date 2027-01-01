#!/usr/bin/env python3
"""Unit and mock-Forgejo tests for bin/lander."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from mock_forge import MockForgeServer, git, lander

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def clone_and_commit(work: str, bare: str, branch: str, files: dict[str, str], msg: str, base: str | None = None):
    env = {**os.environ, **GIT_ENV}
    if not os.path.isdir(os.path.join(work, ".git")):
        subprocess.run(["git", "clone", "-q", bare, work], env=env, check=True)
        subprocess.run(["git", "-C", work, "config", "user.name", "dev"], env=env, check=True)
        subprocess.run(["git", "-C", work, "config", "user.email", "dev@example.invalid"], env=env, check=True)
    git(work, "fetch", "-q", "origin")
    if base:
        git(work, "checkout", "-q", "-B", branch, f"origin/{base}")
    elif branch in git(work, "branch", "--list").replace("*", "").split():
        git(work, "checkout", "-q", branch)
    else:
        git(work, "checkout", "-q", "-B", branch, "HEAD")
    for k, v in files.items():
        p = os.path.join(work, k)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(v)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", msg)
    git(work, "push", "-q", "origin", f"{branch}:refs/heads/{branch}")
    return git(work, "rev-parse", "HEAD")


def make_repo(srv: MockForgeServer, tmp: str, name: str = "org/app", **cfg_kw):
    mrepo = srv.add_repo(name)
    work = os.path.join(tmp, f"work-{name.replace('/', '_')}")
    os.makedirs(work, exist_ok=True)
    env = {**os.environ, **GIT_ENV}
    subprocess.run(["git", "-C", work, "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(["git", "-C", work, "config", "user.name", "dev"], env=env, check=True)
    subprocess.run(["git", "-C", work, "config", "user.email", "dev@example.invalid"], env=env, check=True)
    subprocess.run(["git", "-C", work, "remote", "add", "origin", mrepo.bare_dir], env=env, check=True)
    with open(os.path.join(work, "README.md"), "w") as f:
        f.write("init\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    cfg = lander.RepoConfig(name, **cfg_kw)
    cache = os.path.join(tmp, "cache")
    os.makedirs(cache, exist_ok=True)
    woken: list[str] = []
    repo = lander.Repo(cfg, srv.make_client(), cache, git_url=mrepo.bare_dir, on_wake=woken.append)
    return mrepo, work, repo, woken


def steps(*names: str) -> list[dict]:
    return [{"name": n, "conclusion": "success"} for n in names]


class TestLander(unittest.TestCase):
    def test_3step_verdict_and_wrapper_job_filtering(self):
        # Synthetic workflow_call wrapper with empty runs_on is ignored.
        self.assertTrue(lander.is_wrapper_job({"runs_on": []}))
        self.assertFalse(lander.is_wrapper_job({"runs_on": ["ubuntu-latest"]}))

        fetches = []
        fetch_log = lambda jid: (fetches.append(jid), "boom detail")[1]

        # pass
        k, _ = lander.classify_job({"id": 1, "status": "success", "steps": [
            {"name": "run", "conclusion": "success"},
            {"name": "verify", "conclusion": "success"},
        ]}, fetch_log)
        self.assertEqual(k, "pass")
        self.assertEqual(fetches, [])

        # fake-pass -> cut (rerun)
        k, d = lander.classify_job({"id": 2, "status": "success", "steps": [
            {"name": "run", "conclusion": "success"},
            {"name": "verify", "conclusion": "failure"},
            {"name": "retryable", "conclusion": "success"},
        ]}, fetch_log)
        self.assertEqual(k, "cut")
        self.assertIn("fake-pass", d)
        self.assertEqual(fetches, [])

        # runner died -> cut (rerun)
        k, d = lander.classify_job({"id": 3, "status": "failure", "steps": [
            {"name": "run", "conclusion": "failure"},
            {"name": "verify", "conclusion": "skipped"},
            {"name": "retryable", "conclusion": "skipped"},
        ]}, fetch_log)
        self.assertEqual(k, "cut")
        self.assertIn("runner died", d)
        self.assertEqual(fetches, [])

        # retryable failure -> cut (rerun)
        k, _ = lander.classify_job({"id": 4, "status": "failure", "steps": [
            {"name": "run", "conclusion": "failure"},
            {"name": "verify", "conclusion": "failure"},
            {"name": "retryable", "conclusion": "success"},
        ]}, fetch_log)
        self.assertEqual(k, "cut")
        self.assertEqual(fetches, [])

        # real failure -> fail AND fetches log tail
        k, d = lander.classify_job({"id": 5, "status": "failure", "steps": [
            {"name": "run", "conclusion": "failure"},
            {"name": "verify", "conclusion": "failure"},
            {"name": "retryable", "conclusion": "failure"},
        ]}, fetch_log)
        self.assertEqual(k, "fail")
        self.assertEqual(d, "boom detail")
        self.assertEqual(fetches, [5])

        # missing 3-step verdict fails closed as cut when require_step_verdict=True
        k, d = lander.classify_job({"id": 6, "status": "success"}, fetch_log)
        self.assertEqual(k, "cut")
        self.assertIn("missing 3-step verdict", d)
        k, _ = lander.classify_job({"id": 7, "status": "success"}, fetch_log, require_step_verdict=False)
        self.assertEqual(k, "pass")
        k, _ = lander.classify_job({"id": 8, "status": "failure"}, fetch_log)
        self.assertEqual(k, "fail")

    def test_in_place_job_rerun_and_wrapper_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            pr = mrepo.create_pr("f1", "main", "add a")

            calls = {"n": 0}
            def on_dispatch(_r, _wf, ref, _sha):
                calls["n"] += 1
                if ref == "lander/main":
                    return [{"name": "check", "status": "success", "steps": [
                        {"name": "run", "conclusion": "success"},
                        {"name": "verify", "conclusion": "success"},
                    ]}]
                return [
                    {"name": "wrapper", "status": "failure", "runs_on": []},
                    {"name": "check", "status": "failure", "steps": [
                        {"name": "run", "conclusion": "failure"},
                        {"name": "verify", "conclusion": "failure"},
                        {"name": "retryable", "conclusion": "success"},
                    ]},
                ]
            mrepo.on_dispatch = on_dispatch
            mrepo.on_job_rerun = lambda _r, _j: (
                "success", "",
                [{"name": "run", "conclusion": "success"}, {"name": "verify", "conclusion": "success"}],
            )

            repo.step()  # dispatch
            repo.step()  # rerun job in-place
            self.assertEqual(len(mrepo.job_reruns), 1)
            self.assertTrue(repo.step())  # lands
            self.assertTrue(mrepo.prs[pr["number"]]["merged"])
            # Every /actions/runs GET included head_sha=
            run_gets = [p for m, p in srv.api_calls if m == "GET" and "/actions/runs?" in p]
            self.assertTrue(all("head_sha=" in p for p in run_gets))

    def test_review_first_returns_pr_to_draft_on_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, review_first=True)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            pr = mrepo.create_pr("f", "main", "WIP: change")
            pr["draft"] = True
            repo.step()
            pr["title"], pr["draft"] = "change", False
            sha2 = clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "2\n"}, "two")
            for _ in range(3):
                repo.step()
            self.assertEqual(mrepo.prs[pr["number"]]["title"], "WIP: change")
            self.assertFalse(mrepo.prs[pr["number"]]["merged"])
            self.assertEqual(mrepo.statuses[sha2][-1]["description"], "draft")

            pr["title"], pr["draft"] = "change", False
            repo.step()
            self.assertTrue(repo.step())
            self.assertTrue(mrepo.prs[pr["number"]]["merged"])

    def test_failed_pr_is_not_run_again_when_main_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "bad", {"b.txt": "1\n"}, "bad", base="main")
            pr = mrepo.create_pr("bad", "main", "bad")
            runs = []

            def dispatch(_r, _wf, ref, _sha):
                runs.append(ref)
                c = "success" if ref == "lander/main" else "failure"
                return [{"name": "check", "status": c, "log": "ci: failed: x\n", "steps": [
                    {"name": n, "conclusion": c} for n in ("run", "verify", "retryable")]}]

            mrepo.on_dispatch = dispatch
            repo.step()
            repo.step()
            clone_and_commit(work, mrepo.bare_dir, "main", {"m.txt": "1\n"}, "main moves", base="main")
            repo.step()
            repo.step()
            self.assertEqual(runs.count(f"lander/{pr['number']}"), 1)

    def test_pr_that_drops_a_required_job_does_not_land(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, required_jobs=("check-denylist",))
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            pr = mrepo.create_pr("f", "main", "f")

            def dispatch(_r, _wf, ref, _sha):
                names = ["check", "check-denylist"] if ref == "lander/main" else ["check"]
                return [{"name": j, "status": "success", "steps": [
                    {"name": n, "conclusion": "success"} for n in ("run", "verify")]} for j in names]

            mrepo.on_dispatch = dispatch
            for _ in range(4):
                repo.step()
            self.assertFalse(mrepo.prs[pr["number"]]["merged"])
            sha = mrepo.prs[pr["number"]]["head"]["sha"]
            self.assertIn("required check check-denylist didn't run", mrepo.statuses[sha][-1]["description"])

            repo.cfg.required_jobs = ("check",)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "2\n"}, "two")
            for _ in range(4):
                repo.step()
            self.assertTrue(mrepo.prs[pr["number"]]["merged"])

    def test_a_skipped_job_only_matters_if_it_is_required_or_nothing_ran(self):
        for jobs, required, lands in (
            ({"check": "success", "needed": "skipped"}, (), True),
            ({"check": "success", "check-denylist": "skipped"}, ("check-denylist",), False),
            ({"check": "skipped", "needed": "skipped"}, (), False),
        ):
            with self.subTest(jobs), tempfile.TemporaryDirectory() as tmp:
                srv = MockForgeServer(tmp)
                mrepo, work, repo, _ = make_repo(srv, tmp, required_jobs=required)
                clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
                n = mrepo.create_pr("f", "main", "f")["number"]
                mrepo.on_dispatch = lambda *_: [
                    {"name": j, "status": st, "steps": steps("run", "verify") if st == "success" else []} for j, st in jobs.items()]
                for _ in range(8):
                    repo.step()
                self.assertEqual(mrepo.prs[n]["merged"], lands)

    def test_options_come_from_main_so_a_pr_cant_drop_its_own_required_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "main", {"ci.toml": '[lander]\nrequired_jobs = ["check-denylist"]\n'}, "rules")
            clone_and_commit(work, mrepo.bare_dir, "f", {"ci.toml": "[lander]\nrequired_jobs = []\n"}, "drop", base="main")
            n = mrepo.create_pr("f", "main", "f")["number"]
            mrepo.on_dispatch = lambda _r, _wf, ref, _sha: [
                {"name": j, "status": "success", "steps": steps("run", "verify")}
                for j in (["check", "check-denylist"] if ref == "lander/main" else ["check"])]
            for _ in range(4):
                repo.step()
            self.assertFalse(mrepo.prs[n]["merged"])
            sha = mrepo.prs[n]["head"]["sha"]
            self.assertIn("required check check-denylist didn't run", mrepo.statuses[sha][-1]["description"])

            clone_and_commit(work, mrepo.bare_dir, "main", {"ci.toml": ""}, "no rules", base="main")
            clone_and_commit(work, mrepo.bare_dir, "g", {"g.txt": "1\n"}, "g", base="main")
            n = mrepo.create_pr("g", "main", "g")["number"]
            for _ in range(4):
                repo.step()
            self.assertTrue(mrepo.prs[n]["merged"])

    def test_bad_options_are_refused_and_can_be_mended(self):
        for bad in ("[lander]\nrequired_job = ['x']\n", "[lander]\nrequired_jobs = 'x'\n", "[lander]\nmax_spec = true\n",
                    "lander = 1\n", "[lander\n"):
            with self.assertRaises(ValueError, msg=bad):
                lander.project_options(bad)
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            mrepo.on_dispatch = lambda *_: [{"name": "check", "status": "success", "steps": steps("run", "verify")}]
            clone_and_commit(work, mrepo.bare_dir, "bad", {"ci.toml": "[lander]\nnope = 1\n"}, "bad", base="main")
            n = mrepo.create_pr("bad", "main", "bad")["number"]
            for _ in range(4):
                repo.step()
            self.assertFalse(mrepo.prs[n]["merged"])
            said = mrepo.statuses[mrepo.prs[n]["head"]["sha"]][-1]
            self.assertEqual((said["status"], said["description"]), ("failure", "ci.toml: unknown option 'nope' in [lander]"))

            clone_and_commit(work, mrepo.bare_dir, "main", {"ci.toml": "[lander]\nnope = 1\n"}, "broken main", base="main")
            clone_and_commit(work, mrepo.bare_dir, "mend", {"ci.toml": "[lander]\n"}, "mend", base="main")
            n = mrepo.create_pr("mend", "main", "mend")["number"]
            for _ in range(4):
                repo.step()
            self.assertTrue(mrepo.prs[n]["merged"])

    def test_reads_options_from_a_fetch_without_file_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "main", {"ci.toml": "[lander]\nmax_spec = 2\n"}, "rules")
            git(mrepo.bare_dir, "config", "uploadpack.allowFilter", "true")
            # An http address makes lander leave out file contents. git reads it from the disk instead.
            repo.url = "http://forge.invalid/app.git"
            os.makedirs(repo.dir)
            repo.git("init", "-q", "--bare")
            repo.git("config", f"url.file://{mrepo.bare_dir}.insteadOf", repo.url)
            repo._fetch_branches(["main"])
            self.assertNotIn(" blob ", repo.git("cat-file", "--batch-all-objects", "--batch-check"))
            repo.fetch()
            self.assertEqual(repo.cfg.max_spec, 2)

    def test_finds_the_repos_it_can_write_to(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            a, b = srv.add_repo("org/a"), srv.add_repo("org/b")
            b.writable = False
            client = srv.make_client()
            repos = {}

            def make(name):
                return lander.Repo(lander.RepoConfig(name), client, tmp, git_url=srv.repos[name].bare_dir)

            lander.find_repos(client, repos, make)
            self.assertEqual(list(repos), ["org/a"])
            kept = repos["org/a"]
            a.default_branch = "trunk"
            b.writable = True
            lander.find_repos(client, repos, make)
            self.assertEqual(sorted(repos), ["org/a", "org/b"])
            self.assertIs(repos["org/a"], kept)
            self.assertEqual(kept.default_branch(), "trunk")
            a.writable = False
            lander.find_repos(client, repos, make)
            self.assertEqual(list(repos), ["org/b"])

    def test_keeps_serving_when_the_repo_list_fails(self):
        class Fake:
            stepped = 0

            def step(self):
                self.stepped += 1

        def discover():
            tries.append(1)
            if len(tries) > 2:
                sched._stop = True
            raise lander.Refused("502")

        tries, fake = [], Fake()
        sched = lander.Scheduler({"org/a": fake}, poll_s=0.05, workers=1, discover=discover)
        sched.run_forever()
        self.assertEqual(list(sched.repos), ["org/a"])
        self.assertGreater(fake.stepped, 0)

    def test_first_pr_brings_the_workflow_and_one_without_it_blocks_nobody(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "without", {"b.txt": "1\n"}, "without", base="main")
            without = mrepo.create_pr("without", "main", "without")["number"]
            clone_and_commit(work, mrepo.bare_dir, "first", {"check.yml": "bad\n"}, "first", base="main")
            first = mrepo.create_pr("first", "main", "first")["number"]

            def dispatch(_r, wf, _ref, sha):
                if wf not in git(mrepo.bare_dir, "ls-tree", "--name-only", sha).split():
                    return None
                how = "failure" if git(mrepo.bare_dir, "show", f"{sha}:{wf}").strip() == "bad" else "success"
                return [{"name": "check", "status": how, "log": "ci: failed: x\n", "steps": [
                    {"name": n, "conclusion": how} for n in ("run", "verify", "retryable")]}]

            def said(n):
                return mrepo.statuses[mrepo.prs[n]["head"]["sha"]][-1]

            mrepo.on_dispatch = dispatch
            for _ in range(4):
                repo.step()
            self.assertIn("no check.yml workflow", said(without)["description"])
            self.assertEqual(said(first)["status"], "failure")

            clone_and_commit(work, mrepo.bare_dir, "first", {"check.yml": "good\n"}, "fixed")
            for _ in range(4):
                repo.step()
            self.assertTrue(mrepo.prs[first]["merged"])
            self.assertFalse(mrepo.prs[without]["merged"])

    def test_unfinished_or_partly_failed_run_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            sha = mrepo.create_pr("f", "main", "f")["head"]["sha"]
            job = {"name": "check", "status": "success", "steps": steps("run", "verify")}
            run = mrepo.add_run("check.yml", "x", sha, [job])
            self.assertEqual(repo.check(sha)["state"], "pass")
            run["status"] = "running"  # a second job has not appeared yet
            self.assertEqual(repo.check(sha)["state"], "busy")
            job.update(status="failure", steps=steps("run", "verify") + [{"name": "upload", "conclusion": "failure"}])
            mrepo.add_run("check.yml", "x", sha, [job])
            self.assertEqual(repo.check(sha)["state"], "fail")

    def test_one_stuck_pr_does_not_stop_the_others(self):
        for trouble in ("no runner", "bad workflow", "merge refused"):
            with self.subTest(trouble), tempfile.TemporaryDirectory() as tmp:
                srv = MockForgeServer(tmp)
                mrepo, work, repo, _ = make_repo(srv, tmp)
                for b in ("stuck", "fine"):
                    clone_and_commit(work, mrepo.bare_dir, b, {f"{b}.txt": "1\n"}, b, base="main")
                    mrepo.create_pr(b, "main", b)
                mrepo.on_dispatch = lambda *_: [{"name": "check", "status": "success", "steps": steps("run", "verify")}]
                real_api, real_check = repo.client.api, repo.check

                def api(method, path, *a, **kw):
                    if trouble == "bad workflow" and path.endswith("/dispatches") and a[0]["ref"] == "lander/1":
                        raise lander.Refused("500 yaml")
                    if trouble == "merge refused" and path.endswith("/pulls/1/merge"):
                        raise lander.Refused("405")
                    return real_api(method, path, *a, **kw)

                def check(sha):
                    info = real_check(sha)
                    if trouble == "no runner" and info["run"] and info["run"]["prettyref"] == "lander/1":
                        info["run"].update(status="waiting", created="2020-01-01T00:00:00Z")
                        info["state"] = "busy"
                    return info

                with mock.patch.object(repo.client, "api", api), mock.patch.object(repo, "check", check), \
                        mock.patch.object(lander.time, "sleep", lambda _s: None):
                    for _ in range(6):
                        repo.step()
                self.assertTrue(mrepo.prs[2]["merged"])
                self.assertFalse(mrepo.prs[1]["merged"])

    def test_a_held_or_upstream_pr_that_cant_start_does_not_stop_the_others(self):
        for base in ("main", "upstream/a"):
            with self.subTest(base), tempfile.TemporaryDirectory() as tmp:
                srv = MockForgeServer(tmp)
                mrepo, work, repo, _ = make_repo(srv, tmp)
                for b in ("upstream/a", "upstream/b"):
                    clone_and_commit(work, mrepo.bare_dir, b, {"u.txt": "0\n"}, "up", base="main")
                clone_and_commit(work, mrepo.bare_dir, "stuck", {"s.txt": "1\n"}, "s", base=base)
                clone_and_commit(work, mrepo.bare_dir, "fine", {"f.txt": "1\n"}, "f", base="upstream/b")
                mrepo.create_pr("stuck", base, "stuck", labels=["hold"] if base == "main" else [])
                fine = mrepo.create_pr("fine", "upstream/b", "fine")
                mrepo.on_dispatch = lambda *_: [{"name": "check", "status": "success", "steps": steps("run", "verify")}]
                real = repo.client.api

                def api(method, path, *a, **kw):
                    if path.endswith("/dispatches") and a[0]["ref"] == "lander/1":
                        raise lander.Refused("500 yaml")
                    return real(method, path, *a, **kw)

                with mock.patch.object(repo.client, "api", api):
                    for _ in range(3):
                        repo.step()
                self.assertEqual(mrepo.ref_sha("refs/heads/upstream/b"), fine["head"]["sha"])
                self.assertIn("Trying again", mrepo.statuses[mrepo.prs[1]["head"]["sha"]][-1]["description"])

    def test_hold_added_at_the_last_moment_and_retry_after_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            pr = mrepo.create_pr("f", "main", "f")
            how = ["failure"]
            job = lambda c: {"name": "check", "status": c, "steps": [
                {"name": n, "conclusion": c} for n in ("run", "verify", "retryable")]}
            mrepo.on_dispatch = lambda _r, _w, ref, _s: [job("success" if ref == "lander/main" else how[0])]
            repo.step()
            repo.step()
            self.assertEqual(mrepo.statuses[pr["head"]["sha"]][-1]["status"], "failure")
            pr["labels"] = [{"id": 1, "name": "hold"}]
            repo.step()
            pr["labels"] = []
            repo.step()
            self.assertEqual(len(mrepo.run_reruns), 1)

            for j in mrepo.jobs.values():
                j.update(job("success"))
            for r in mrepo.runs:
                mrepo._recompute_run_status(r)
            real = repo.check

            def check(sha):
                pr["labels"] = [{"id": 1, "name": "hold"}]  # after the list was read, before landing
                return real(sha)

            with mock.patch.object(repo, "check", check):
                repo.step()
            self.assertFalse(pr["merged"])

    def test_retry_starts_a_new_run_when_the_old_one_cant_be_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            pr = mrepo.create_pr("f", "main", "f")
            how = ["failure"]
            mrepo.refuse_rerun = True
            mrepo.on_dispatch = lambda _r, _w, ref, _s: [{"name": "check", "status": (c := "success" if ref == "lander/main" else how[0]),
                "steps": [{"name": n, "conclusion": c} for n in ("run", "verify", "retryable")]}]
            repo.step()
            repo.step()
            self.assertEqual(mrepo.statuses[pr["head"]["sha"]][-1]["status"], "failure")
            how[0] = "success"
            pr["labels"] = [{"id": 1, "name": "hold"}]
            repo.step()
            self.assertFalse(pr["merged"])
            pr["labels"] = []
            for _ in range(3):
                repo.step()
            self.assertTrue(pr["merged"])

    def test_pr_lands_when_the_check_of_main_cant_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "mend", {"a.txt": "1\n"}, "mend", base="main")
            pr = mrepo.create_pr("mend", "main", "mend")

            def dispatch(_r, _wf, ref, _sha):
                if ref == "lander/main":
                    raise lander.Refused("500 the workflow calls one that is gone")
                return [{"name": "check", "status": "success", "steps": steps("run", "verify")}]

            mrepo.on_dispatch = dispatch
            for _ in range(3):
                repo.step()
            self.assertTrue(pr["merged"])

    def test_two_prs_for_one_upstream_branch_do_not_overwrite_each_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "upstream/fix", {"u.txt": "0\n"}, "up", base="main")
            for b in ("a", "b"):
                clone_and_commit(work, mrepo.bare_dir, b, {f"{b}.txt": "1\n"}, b, base="upstream/fix")
                mrepo.create_pr(b, "upstream/fix", b)
            self.assertEqual([repo.step() for _ in range(4)], [False, True, False, False])
            self.assertEqual(mrepo.ref_sha("refs/heads/upstream/fix"), mrepo.prs[1]["head"]["sha"])

    def test_unreadable_dependencies_do_not_land(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f", {"a.txt": "1\n"}, "one", base="main")
            pr = mrepo.create_pr("f", "main", "one")
            real = repo.client.pages

            def pages(path, *a, **kw):
                if path.endswith("/dependencies"):
                    raise lander.Refused("500")
                return real(path, *a, **kw)

            with mock.patch.object(repo.client, "pages", pages):
                repo.step()
                repo.step()
            self.assertFalse(mrepo.prs[pr["number"]]["merged"])

    def test_cross_repo_dependencies_and_wake_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, woken = make_repo(srv, tmp)
            sha = clone_and_commit(work, mrepo.bare_dir, "dep", {"d.txt": "1\n"}, "dep change", base="main")
            pr = mrepo.create_pr("dep", "main", "dep change")
            mrepo.dependencies[pr["number"]] = [{"number": 9, "state": "open", "repository": {"full_name": "org/other"}}]
            mrepo.blocks[pr["number"]] = [{"number": 3, "state": "open", "repository": {"full_name": "org/downstream"}}]

            repo.step()
            self.assertIn("org/other#9", mrepo.statuses[sha][-1]["description"])

            mrepo.dependencies[pr["number"]][0]["state"] = "closed"
            repo.step()
            self.assertTrue(repo.step())
            self.assertIn("org/downstream", woken)

    def test_protected_head_branch_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, protected_branches=("release-keep",))
            clone_and_commit(work, mrepo.bare_dir, "release-keep", {"r.txt": "1\n"}, "rel", base="main")
            clone_and_commit(work, mrepo.bare_dir, "main", {"m.txt": "1\n"}, "main advance", base="main")
            pr = mrepo.create_pr("release-keep", "main", "promote")

            repo.step()
            self.assertFalse(repo.step())
            self.assertFalse(mrepo.prs[pr["number"]]["merged"])
            self.assertIsNotNone(mrepo.ref_sha("refs/heads/release-keep"))

    def test_broken_base_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "good", {"g.txt": "1\n"}, "good", base="main")
            mrepo.create_pr("good", "main", "good")
            mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [{
                "name": "check", "status": "failure",
                "steps": [
                    {"name": "run", "conclusion": "failure"},
                    {"name": "verify", "conclusion": "failure"},
                    {"name": "retryable", "conclusion": "failure"},
                ],
                "log": "ci: failed: broken base\n",
            }]
            repo.step()
            repo.step()
            sha = mrepo.ref_sha("refs/heads/good")
            self.assertNotEqual(mrepo.statuses[sha][-1]["status"], "failure")
            self.assertIn("main is broken", mrepo.statuses[sha][-1]["description"])

    def test_max_spec_limits_active_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, max_spec=2)
            dispatched = []
            mrepo.on_dispatch = lambda _r, _wf, ref, _sha: (
                dispatched.append(ref),
                [{"name": "check", "status": "running"}],
            )[1]
            for i in range(4):
                clone_and_commit(work, mrepo.bare_dir, f"p{i}", {f"f{i}.txt": "x\n"}, f"p{i}", base="main")
                mrepo.create_pr(f"p{i}", "main", f"p{i}")
            repo.step()
            pr_refs = [r for r in dispatched if r != "lander/main"]
            self.assertEqual(len(pr_refs), 2)

    def test_webhook_hmac_and_ignores_lander_pushes(self):
        import io
        secret = "topsecret"
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            _, _, repo, _ = make_repo(srv, tmp)
            sched = lander.Scheduler({"org/app": repo}, poll_s=60.0, workers=8, webhook_secret=secret)
            sched._dirty.clear()
            handler_cls = sched.make_webhook_handler()
            try:
                def post(event: str, payload: dict, sig: str | None = None):
                    raw = json.dumps(payload).encode()
                    s = sig if sig is not None else hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
                    h = object.__new__(handler_cls)
                    h.path = "/"
                    h.headers = {
                        "Content-Length": str(len(raw)),
                        "X-Forgejo-Event": event,
                        "X-Forgejo-Signature": s,
                    }
                    h.rfile = io.BytesIO(raw)
                    h.wfile = io.BytesIO()
                    status = []
                    h.send_response = status.append
                    h.end_headers = lambda: None
                    h.do_POST()
                    return status[0]

                # Bad signature rejected
                self.assertEqual(post("push", {"ref": "refs/heads/main", "repository": {"full_name": "org/app"}}, sig="bad"), 403)
                self.assertEqual(sched._dirty, set())

                # Own lander/* push ignored
                self.assertEqual(post("push", {"ref": "refs/heads/lander/42", "repository": {"full_name": "org/app"}}), 202)
                self.assertEqual(sched._dirty, set())

                # workflow_job_success wakes repo
                # Forgejo names the repository only inside the run for these.
                for event in ("workflow_job_success", "action_run_success"):
                    sched._dirty.clear()
                    self.assertEqual(post(event, {"action": "x", "run": {"repository": {"full_name": "org/app"}}}), 202)
                    self.assertEqual(sched._dirty, {"org/app"}, event)
            finally:
                sched.stop()

    def test_runner_cache_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            _, _, repo, _ = make_repo(srv, tmp)
            a = repo.online_runner_labels()
            b = repo.online_runner_labels()
            self.assertEqual(a, b)
            calls = [p for m, p in srv.api_calls if "actions/runners" in p]
            self.assertEqual(len(calls), 1)

    def test_runner_list_403_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            mrepo.forbid_runners = True
            clone_and_commit(work, mrepo.bare_dir, "w", {"w.txt": "1\n"}, "waiting pr", base="main")
            mrepo.create_pr("w", "main", "waiting pr")
            mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [
                {"name": "check", "status": "waiting", "runs_on": ["ubuntu-latest"]}
            ]
            repo.step()
            repo.step()
            self.assertIsNone(repo.online_runner_labels())
            calls = [p for m, p in srv.api_calls if "actions/runners" in p]
            self.assertEqual(len(calls), 1)

    def test_preserve_commits_auto_detect_external_author_and_land(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp, internal_author_emails=("internal.example",))
            # Create external author commit on branch ext
            git(work, "checkout", "-q", "-B", "ext", "origin/main")
            git(work, "config", "user.email", "contributor@external.example")
            with open(os.path.join(work, "ext.txt"), "w", encoding="utf-8") as f:
                f.write("external\n")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "external contribution")
            git(work, "push", "-q", "origin", "ext:refs/heads/ext")
            contrib_sha = git(work, "rev-parse", "HEAD")

            # Advance main as internal author so a 2-parent merge commit M is required
            git(work, "config", "user.email", "dev@internal.example")
            base_sha = clone_and_commit(work, mrepo.bare_dir, "main", {"main2.txt": "m\n"}, "main advance", base="main")
            pr = mrepo.create_pr("ext", "main", "external contribution")

            repo.step()
            self.assertTrue(repo.step())
            self.assertTrue(mrepo.prs[pr["number"]]["merged"])
            merged_tip = mrepo.ref_sha("refs/heads/main")
            parents = git(mrepo.bare_dir, "show", "-s", "--format=%P", merged_tip).split()
            self.assertEqual(parents, [base_sha, contrib_sha])
            committer = git(mrepo.bare_dir, "show", "-s", "--format=%ce", merged_tip)
            self.assertNotIn("localhost", committer)

    def test_upstream_checked_publish_supports_rebase_force_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            # Create upstream/fix branch at initial main
            u0 = clone_and_commit(work, mrepo.bare_dir, "upstream/fix", {"u.txt": "0\n"}, "upstream base", base="main")
            sha1 = clone_and_commit(work, mrepo.bare_dir, "feat-up", {"p.txt": "1\n"}, "patch v1", base="upstream/fix")
            pr = mrepo.create_pr("feat-up", "upstream/fix", "upstream patch")

            repo.step()  # dispatch check on sha1
            self.assertTrue(repo.step())  # force-publishes sha1 to upstream/fix
            self.assertEqual(mrepo.ref_sha("refs/heads/upstream/fix"), sha1)
            self.assertFalse(mrepo.prs[pr["number"]]["merged"])

            # Rebase/amend PR branch to a non-FF commit (v2) and verify upstream/fix updates cleanly
            git(work, "checkout", "-q", "-B", "feat-up", u0)
            with open(os.path.join(work, "p.txt"), "w", encoding="utf-8") as f:
                f.write("2\n")
            git(work, "add", "-A")
            git(work, "commit", "-q", "-m", "patch v2")
            git(work, "push", "-q", "--force", "origin", "feat-up:refs/heads/feat-up")
            sha2 = git(work, "rev-parse", "HEAD")

            repo.step()  # dispatch check on sha2
            self.assertTrue(repo.step())  # force-publishes sha2 to upstream/fix
            self.assertEqual(mrepo.ref_sha("refs/heads/upstream/fix"), sha2)

    def test_landing_success_posted_before_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            pr = mrepo.create_pr("f1", "main", "add a")

            repo.step()  # dispatch
            self.assertTrue(repo.step())  # land
            merged_sha = mrepo.prs[pr["number"]]["merge_commit_sha"]
            status_calls = [
                i for i, (m, p) in enumerate(srv.api_calls)
                if m == "POST" and p == f"/api/v1/repos/org/app/statuses/{merged_sha}"
            ]
            merge_idx = next(
                i for i, (m, p) in enumerate(srv.api_calls)
                if m == "POST" and p == f"/api/v1/repos/org/app/pulls/{pr['number']}/merge"
            )
            statuses = mrepo.statuses[merged_sha]
            landing_i = next(
                i for i, s in enumerate(statuses)
                if s["status"] == "success" and s["description"] == "passed, landing"
            )
            self.assertLess(status_calls[landing_i], merge_idx)

    def test_missed_push_is_repeated_without_moving_the_branch_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            pr = mrepo.create_pr("f1", "main", "add a")
            mrepo.on_dispatch = lambda *_: [{"name": "check", "status": "success", "steps": steps("run", "verify")}]
            mrepo.missed_push = clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "2\n"}, "change a")
            seen, real = [], repo.git

            def spy(*args, **kw):
                out = real(*args, **kw)
                if args[0] == "push" and (sha := mrepo.ref_sha("refs/heads/f1")):
                    seen.append(git(mrepo.bare_dir, "show", f"{sha}:a.txt"))
                return out

            with mock.patch.object(repo, "git", spy):
                for _ in range(5):
                    repo.step()
            self.assertTrue(pr["merged"])
            self.assertEqual(set(seen), {"2"})
            self.assertEqual(git(mrepo.bare_dir, "log", "-1", "--format=%an %s", "main"), "dev change a")

    def test_missed_push_of_commits_to_preserve_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            pr = mrepo.create_pr("f1", "main", "add a")
            pr["labels"] = [{"name": "preserve-commits"}]
            mrepo.on_dispatch = lambda *_: [{"name": "check", "status": "success", "steps": steps("run", "verify")}]
            sha = mrepo.missed_push = clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "2\n"}, "change a")
            for _ in range(4):
                repo.step()
            self.assertFalse(pr["merged"])
            self.assertEqual(mrepo.ref_sha("refs/heads/f1"), sha)
            self.assertIn("missed the last push", mrepo.statuses[sha][-1]["description"])

    def test_newest_run_id_is_authoritative(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            sha = clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            old_run = mrepo.add_run("check.yml", "lander/1", sha, [{
                "name": "check",
                "status": "success",
                "steps": [
                    {"name": "run", "conclusion": "success"},
                    {"name": "verify", "conclusion": "success"},
                ],
            }])
            new_run = mrepo.add_run("check.yml", "lander/1", sha, [{
                "name": "check",
                "status": "failure",
                "steps": [
                    {"name": "run", "conclusion": "failure"},
                    {"name": "verify", "conclusion": "failure"},
                    {"name": "retryable", "conclusion": "failure"},
                ],
                "log": "ci: failed: regression on rerun\n",
            }])
            self.assertGreater(new_run["id"], old_run["id"])
            res = repo.check(sha)
            self.assertEqual(res["state"], "fail")
            self.assertEqual(res["run"]["id"], new_run["id"])

    def test_closed_unmerged_pr_raises_refused_in_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            sha = clone_and_commit(work, mrepo.bare_dir, "f1", {"a.txt": "1\n"}, "add a", base="main")
            pr = mrepo.create_pr("f1", "main", "add a")
            mrepo.prs[pr["number"]]["state"] = "closed"
            mrepo.prs[pr["number"]]["merged"] = False
            with mock.patch.object(lander.time, "sleep"):
                with self.assertRaisesRegex(lander.Refused, "closed without merging"):
                    repo.merge(pr, {"Do": "fast-forward-only", "head_commit_id": sha})

    def test_upstream_waits_for_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            u0 = clone_and_commit(work, mrepo.bare_dir, "upstream/fix", {"u.txt": "0\n"}, "base", base="main")
            sha1 = clone_and_commit(work, mrepo.bare_dir, "feat-u", {"u.txt": "1\n"}, "update", base="upstream/fix")
            pr = mrepo.create_pr("feat-u", "upstream/fix", "upstream update")
            mrepo.dependencies[pr["number"]] = [{"number": 42, "state": "open", "repository": {"full_name": "org/dep"}}]

            self.assertFalse(repo.step())
            self.assertIn("waiting on org/dep#42", mrepo.statuses[sha1][-1]["description"])
            self.assertEqual(mrepo.ref_sha("refs/heads/upstream/fix"), u0)

            mrepo.dependencies[pr["number"]][0]["state"] = "closed"
            mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [{
                "name": "check", "status": "success",
                "steps": [{"name": "run", "conclusion": "success"}, {"name": "verify", "conclusion": "success"}],
            }]
            self.assertFalse(repo.step())
            self.assertTrue(repo.step())
            self.assertEqual(mrepo.ref_sha("refs/heads/upstream/fix"), sha1)

    def test_stacked_pr_not_retargeted_when_parent_merge_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "low", {"a.txt": "1\n"}, "low", base="main")
            clone_and_commit(work, mrepo.bare_dir, "high", {"b.txt": "2\n"}, "high", base="low")
            pr1 = mrepo.create_pr("low", "main", "low")
            pr2 = mrepo.create_pr("high", "low", "high")
            mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [{
                "name": "check", "status": "success",
                "steps": [{"name": "run", "conclusion": "success"}, {"name": "verify", "conclusion": "success"}],
            }]
            repo.step()
            with mock.patch.object(repo, "merge", side_effect=lander.Refused("transient 500")):
                repo.step()
            # Stacked PR must still point at `low` when parent merge failed.
            self.assertEqual(mrepo.prs[pr2["number"]]["base"]["ref"], "low")
            # Once merge succeeds, stacked PR retargets to main and `low` is deleted.
            self.assertTrue(repo.step())
            self.assertEqual(mrepo.prs[pr2["number"]]["base"]["ref"], "main")
            self.assertIsNone(mrepo.ref_sha("refs/heads/low"))
            self.assertTrue(mrepo.prs[pr1["number"]]["merged"])

    def test_orphaned_stacked_pr_recovers_after_crash_between_merge_and_retarget(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = MockForgeServer(tmp)
            mrepo, work, repo, _ = make_repo(srv, tmp)
            clone_and_commit(work, mrepo.bare_dir, "low", {"a.txt": "1\n"}, "low", base="main")
            clone_and_commit(work, mrepo.bare_dir, "high", {"b.txt": "2\n"}, "high", base="low")
            pr1 = mrepo.create_pr("low", "main", "low")
            pr2 = mrepo.create_pr("high", "low", "high")
            mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [{
                "name": "check", "status": "success",
                "steps": [{"name": "run", "conclusion": "success"}, {"name": "verify", "conclusion": "success"}],
            }]
            repo.step()
            # Simulate crash immediately after merge succeeds but before retarget runs.
            with mock.patch.object(repo, "_retarget_stacked_prs", side_effect=RuntimeError("crash after merge")):
                with self.assertRaises(RuntimeError):
                    repo.step()
            self.assertTrue(mrepo.prs[pr1["number"]]["merged"])
            self.assertEqual(mrepo.prs[pr2["number"]]["base"]["ref"], "low")
            self.assertIsNotNone(mrepo.ref_sha("refs/heads/low"))
            # Recovery keeps `low` while it has a newer push, and deletes it once that is on main.
            landed = mrepo.ref_sha("refs/heads/low")
            late = clone_and_commit(work, mrepo.bare_dir, "low", {"late.txt": "1\n"}, "late push", base="low")
            heads = repo.fetch(extra_branches={"low"})
            repo._retarget_orphaned_stacked_prs([{**mrepo.prs[pr2["number"]], "base": {"ref": "low", "repo_id": 1}, "head": {"ref": "high", "repo_id": 1}}], heads)
            self.assertEqual(mrepo.ref_sha("refs/heads/low"), late)
            git(mrepo.bare_dir, "update-ref", "refs/heads/low", landed)
            mrepo.prs[pr2["number"]]["base"]["ref"] = "low"
            repo.step()
            self.assertEqual(mrepo.prs[pr2["number"]]["base"]["ref"], "main")
            self.assertIsNone(mrepo.ref_sha("refs/heads/low"))

    def test_crash_at_every_api_call_converges(self):
        """Inject a simulated crash at each successive API call and verify 3 PRs still land."""
        class SimulatedCrash(RuntimeError):
            pass

        for crash_at in range(1, 18):
            with tempfile.TemporaryDirectory() as tmp:
                srv = MockForgeServer(tmp)
                mrepo, work, repo, _ = make_repo(srv, tmp)
                cache = os.path.dirname(repo.dir)
                clone_and_commit(work, mrepo.bare_dir, "p1", {"f1.txt": "1\n"}, "p1", base="main")
                clone_and_commit(work, mrepo.bare_dir, "p2", {"f2.txt": "2\n"}, "p2", base="main")
                clone_and_commit(work, mrepo.bare_dir, "p3", {"f3.txt": "3\n"}, "p3", base="main")
                for idx in (1, 2, 3):
                    mrepo.create_pr(f"p{idx}", "main", f"p{idx}")
                mrepo.on_dispatch = lambda _r, _wf, _ref, _sha: [{
                    "name": "check", "status": "success",
                    "steps": [{"name": "run", "conclusion": "success"}, {"name": "verify", "conclusion": "success"}],
                }]

                calls = {"n": 0, "crashed": False}
                real_api = repo.client.api

                def flaky_api(method, path, body=None):
                    calls["n"] += 1
                    if not calls["crashed"] and calls["n"] == crash_at:
                        calls["crashed"] = True
                        raise SimulatedCrash(f"crash at call {crash_at}")
                    return real_api(method, path, body)

                repo.client.api = flaky_api
                cfg = repo.cfg
                for _ in range(30):
                    try:
                        repo.step()
                    except SimulatedCrash:
                        # Fresh Repo instance simulates process restart after SIGKILL.
                        repo = lander.Repo(cfg, repo.client, cache)
                        repo.url = mrepo.bare_dir
                    if all(mrepo.prs[i]["merged"] for i in (1, 2, 3)):
                        break
                self.assertTrue(
                    all(mrepo.prs[i]["merged"] for i in (1, 2, 3)),
                    f"failed to converge after crash at API call {crash_at}",
                )


if __name__ == "__main__":
    unittest.main()
