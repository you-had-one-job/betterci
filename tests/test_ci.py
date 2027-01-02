#!/usr/bin/env python3
"""Unit and integration tests for bin/ci."""
from __future__ import annotations

import base64
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

CI_BIN = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "ci"))
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def load_ci():
    loader = importlib.machinery.SourceFileLoader("ci_mod", CI_BIN)
    spec = importlib.util.spec_from_loader("ci_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def mk_repo(d: str, files: dict[str, str]):
    os.makedirs(d, exist_ok=True)
    env = {**os.environ, **GIT_ENV}
    subprocess.run(["git", "-C", d, "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(["git", "-C", d, "config", "user.name", "dev"], env=env, check=True)
    subprocess.run(["git", "-C", d, "config", "user.email", "dev@example.invalid"], env=env, check=True)
    for k, v in files.items():
        p = os.path.join(d, k)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(v)
        if k.startswith("ci/check") or k.startswith("ci/fetch"):
            os.chmod(p, 0o755)
    subprocess.run(["git", "-C", d, "add", "-A"], env=env, check=True)
    subprocess.run(["git", "-C", d, "commit", "-q", "-m", "init"], env=env, check=True)


def run_ci(repo: str, extra_env: dict, *args):
    env = {**os.environ, **GIT_ENV, **extra_env}
    return subprocess.run([sys.executable, CI_BIN, *args], cwd=repo, env=env, capture_output=True, text=True)


def mk_fake_engine(bin_dir: str, name: str, script: str):
    p = os.path.join(bin_dir, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write("#!/usr/bin/env python3\n" + script)
    os.chmod(p, 0o755)


class TestCI(unittest.TestCase):
    def test_fail_closed_container_mode_missing_containerfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "proj")
            mk_repo(repo, {"ci/check": "#!/bin/sh\nexit 0\n"})
            verdict = os.path.join(tmp, "verdict.json")
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "container"}, "--verdict", verdict)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("fail-closed", r.stderr)
            with open(verdict, encoding="utf-8") as f:
                v = json.load(f)
            self.assertEqual(v["verdict"], "fail")
            self.assertFalse(v["retryable"])

    def test_blank_command_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "proj")
            mk_repo(repo, {"ci.toml": '[hooks]\ncheck = "  "\n'})
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native"})
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("command to run is empty", r.stderr)

    def test_native_mode_pass_and_child_reap(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "nat")
            pidfile = os.path.join(tmp, "child.pid")
            mk_repo(repo, {"ci/check": f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nexit 0\n"})
            verdict = os.path.join(tmp, "v.json")
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native"}, "--verdict", verdict)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(pidfile, encoding="utf-8") as f:
                child_pid = int(f.read().strip())
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
            self.assertEqual(run_ci(repo, {}, "--assert-pass", verdict).returncode, 0)
            self.assertEqual(run_ci(repo, {}, "--retryable", verdict).returncode, 1)

    def test_native_timeout_and_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "to")
            mk_repo(repo, {
                "ci.toml": 'timeout = 1\n[hooks]\ncheck = "sh -c \'sleep 30\'"\n',
            })
            verdict = os.path.join(tmp, "v.json")
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native", "CI_ATTEMPT": "1"}, "--verdict", verdict)
            self.assertEqual(r.returncode, 124, r.stderr)
            self.assertEqual(run_ci(repo, {}, "--assert-pass", verdict).returncode, 1)
            self.assertEqual(run_ci(repo, {}, "--retryable", verdict).returncode, 0)

            r2 = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native", "CI_ATTEMPT": "2"}, "--verdict", verdict)
            self.assertEqual(r2.returncode, 124, r2.stderr)
            self.assertEqual(run_ci(repo, {}, "--retryable", verdict).returncode, 1)

    def test_ci_toml_targets_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "targets")
            mk_repo(repo, {
                "ci.toml": (
                    '[hooks]\ncheck = "sh -c \'echo main-check\'"\n'
                    '[targets.fast]\ncheck = "sh -c \'echo fast-target\'"\n'
                    '[release]\nbuild = "sh -c \'echo rel-build\'"\n'
                    'verify = "sh -c \'echo rel-verify\'"\n'
                    'publish = "sh -c \'echo rel-publish\'"\n'
                ),
            })
            env = {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native"}
            r = run_ci(repo, env, "check", "fast")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("fast-target", r.stdout)
            for stage in ("build", "verify", "publish"):
                rs = run_ci(repo, env, "release", stage)
                self.assertEqual(rs.returncode, 0, rs.stderr)
                self.assertIn(f"rel-{stage}", rs.stdout)

    def test_junit_xml_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "junit")
            xml = (
                '<testsuite tests="3" failures="1">'
                '<testcase classname="pkg" name="ok1" time="0.1"/>'
                '<testcase classname="pkg" name="slow" time="2.5"/>'
                '<testcase classname="pkg" name="bad" time="0.5"><failure message="boom"/></testcase>'
                '</testsuite>'
            )
            mk_repo(repo, {
                "ci.toml": f'[hooks]\ncheck = "sh -c \'cat > $CI_REPORTS/out.xml; exit 0\'"\n',
            })
            # Write XML via script file to avoid shell quoting noise
            with open(os.path.join(repo, "emit.sh"), "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\ncat <<'EOF' > \"$CI_REPORTS/out.xml\"\n{xml}\nEOF\n")
            os.chmod(os.path.join(repo, "emit.sh"), 0o755)
            with open(os.path.join(repo, "ci.toml"), "w", encoding="utf-8") as f:
                f.write('[hooks]\ncheck = "./emit.sh"\n')
            subprocess.run(["git", "-C", repo, "add", "-A"], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "emit"], env={**os.environ, **GIT_ENV}, check=True)
            summary = os.path.join(tmp, "summary.md")
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native", "GITHUB_STEP_SUMMARY": summary})
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(summary, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("Total: 3 | Passed: 2 | Failed: 1", text)
            self.assertIn("`pkg.bad`", text)
            self.assertIn("`pkg.slow` (2.50s)", text)

    def test_container_invariants_with_fake_podman(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "bin")
            os.makedirs(bin_dir)
            fd_log = os.path.join(tmp, "fds.json")
            argv_log = os.path.join(tmp, "argv.json")
            fake = f"""
import json, os, sys
args = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "pass")
if args[0] == "image" and args[1] == "inspect":
    if mode in ("pull_missing", "bad_recipe", "net_err", "auth_fallback"):
        sys.exit(1)
    print("sha256:abcdef1234567890")
    sys.exit(0)
if args[0] == "pull":
    assert args[1] == "-q" and len(args) == 3, args  # podman 4 has no --policy
    if mode == "pull_missing":
        print("Error: manifest unknown", file=sys.stderr); sys.exit(125)
    if mode == "auth_fallback":
        print("Error: 403 Forbidden", file=sys.stderr); sys.exit(125)
    print("sha256:abcdef1234567890")
    sys.exit(0)
if args[0] == "build":
    if mode == "bad_recipe":
        print("Error: STEP failed", file=sys.stderr); sys.exit(1)
    if mode == "net_err":
        print("Error: connection refused", file=sys.stderr); sys.exit(1)
    iid = args[args.index("--iidfile") + 1]  # Docker replaces this file instead of writing to it
    open(iid + ".new", "w").write("sha256:1111222233334444")
    os.replace(iid + ".new", iid)
    sys.exit(0)
if args[0] == "tag":
    assert args[1], args
    sys.exit(0)
if args[0] == "push":
    assert len(args) == 3 and args[1] == "-q", args
    sys.exit(0)
if args[0] == "inspect":
    print("true" if mode == "oom" else "false")
    sys.exit(0)
if args[0] == "rm":
    if mode == "rm_fails":
        print("rm timed out", file=sys.stderr); sys.exit(1)
    sys.exit(0)
if args[0] == "run":
    assert "--init" in args
    assert "--rm" not in args
    open({argv_log!r}, "w").write(json.dumps(args))
    leaked = []
    for fd in range(3, 64):
        try:
            os.fstat(fd)
            leaked.append(fd)
        except OSError:
            pass
    open({fd_log!r}, "w").write(json.dumps(leaked))
    box = next(a[:-4] for a in args if a.endswith(":/ci"))
    if mode in ("pass", "rm_fails", "auth_fallback"):
        open(f"{{box}}/result", "w").write("0\\n")
        sys.exit(0)
    if mode in ("oom", "cut"):
        sys.exit(137)
sys.exit(0)
"""
            mk_fake_engine(bin_dir, "podman", fake)
            repo = os.path.join(tmp, "cont")
            mk_repo(repo, {
                "ci/Containerfile": "FROM alpine:3.20\n",
                "ci.toml": 'capabilities = ["NET_ADMIN"]\n[hooks]\ncheck = "ci/check"\n',
                "ci/check": "#!/bin/sh\nexit 0\n",
            })
            home = os.path.join(tmp, "home")
            base_env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CI_HOME": home, "CI_MODE": "container", "CI_ENGINE": "podman"}

            r = run_ci(repo, {**base_env, "FAKE_MODE": "pass"})
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(fd_log, encoding="utf-8") as f:
                self.assertEqual(json.load(f), [])
            with open(argv_log, encoding="utf-8") as f:
                run_args = json.load(f)
            self.assertIn("--cap-add", run_args)
            self.assertIn("NET_ADMIN", run_args)
            self.assertTrue(os.listdir(os.path.join(home, "used")))

            self.assertEqual(run_ci(repo, {**base_env, "FAKE_MODE": "oom"}).returncode, 1)
            self.assertEqual(run_ci(repo, {**base_env, "FAKE_MODE": "cut"}).returncode, 75)
            self.assertEqual(run_ci(repo, {**base_env, "FAKE_MODE": "rm_fails"}).returncode, 0)
            self.assertEqual(run_ci(repo, {**base_env, "FAKE_MODE": "bad_recipe"}).returncode, 1)
            self.assertEqual(run_ci(repo, {**base_env, "FAKE_MODE": "net_err"}).returncode, 75)
            self.assertEqual(run_ci(repo, {**base_env, "CI_REGISTRY": "ghcr.io/org", "FAKE_MODE": "auth_fallback"}).returncode, 0)

            with open(os.path.join(repo, "ci.toml"), "a", encoding="utf-8") as f:
                f.write('[release]\nbuild = "true"\n')
            tag = {**base_env, "GITHUB_REF_NAME": "v1.2.3", "GITHUB_TOKEN": "hidden", "CI_DIST": os.path.join(tmp, "dist")}
            self.assertEqual(run_ci(repo, tag, "release", "build").returncode, 0)
            with open(argv_log, encoding="utf-8") as f:
                run_args = json.load(f)
            self.assertIn("GITHUB_REF_NAME", run_args)
            self.assertNotIn("GITHUB_TOKEN", run_args)

    def test_tools_publishes_only_a_missing_image_and_hides_the_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, log, repo = (os.path.join(tmp, n) for n in ("bin", "log", "proj"))
            os.makedirs(bin_dir)
            fake = f"""
import os, sys
args = sys.argv[1:]
if args[:2] == ["manifest", "inspect"]:
    sys.exit("no such manifest: " + args[2] if os.environ.get("MISSING") else 0)
auth = open(args[args.index("--authfile") + 1]).read() if "--authfile" in args else ""
open({log!r}, "a").write(f"{{' '.join(args)}} token={{'REGISTRY_TOKEN' in os.environ}} auth={{len(auth) > 20}}\\n")
"""
            for name in ("docker", "buildah"):
                mk_fake_engine(bin_dir, name, fake)
            mk_repo(repo, {"ci/Containerfile": "FROM x\n", "ci/check": "#!/bin/sh\n"})
            out_file = os.path.join(tmp, "out")
            base = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CI_HOME": os.path.join(tmp, "home"), "GITHUB_REPOSITORY": "Me/App",
                    "GITHUB_SERVER_URL": "http://127.0.0.1:1", "GITHUB_OUTPUT": out_file, "REGISTRY_USER": "bot", "REGISTRY_TOKEN": "hidden"}

            r = run_ci(repo, base, "tools")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stdout, r"^127\.0\.0\.1:1/me/app/tools:[0-9a-f]{16}-")
            with open(out_file, encoding="utf-8") as f:
                self.assertEqual(f.read(), f"image={r.stdout}")
            self.assertFalse(os.path.exists(log))

            r = run_ci(repo, {**base, "MISSING": "1"}, "tools")
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(log, encoding="utf-8") as f:
                build, push = f.read().splitlines()
            self.assertIn(" bud ", build)
            self.assertIn("token=False auth=False", build)
            self.assertIn(" push ", push)
            self.assertIn("auth=True", push)
            self.assertNotIn("hidden", r.stdout + r.stderr)

            r = run_ci(repo, {**base, "MISSING": "1", "REGISTRY_TOKEN": ""}, "tools")
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("forks", r.stderr)

            with open(os.path.join(repo, "ci.toml"), "w", encoding="utf-8") as f:
                f.write('image = "docker.io/library/python:3.15"\n')
            self.assertEqual(run_ci(repo, {**base, "MISSING": "1"}, "tools").stdout, "docker.io/library/python:3.15\n")

    def test_the_tools_image_depends_on_its_recipe_and_inputs_alone(self):
        ci_mod = load_ci()
        with tempfile.TemporaryDirectory() as tmp:
            def write(name, text):
                os.makedirs(os.path.dirname(os.path.join(tmp, name)), exist_ok=True)
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write(text)

            def key():
                return ci_mod.image_key(tmp, "ci/Containerfile", ["lock/a", "deps"])

            for name in ("ci/Containerfile", "ci/check", "lock/a", "deps/x/y"):
                write(name, "1")
            first = key()
            with ci_mod.image_context(tmp, "ci/Containerfile", ["lock/a", "deps"]) as ctx:
                seen = sorted(os.path.relpath(os.path.join(c, n), ctx) for c, _, names in os.walk(ctx) for n in names)
            self.assertEqual(seen, ["ci/Containerfile", "deps/x/y", "lock/a"])
            write("ci/check", "2")
            self.assertEqual(key(), first)
            for name in ("ci/Containerfile", "lock/a", "deps/x/y"):
                write(name, "2")
                self.assertNotEqual(key(), first, name)
                write(name, "1")

    def test_the_forge_names_its_registry_and_keeps_ten_images(self):
        ci_mod = load_ci()
        tags = [f"{i:016x}-x86_64" for i in range(12)]
        packages = [{"name": "app/tools", "version": t, "created_at": f"2026-01-{i + 1:02d}T00:00:00Z"} for i, t in enumerate(tags)]
        packages += [{"name": "app/tools", "version": "keep-me", "created_at": "2020-01-01T00:00:00Z"},
                     {"name": "other-app/tools", "version": tags[0], "created_at": "2020-01-01T00:00:00Z"}]
        deleted = []

        class Forge(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v2/":
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Bearer realm="https://public.example/v2/token",service="x"')
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(packages).encode())

            def do_DELETE(self):
                deleted.append(self.path)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), Forge) as srv:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            forge = f"http://127.0.0.1:{srv.server_port}"
            ci_mod.drop_old_tools(forge, "me/app", "bot", "hidden")
            host = ci_mod.registry_host(forge)
            srv.shutdown()
        self.assertEqual(deleted, [f"/api/v1/packages/me/container/app%2Ftools/{t}" for t in (tags[1], tags[0])])
        self.assertEqual(host, "public.example")

    @unittest.skipUnless(sys.platform == "linux", "needs Linux namespaces")
    def test_job_mode_has_localhost_and_no_other_network(self):
        check = """#!/usr/bin/env python3
import socket
s = socket.create_server(("127.0.0.1", 0)); socket.create_connection(s.getsockname(), 5)
assert [n for _, n in socket.if_nameindex()] == ["lo"], socket.if_nameindex()
"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "proj")
            mk_repo(repo, {"ci/check": check})
            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "job"})
            if "can't turn the network off" in r.stderr:
                self.skipTest("this machine allows no user namespaces")
            self.assertEqual(r.returncode, 0, r.stderr)
            mk_repo(repo, {"ci.toml": 'capabilities = ["NET_ADMIN"]\n'})
            self.assertEqual(run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "job"}).returncode, 1)

    def test_mounts_allowlist_scrubbed_env_and_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = os.path.join(tmp, "mnt")
            fixture_dir = os.path.join(tmp, "re-roots-data")
            os.makedirs(fixture_dir)
            with open(os.path.join(fixture_dir, "marker.txt"), "w", encoding="utf-8") as f:
                f.write("ok\n")
            mk_repo(repo, {
                "ci.toml": (
                    '[hooks]\n'
                    'check = "sh -c \'test -z $GITHUB_TOKEN$FORGEJO_TOKEN$ACTIONS_RUNTIME_TOKEN$DEPLOY_TOKEN\'"\n'
                    'deploy = "sh -c \'test -n $GITHUB_TOKEN && test -n $DEPLOY_TOKEN && echo deployed\'"\n'
                    '[release]\n'
                    'build = "sh -c \'echo built > $CI_DIST/out.bin\'"\n'
                ),
            })
            base_env = {
                "CI_HOME": os.path.join(tmp, "home"),
                "CI_MODE": "native",
                "GITHUB_TOKEN": "secret-tok",
                "FORGEJO_TOKEN": "secret-tok",
                "ACTIONS_RUNTIME_TOKEN": "run-tok",
                "DEPLOY_TOKEN": "dep-tok",
            }
            # Native checks see no token
            r_ok = run_ci(repo, base_env, "check")
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

            # deploy hook keeps publish env
            r_dep = run_ci(repo, base_env, "deploy")
            self.assertEqual(r_dep.returncode, 0, r_dep.stderr)
            self.assertIn("deployed", r_dep.stdout)

            # release build populates CI_DIST; optional verify/publish skip cleanly when unset
            dist = os.path.join(tmp, "dist")
            r_bld = run_ci(repo, {**base_env, "CI_DIST": dist}, "release", "build")
            self.assertEqual(r_bld.returncode, 0, r_bld.stderr)
            self.assertTrue(os.path.isfile(os.path.join(dist, "out.bin")))
            self.assertEqual(run_ci(repo, {**base_env, "CI_DIST": dist}, "release", "verify").returncode, 0)
            self.assertEqual(run_ci(repo, {**base_env, "CI_DIST": dist}, "release", "publish").returncode, 0)

            # Named mounts fail closed when unallowlisted AND in native mode (no RO enforcement)
            mnt_repo = os.path.join(tmp, "mnt-ro")
            mk_repo(mnt_repo, {
                "ci.toml": 'mounts = ["re-roots"]\n[hooks]\ncheck = "true"\n',
            })
            r_deny = run_ci(mnt_repo, base_env, "check")
            self.assertEqual(r_deny.returncode, 1)
            self.assertIn("not allowlisted", r_deny.stderr)
            allow_env = {**base_env, "CI_DATA_MOUNTS": f"re-roots={fixture_dir}:ro"}
            r_native_mnt = run_ci(mnt_repo, allow_env, "check")
            self.assertEqual(r_native_mnt.returncode, 1)
            self.assertIn("container mode", r_native_mnt.stderr)

    def test_ci_pr_fetches_lander_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = os.path.join(tmp, "origin.git")
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], env={**os.environ, **GIT_ENV}, check=True)
            repo = os.path.join(tmp, "work")
            mk_repo(repo, {"ci/check": "#!/bin/sh\ntest -f marker\n"})
            subprocess.run(["git", "-C", repo, "remote", "add", "origin", origin], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "main"], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "feat"], env={**os.environ, **GIT_ENV}, check=True)
            with open(os.path.join(repo, "marker"), "w", encoding="utf-8") as f:
                f.write("ok\n")
            subprocess.run(["git", "-C", repo, "add", "marker"], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "add marker"], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "push", "-q", "origin", "HEAD:refs/heads/lander/42"], env={**os.environ, **GIT_ENV}, check=True)
            subprocess.run(["git", "-C", repo, "checkout", "-q", "main"], env={**os.environ, **GIT_ENV}, check=True)

            r = run_ci(repo, {"CI_HOME": os.path.join(tmp, "home"), "CI_MODE": "native"}, "pr", "42")
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_ci_init_and_concurrent_cache_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty")
            mk_repo(empty, {"README.md": "hi\n"})
            self.assertEqual(run_ci(empty, {"CI_HOME": os.path.join(tmp, "home")}, "init").returncode, 0)
            self.assertTrue(os.path.isfile(os.path.join(empty, "ci.toml")))
            self.assertTrue(os.path.isfile(os.path.join(empty, "ci", "Containerfile")))
            self.assertTrue(os.path.isfile(os.path.join(empty, ".forgejo", "workflows", "check.yml")))
            self.assertFalse(os.path.exists(os.path.join(empty, ".github", "workflows", "check.yml")))
            self.assertEqual(run_ci(empty, {"CI_HOME": os.path.join(tmp, "home")}, "init", "--public").returncode, 0)
            self.assertTrue(os.path.isfile(os.path.join(empty, ".github", "workflows", "check.yml")))

            repo = os.path.join(tmp, "nat")
            mk_repo(repo, {"ci/check": "#!/bin/sh\necho x > \"$XDG_CACHE_HOME/f$$\"\nsleep 0.05\nexit 0\n"})
            home = os.path.join(tmp, "home_rot")
            exits = []
            def worker():
                exits.append(run_ci(repo, {"CI_HOME": home, "CI_MODE": "native", "CI_CACHE_KB": "0", "GITHUB_REPOSITORY": ""}).returncode)
            ts = [threading.Thread(target=worker) for _ in range(8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(exits, [0] * 8)
            leftover = [x for x in os.listdir(os.path.join(home, "nat")) if x.startswith("run-")]
            self.assertEqual(leftover, [])

    def test_bounded_tool_image_eviction(self):
        ci_mod = load_ci()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "bin")
            os.makedirs(bin_dir)
            rmi_log = os.path.join(tmp, "rmi.log")
            fake = f"""
import sys
args = sys.argv[1:]
if args[0] == "rmi":
    with open({rmi_log!r}, "a", encoding="utf-8") as f:
        f.write(" ".join(args) + "\\n")
sys.exit(0)
"""
            mk_fake_engine(bin_dir, "podman", fake)
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", "CI_MAX_IMAGES": "2"}):
                for i in (1, 2, 3):
                    ci_mod.record_image_use("podman", tmp, "proj", f"tag{i}", f"localhost/tools:tag{i}", prune=True)
                    time.sleep(0.02)
            with open(rmi_log, encoding="utf-8") as f:
                removed = f.read().splitlines()
            self.assertEqual(removed, ["rmi localhost/tools:tag1"])
            remaining = sorted(os.listdir(os.path.join(tmp, "used", "proj")))
            self.assertEqual(remaining, ["tag2", "tag3"])

    def test_origin_prefix_and_linux_target_fallback(self):
        ci_mod = load_ci()
        self.assertEqual(
            ci_mod._origin_prefix("https://forge.example.invalid/org/repo.git"),
            "https://forge.example.invalid/",
        )
        self.assertEqual(
            ci_mod._origin_prefix("http://127.0.0.1:3000/org/repo.git"),
            "http://127.0.0.1:3000/",
        )
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "ci.toml"), "w", encoding="utf-8") as f:
                f.write('[hooks]\ncheck = "ci/check"\n')
            cfg = ci_mod.load_config(tmp, target="linux")
            self.assertEqual(cfg["check"], "ci/check")
            with self.assertRaises(ValueError):
                ci_mod.load_config(tmp, target="nonexistent")

    def test_deploy_token_and_env_forwarded_only_on_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = os.path.join(tmp, "bin")
            os.makedirs(bin_dir)
            argv_log = os.path.join(tmp, "argv.json")
            fake = f"""
import json, os, sys
args = sys.argv[1:]
if args[0] == "image" and args[1] == "inspect":
    print("sha256:abcdef1234567890")
    sys.exit(0)
if args[0] == "run":
    with open({argv_log!r}, "w", encoding="utf-8") as f:
        json.dump(args, f)
    box = next(a[:-4] for a in args if a.endswith(":/ci"))
    with open(f"{{box}}/result", "w", encoding="utf-8") as f:
        f.write("0\\n")
    sys.exit(0)
sys.exit(0)
"""
            mk_fake_engine(bin_dir, "podman", fake)
            repo = os.path.join(tmp, "dep")
            mk_repo(repo, {
                "ci/Containerfile": "FROM alpine:3.20\n",
                "ci.toml": '[hooks]\ncheck = "ci/check"\ndeploy = "ci/deploy"\n',
                "ci/check": "#!/bin/sh\nexit 0\n",
                "ci/deploy": "#!/bin/sh\nexit 0\n",
            })
            base_env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "CI_HOME": os.path.join(tmp, "home"),
                "CI_MODE": "container",
                "CI_ENGINE": "podman",
                "DEPLOY_TOKEN": "dep-secret",
                "DEPLOY_ENV": "staging",
            }
            r_chk = run_ci(repo, base_env, "check")
            self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
            with open(argv_log, encoding="utf-8") as f:
                chk_args = json.load(f)
            self.assertNotIn("DEPLOY_TOKEN", chk_args)
            self.assertFalse(any(a.startswith("DEPLOY_TOKEN=") for a in chk_args))
            self.assertNotIn("DEPLOY_ENV", chk_args)

            r_dep = run_ci(repo, base_env, "deploy")
            self.assertEqual(r_dep.returncode, 0, r_dep.stderr)
            with open(argv_log, encoding="utf-8") as f:
                dep_args = json.load(f)
            # Passed by variable name only so secret values never appear in process argv.
            self.assertIn("DEPLOY_TOKEN", dep_args)
            self.assertIn("DEPLOY_ENV", dep_args)
            self.assertFalse(any("dep-secret" in a for a in dep_args))

    def test_parse_cmd_windows_quote_stripping(self):
        ci_mod = load_ci()
        with mock.patch.object(ci_mod, "IS_WINDOWS", True):
            self.assertEqual(
                ci_mod.parse_cmd('cmd.exe /c "echo hello" \'world\''),
                ["cmd.exe", "/c", "echo hello", "world"],
            )


class TestReports(unittest.TestCase):
    CHECK = '#!/bin/sh\nmkdir "$CI_REPORTS/shots"; echo pixels >"$CI_REPORTS/shots/a.png"; exit %d\n'

    def check(self, d, rc, extra):
        repo = os.path.join(d, "r")
        mk_repo(repo, {"ci/check": self.CHECK % rc})
        return run_ci(repo, {"CI_HOME": os.path.join(d, "home"), "CI_MODE": "native", "RUNNER_TEMP": d, "GITHUB_ACTIONS": "true", **extra}, "check")

    def forge(self, seen, fail=False):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.command, self.path.rsplit("/", 1)[1], self.headers.get("Authorization"), body))
                self.send_response(500 if fail else 201)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "signedUploadUrl": f"http://127.0.0.1:{self.server.server_port}/Upload?sig=x"}).encode())

            do_PUT = do_POST

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        claims = base64.urlsafe_b64encode(b'{"scp": "Actions.Results:21:49"}').decode().rstrip("=")
        return {"GITHUB_SERVER_URL": "https://forge.example", "ACTIONS_RUNTIME_TOKEN": f"h.{claims}.s", "ACTIONS_RESULTS_URL": f"http://127.0.0.1:{srv.server_port}"}

    def test_forgejo_gets_the_reports_of_a_failed_check(self):
        seen = []
        with tempfile.TemporaryDirectory() as d:
            r = self.check(d, 3, self.forge(seen))
            self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual([(m, p) for m, p, _, _ in seen], [("POST", "CreateArtifact"), ("PUT", "Upload?sig=x&comp=block"), ("POST", "FinalizeArtifact")])
        create, upload, finish = (x[3] for x in seen)
        self.assertEqual(json.loads(create)["name"], "reports-linux")
        self.assertEqual(json.loads(finish)["workflow_run_backend_id"], "21")
        self.assertEqual(json.loads(finish)["size"], str(len(upload)))
        self.assertIsNone(seen[1][2], "the signed address needs no token")
        with zipfile.ZipFile(io.BytesIO(upload)) as z:
            self.assertEqual(z.read("shots/a.png"), b"pixels\n")

    def test_a_refused_upload_does_not_change_the_result(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.check(d, 3, self.forge([], fail=True))
            self.assertEqual(r.returncode, 1)
            self.assertIn("could not keep the reports", r.stderr)

    def test_github_finds_them_in_a_folder_and_only_after_a_failure(self):
        for rc in (0, 3):
            with self.subTest(rc), tempfile.TemporaryDirectory() as d:
                self.check(d, rc, {"GITHUB_SERVER_URL": "https://github.com"})
                self.assertEqual(os.path.exists(os.path.join(d, "betterci-reports", "shots", "a.png")), rc != 0)


class TestNeeds(unittest.TestCase):
    def test_forgejo_carries_the_files(self):
        ci = load_ci()
        stored = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.command == "PUT":
                    stored["zip"] = body
                self.send_response(200)
                self.end_headers()
                here = f"http://127.0.0.1:{self.server.server_port}/file?"
                self.wfile.write(stored["zip"] if self.command == "GET" else json.dumps({"signedUploadUrl": here, "signedUrl": here}).encode())

            do_GET = do_PUT = do_POST = answer

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        claims = base64.urlsafe_b64encode(b'{"scp": "Actions.Results:21:49"}').decode().rstrip("=")
        on = {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "https://forge.example", "ACTIONS_RUNTIME_TOKEN": f"h.{claims}.s", "ACTIONS_RESULTS_URL": f"http://127.0.0.1:{srv.server_port}"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, on):
            one = os.path.join(d, "one")
            os.makedirs(os.path.join(one, "out"))
            with open(os.path.join(one, "out", "prog"), "w", encoding="utf-8") as f:
                f.write("x")
            os.chmod(f.name, 0o755)
            self.assertEqual(ci.give_files(one, "apk"), "")
            two = os.path.join(d, "two")
            os.mkdir(two)
            ci.take_files(two, ["apk"])
            self.assertTrue(os.access(os.path.join(two, "in", "apk", "prog"), os.X_OK))

    TOML = """
[targets.apk]
check = "ci/check-apk"
paths = ["app/**"]
[targets.phone]
check = "ci/check-phone"
paths = ["phone/**"]
needs = ["apk"]
[targets.other]
check = "true"
paths = ["other/**"]
"""
    FILES = {
        "app/a": "", "phone/a": "", "other/a": "",
        "ci/check-apk": '#!/bin/sh\nprintf "#!/bin/sh\\necho installed\\n" >"$CI_OUT/run"; chmod +x "$CI_OUT/run"\n',
        "ci/check-phone": '#!/bin/sh\n"$CI_IN/apk/run"\n',
    }

    def test_plan_brings_what_a_target_needs_and_what_needs_it(self):
        ci = load_ci()
        with tempfile.TemporaryDirectory() as d:
            mk_repo(d, {**self.FILES, "ci.toml": self.TOML, "ci/Containerfile": ""})
            for changed, needed, targets, after in (
                (["app/a"], ["apk"], ["none"], ["phone"]),
                (["phone/a"], ["apk"], ["none"], ["phone"]),
                (["other/a"], ["none"], ["other"], ["none"]),
            ):
                with self.subTest(changed), mock.patch.dict(os.environ, {"GITHUB_OUTPUT": os.path.join(d, "o")}):
                    self.assertEqual(ci.cmd_plan(d, changed, "container"), ("", ""))
                    with open(os.path.join(d, "o"), encoding="utf-8") as f:
                        got = {k: json.loads(v) for k, v in (line.split("=", 1) for line in f)}
                    self.assertEqual((got["needed"], got["targets"], got["after"]), (needed, targets, after))
                    self.assertEqual(set(got["rows"]), {*needed, *targets, *after, "none"})

    def test_needs_that_cannot_work_fail(self):
        ci = load_ci()
        for old, new, want in (
            ('needs = ["apk"]', 'needs = ["apkk"]', "isn't a target"),
            ('needs = ["apk"]', 'needs = ["phone"]', "Only one step"),
        ):
            with self.subTest(new), tempfile.TemporaryDirectory() as d:
                mk_repo(d, {**self.FILES, "ci.toml": self.TOML.replace(old, new)})
                with self.assertRaisesRegex(ValueError, want):
                    ci.plan_targets(d, None)

    def run_target(self, d, files, *args, **extra):
        repo = os.path.join(d, "r")
        if not os.path.exists(repo):
            mk_repo(repo, {**self.FILES, "ci.toml": self.TOML, **files})
        return run_ci(repo, {"CI_HOME": os.path.join(d, "home"), "CI_MODE": "native", "GITHUB_ACTIONS": "", **extra}, *args)

    def test_a_laptop_runs_the_needed_target_first(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_target(d, {}, "check", "phone")
            self.assertEqual((r.returncode, r.stdout), (0, "installed\n"), r.stderr)
        for apk, want in (("#!/bin/sh\nexit 3\n", "exited 3"), ("#!/bin/sh\n", "wrote nothing to CI_OUT")):
            with self.subTest(want), tempfile.TemporaryDirectory() as d:
                r = self.run_target(d, {"ci/check-apk": apk}, "check", "phone")
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertIn(want, r.stderr)
                self.assertIn("apk, which phone needs, didn't pass", r.stderr)

    def test_jobs_on_a_forge_find_the_files_in_a_folder(self):
        with tempfile.TemporaryDirectory() as d:
            on = {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "https://github.com", "RUNNER_TEMP": os.path.join(d, "t")}
            v = os.path.join(d, "v.json")
            r = self.run_target(d, {}, "--verdict", v, "check", "phone", **on)
            self.assertEqual(r.returncode, 75, r.stderr)
            self.assertEqual(run_ci(d, {}, "--retryable", v).returncode, 0)
            self.assertEqual(self.run_target(d, {}, "check", "apk", **on).returncode, 0)
            self.assertEqual(os.listdir(os.path.join(d, "t", "betterci-files")), ["apk.tar"])
            r = self.run_target(d, {}, "check", "phone", **on)
            self.assertEqual((r.returncode, r.stdout), (0, "installed\n"), r.stderr)


class TestPlan(unittest.TestCase):
    TOML = """
[targets.gui]
check = "ci/check-gui"
paths = ["crates/gui/**", "!**/*.md"]
[targets.mac]
check = "ci/check-mac"
runner = "macos-15"
paths = ["mac/*.swift"]
[targets.nightly]
timeout = 5
"""
    FILES = {
        "ci/Containerfile": "FROM x\n", "ci/check": "", "ci/check-gui": "", "ci/check-mac": "",
        "crates/gui/src/a.rs": "", "crates/gui/README.md": "", "mac/a.swift": "", "mac/deep/b.swift": "", "other": "",
    }

    def plan(self, d, toml, touched):
        repo = os.path.join(d, "clone")
        mk_repo(os.path.join(d, "up"), {**self.FILES, "ci.toml": toml})
        subprocess.run(["git", "clone", "-q", os.path.join(d, "up"), repo], check=True)
        for f in touched:
            os.makedirs(os.path.dirname(os.path.join(repo, f)) or repo, exist_ok=True)
            with open(os.path.join(repo, f), "a", encoding="utf-8") as h:
                h.write("# changed\n")
        output = os.path.join(d, "output")
        r = run_ci(repo, {"CI_HOME": os.path.join(d, "home"), "GITHUB_OUTPUT": output, "CI_MODE": "container"}, "plan")
        if r.returncode:
            return r.returncode, r.stderr
        with open(output, encoding="utf-8") as h:
            got = dict(line.split("=", 1) for line in h.read().splitlines())
        return json.loads(got["targets"]), json.loads(got["rows"])

    def test_starts_only_targets_that_cover_a_changed_file(self):
        for touched, want in (
            (["crates/gui/src/a.rs"], ["gui"]),
            (["crates/gui/README.md", "mac/deep/b.swift", "other"], ["none"]),
            (["mac/a.swift"], ["mac"]),
            (["ci/check-mac"], ["mac"]),
            (["ci/Containerfile"], ["gui"]),
            (["ci.toml"], ["gui", "mac"]),
            ([".forgejo/workflows/check.yml"], ["gui", "mac"]),
        ):
            with self.subTest(touched), tempfile.TemporaryDirectory() as d:
                self.assertEqual(self.plan(d, self.TOML, touched)[0], want)

    def test_target_without_paths_and_the_main_check_always_run(self):
        with tempfile.TemporaryDirectory() as d:
            toml = '[hooks]\ncheck = "true"\n[targets.mac]\ncheck = "true"\nrunner = "macos-15"\n'
            names, rows = self.plan(d, toml, ["other"])
            self.assertEqual(names, ["linux", "mac"])
            self.assertEqual(rows["mac"], {"runner": "macos-15", "image": "", "mode": "native", "needs": ""})
            self.assertEqual(rows["linux"], {"runner": "ubuntu-latest", "image": "", "mode": "container", "needs": ""})

    def test_project_without_targets_runs_its_check(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.plan(d, "timeout = 5\n", ["other"])[0], ["linux"])

    def test_misspelt_path_fails(self):
        with tempfile.TemporaryDirectory() as d:
            rc, err = self.plan(d, self.TOML.replace("crates/gui/**", "crate/gui/**"), ["other"])
            self.assertEqual(rc, 1)
            self.assertIn("no file matches 'crate/gui/**'", err)

    def test_paths_that_would_never_match_fail(self):
        for old, new, want in (
            ('"crates/gui/**", "!**/*.md"', '"!**/*.md"', "only leaves files out"),
            ("[targets.gui]", "[targets.none]", "can't be called 'none'"),
        ):
            with self.subTest(new), tempfile.TemporaryDirectory() as d:
                rc, err = self.plan(d, self.TOML.replace(old, new), ["other"])
                self.assertEqual(rc, 1)
                self.assertIn(want, err)

    def test_file_deleted_from_an_input_folder_counts(self):
        ci = load_ci()
        with tempfile.TemporaryDirectory() as d:
            mk_repo(d, {**self.FILES, "ci.toml": self.TOML.replace("paths", 'inputs = ["deps"]\npaths', 1), "deps/a": ""})
            self.assertEqual(ci.plan_targets(d, ["deps/gone"]), ["gui"])
            self.assertEqual(ci.plan_targets(d, ["deps2/x"]), [])
            with open(os.path.join(d, "ci.toml"), "w", encoding="utf-8") as f:
                f.write(self.TOML.replace("paths", 'inputs = ["."]\npaths', 1))
            self.assertEqual(ci.plan_targets(d, ["deps2/x"]), ["gui"])

    def test_failed_fetch_is_no_result(self):
        with tempfile.TemporaryDirectory() as d:
            v = os.path.join(d, "v.json")
            r = run_ci(d, {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "http://127.0.0.1:9", "GITHUB_REPOSITORY": "a/b",
                           "GITHUB_SHA": "0" * 40, "CI_HOME": os.path.join(d, "home")}, "--verdict", v, "plan")
            self.assertEqual(r.returncode, 75, r.stderr)
            self.assertEqual(run_ci(d, {}, "--retryable", v).returncode, 0)

    def test_everything_runs_on_the_default_branch_or_by_hand(self):
        ci = load_ci()
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "r")
            mk_repo(repo, {**self.FILES, "ci.toml": self.TOML})
            self.assertEqual(ci.plan_targets(repo, None), ["gui", "mac"])
            by_lander = {"CI_STARTED_WORKFLOW": "check.yml", "GITHUB_REF_NAME": "lander/7"}
            with mock.patch.object(ci, "forge_repo_url", lambda: repo), mock.patch.dict(os.environ, by_lander):
                self.assertEqual(ci.base_commit(repo, True), "")
                self.assertIsNone(ci.changed_files(repo, ""))
                main = ci.out("git", "-C", repo, "rev-parse", "HEAD")
                subprocess.run(["git", "-C", repo, "branch", "-q", "pr"], check=True)
                subprocess.run(["git", "clone", "-q", "-b", "pr", repo, repo + "2"], check=True)
                with open(repo + "2/other", "w", encoding="utf-8") as f:
                    f.write("x")
                subprocess.run(["git", "-C", repo + "2", "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qam", "x"], check=True)
                self.assertEqual(ci.base_commit(repo + "2", True), main)
                self.assertEqual(ci.changed_files(repo + "2", main), ["other"])
                with mock.patch.dict(os.environ, {"GITHUB_REF_NAME": "pr"}):
                    self.assertEqual(ci.base_commit(repo + "2", True), "", "a run started by hand checks everything")

    def test_only_the_workflow_that_runs_the_check_counts(self):
        ci = load_ci()
        check, call = ".github/workflows/check.yml", "jobs: {a: {uses: %s}}\n"
        with tempfile.TemporaryDirectory() as d:
            mk_repo(d, {**self.FILES, "ci.toml": self.TOML, check: call % "x/y/.github/workflows/z.yml@v1"})
            for ref, changed, want in (
                (f"a/b/{check}@refs/heads/x@y", check, ["gui", "mac"]),
                (f"a/b/{check}@refs/heads/x@y", ".github/workflows/nightly.yml", []),
                ("", ".github/workflows/nightly.yml", ["gui", "mac"]),
            ):
                with self.subTest(ref=ref, changed=changed), mock.patch.dict(os.environ, {"CI_WORKFLOW_REF": ref}):
                    self.assertEqual(ci.plan_targets(d, [changed]), want)
            with open(os.path.join(d, check), "w", encoding="utf-8") as f:
                f.write(call % "./.github/workflows/shared.yml")
            with mock.patch.dict(os.environ, {"CI_WORKFLOW_REF": f"a/b/{check}@main"}):
                self.assertEqual(ci.plan_targets(d, [".github/workflows/shared.yml"]), ["gui", "mac"])

    def test_the_check_can_compare_with_its_base(self):
        with tempfile.TemporaryDirectory() as d:
            up, repo = os.path.join(d, "up"), os.path.join(d, "clone")
            mk_repo(up, {"ci/check": '#!/bin/sh\ngit diff --name-only "$CI_BASE_SHA" HEAD\n', "a": "", "b": "", "c": ""})

            def change(where, name):
                with open(os.path.join(where, name), "w", encoding="utf-8") as f:
                    f.write("x")
                subprocess.run(["git", "-C", where, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qam", name], check=True)

            subprocess.run(["git", "clone", "-q", up, repo], check=True)
            change(repo, "a")
            subprocess.run(["git", "-C", up, "checkout", "-q", "-b", "lander/7"], check=True)
            change(up, "b")
            # The target branch has moved on since.
            subprocess.run(["git", "-C", up, "checkout", "-q", "main"], check=True)
            change(up, "c")
            subprocess.run(["git", "-C", repo, "fetch", "-q"], check=True)
            for args, want in ((["check"], "a\n"), (["pr", "7"], "b\n")):
                with self.subTest(args):
                    r = run_ci(repo, {"CI_HOME": os.path.join(d, "home"), "CI_MODE": "native", "CI_BASE_SHA": "wrong"}, *args)
                    self.assertEqual((r.returncode, r.stdout), (0, want), r.stderr)


if __name__ == "__main__":
    unittest.main()
