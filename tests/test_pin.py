#!/usr/bin/env python3
"""Tests for ci/pin."""
import os
import shutil
import subprocess
import tempfile
import unittest

PIN = os.path.join(os.path.dirname(__file__), "..", "ci", "pin")
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


class TestPin(unittest.TestCase):
    def test_release_needs_workflows_that_run_the_current_code(self):
        with tempfile.TemporaryDirectory() as d:
            def run(*args):
                return subprocess.run(args, cwd=d, env=ENV, capture_output=True, text=True)

            def commit(path, text):
                os.makedirs(os.path.dirname(os.path.join(d, path)), exist_ok=True)
                with open(os.path.join(d, path), "w", encoding="utf-8") as f:
                    f.write(text)
                run("git", "add", "-A")
                run("git", "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "x")
                return run("git", "rev-parse", "HEAD").stdout.strip()

            run("git", "init", "-q")
            shutil.copy(PIN, os.path.join(d, "pin"))
            code = commit("bin/ci", "1")
            for forge in (".forgejo", ".github"):
                commit(f"{forge}/workflows/a.yml", "      - uses: you-had-one-job/betterci@v1\n        with: {}\n")
            self.assertEqual(run("./pin", "--check").returncode, 1)
            self.assertEqual(run("./pin").returncode, 0)
            with open(os.path.join(d, ".github/workflows/a.yml"), encoding="utf-8") as f:
                self.assertEqual(f.read(), f"      - uses: you-had-one-job/betterci@{code}\n        with: {{}}\n")
            commit("docs/x.md", "doesn't matter")
            self.assertEqual(run("./pin", "--check").returncode, 0)
            commit("bin/ci", "2")
            self.assertEqual(run("./pin", "--check").returncode, 1)


if __name__ == "__main__":
    unittest.main()
