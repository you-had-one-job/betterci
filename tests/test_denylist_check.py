#!/usr/bin/env python3
"""Tests for the real bin/denylist-scan CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

SCAN_BIN = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "denylist-scan"))
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}

SAMPLE_TOML = """
[[rules]]
id = "private-token"
regex = "SECRET_TOKEN"

[[rules]]
id = "forbidden-domain"
regex = "forbidden\\\\.example"
"""


def git(d: str, *args: str, author_email: str | None = None):
    env = {**os.environ, **GIT_ENV}
    if author_email:
        env["GIT_AUTHOR_EMAIL"] = author_email
        env["GIT_COMMITTER_EMAIL"] = author_email
    subprocess.run(["git", "-C", d, *args], env=env, check=True, capture_output=True, text=True)


def init_repo(d: str, author_email: str = "dev@example.com", msg: str = "init", fname: str = "ok.txt", content: str = "hello\n"):
    git(d, "init", "-q", "-b", "main")
    git(d, "config", "user.name", "Dev")
    git(d, "config", "user.email", author_email)
    with open(os.path.join(d, fname), "w", encoding="utf-8") as f:
        f.write(content)
    git(d, "add", "-A")
    git(d, "commit", "-q", "-m", msg)
    return subprocess.run(
        ["git", "-C", d, "rev-parse", "HEAD"],
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class TestDenylistCheck(unittest.TestCase):
    def _scan(self, repo: str, toml_text: str, *, base: str = "", verdict: str = ""):
        env = {**os.environ, **GIT_ENV, "DENYLIST_CONFIG": toml_text}
        args = [sys.executable, SCAN_BIN, "--repo", repo]
        if base:
            args += ["--base", base]
        if verdict:
            args += ["--verdict", verdict]
        return subprocess.run(args, env=env, capture_output=True, text=True)

    def test_fail_closed_when_config_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            init_repo(tmp)
            verdict = os.path.join(tmp, "v.json")
            r = self._scan(tmp, "", verdict=verdict)
            self.assertEqual(r.returncode, 1)
            with open(verdict, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["verdict"], "fail")

    def test_clean_repo_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            init_repo(tmp)
            verdict = os.path.join(tmp, "v.json")
            r = self._scan(tmp, SAMPLE_TOML, verdict=verdict)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(verdict, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["verdict"], "pass")

    def test_delta_ignores_historical_hit_and_redacts_new_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Historical commit already contains SECRET_TOKEN on base
            base = init_repo(tmp, content="old=SECRET_TOKEN\n", msg="old SECRET_TOKEN")
            # Clean new commit passes delta scan
            with open(os.path.join(tmp, "clean.txt"), "w", encoding="utf-8") as f:
                f.write("clean\n")
            git(tmp, "add", "clean.txt")
            git(tmp, "commit", "-q", "-m", "clean change")
            r_clean = self._scan(tmp, SAMPLE_TOML, base=base)
            self.assertEqual(r_clean.returncode, 0, r_clean.stderr)

            # New commit introducing a hit fails AND does not echo the secret value
            with open(os.path.join(tmp, "leak.txt"), "w", encoding="utf-8") as f:
                f.write("val=SECRET_TOKEN\n")
            git(tmp, "add", "leak.txt")
            git(tmp, "commit", "-q", "-m", "add leak")
            r_leak = self._scan(tmp, SAMPLE_TOML, base=base)
            self.assertEqual(r_leak.returncode, 1)
            self.assertNotIn("SECRET_TOKEN", r_leak.stdout + r_leak.stderr)
            self.assertIn("private-token", r_leak.stderr)

    def test_catches_what_a_later_commit_removes(self):
        for name, content in (("notes.txt", "SECRET_TOKEN\n"), ("SECRET_TOKEN.txt", "x\n")):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                base = init_repo(tmp)
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write(content)
                git(tmp, "add", "-A")
                git(tmp, "commit", "-q", "-m", "add")
                git(tmp, "rm", "-q", name)
                git(tmp, "commit", "-q", "-m", "remove")
                r = self._scan(tmp, SAMPLE_TOML, base=base)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertRegex(r.stderr, r"(?m)^ci: failed: private name in .*commit [0-9a-f]{12} \[rule private-token\]")
                self.assertNotIn("SECRET_TOKEN", r.stderr)

    def test_catches_what_only_a_merge_adds(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = init_repo(tmp)
            git(tmp, "checkout", "-q", "-b", "side")
            git(tmp, "commit", "-q", "--allow-empty", "-m", "side")
            git(tmp, "checkout", "-q", "main")
            git(tmp, "commit", "-q", "--allow-empty", "-m", "main")
            git(tmp, "merge", "-q", "--no-commit", "--no-ff", "side")
            with open(os.path.join(tmp, "ok.txt"), "w", encoding="utf-8") as f:
                f.write("SECRET_TOKEN\n")
            git(tmp, "commit", "-q", "-am", "merge")
            r = self._scan(tmp, SAMPLE_TOML, base=base)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("private name in merge commit", r.stderr)

    def test_the_lists_exceptions_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            init_repo(tmp, author_email="dev@forbidden.example", content="see forbidden.example\n")
            allow = SAMPLE_TOML + '\n[[rules.allowlists]]\nregexTarget = "line"\nregexes = ["see forbidden", "dev@forbidden"]\n'
            r = self._scan(tmp, allow)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_broken_scan_is_neither_a_pass_nor_the_changes_fault(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as fake:
            init_repo(tmp)
            tool = os.path.join(fake, "gitleaks")
            # What gitleaks does when git fails under it, and when it breaks itself.
            for body in ("echo '7:47PM ERR stderr is not empty' >&2; echo '[]'; exit 0", "echo boom >&2; exit 1", "exit 0"):
                with open(tool, "w", encoding="utf-8") as f:
                    f.write(f"#!/bin/sh\n{body}\n")
                os.chmod(tool, 0o755)
                env = {**os.environ, **GIT_ENV, "DENYLIST_CONFIG": SAMPLE_TOML, "PATH": f"{fake}:{os.environ['PATH']}"}
                r = subprocess.run([sys.executable, SCAN_BIN, "--repo", tmp], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 75, r.stderr)

    def test_catches_filename_message_author_and_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            d1 = os.path.join(tmp, "fn")
            os.makedirs(d1)
            init_repo(d1, fname="SECRET_TOKEN.txt", content="also SECRET_TOKEN\n")
            r1 = self._scan(d1, SAMPLE_TOML)
            self.assertEqual(r1.returncode, 1)
            self.assertNotIn("SECRET_TOKEN", r1.stdout + r1.stderr)

            d2 = os.path.join(tmp, "msg")
            os.makedirs(d2)
            init_repo(d2, msg="contains SECRET_TOKEN")
            self.assertEqual(self._scan(d2, SAMPLE_TOML).returncode, 1)

            d3 = os.path.join(tmp, "author")
            os.makedirs(d3)
            init_repo(d3, author_email="dev@forbidden.example")
            self.assertEqual(self._scan(d3, SAMPLE_TOML).returncode, 1)

            d4 = os.path.join(tmp, "tag")
            os.makedirs(d4)
            init_repo(d4)
            git(d4, "tag", "-a", "v1.0", "-m", "contains SECRET_TOKEN")
            self.assertEqual(self._scan(d4, SAMPLE_TOML).returncode, 1)
            # A tag on a commit that an earlier scan passed.
            self.assertEqual(self._scan(d4, SAMPLE_TOML, base="HEAD").returncode, 1)
            git(d4, "tag", "-d", "v1.0")
            self.assertEqual(self._scan(d4, SAMPLE_TOML, base="HEAD").returncode, 0)


if __name__ == "__main__":
    unittest.main()
