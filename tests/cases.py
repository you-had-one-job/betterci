"""cases.py [NAME...]: live Forgejo 17 end-to-end landing scenarios using bin/lander."""
from lib import *  # noqa: F403,F401

PREFIX = "lander/"
LAND_BIN = os.environ.get("LAND", os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bin", "lander")))


class Lander:
    def __init__(s, P, log=None):
        s.P, s.p, s.kills, s.log = P, None, 0, log or f"/out/land-{P.name[4:]}.log"
        s.start()

    def start(s):
        s.p = subprocess.Popen(
            [sys.executable, "-u", LAND_BIN, s.P.name],
            start_new_session=True,
            stdout=open(s.log, "a"),
            stderr=subprocess.STDOUT,
            env=dict(os.environ, FORGE=URL, TOKEN=tok("lander"), CACHE=f"/work/cache-{s.P.name[4:]}", HOME="/work"),
        )

    def kill(s):
        os.killpg(s.p.pid, signal.SIGKILL)
        s.p.wait()
        s.kills += 1


def report(P, name, L=None, note=""):
    runs, out, bad = P.runs(), [], []
    P.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    ok = {r["commit_sha"] for r in runs if r["status"] == "success"}
    for n, t in P.t.items():
        pr = P.get(n)
        mine = [r for r in runs if r["prettyref"] == f"{PREFIX}{n}"]
        tries = sum(max(j["attempt"] for j in api("GET", f"{P.r}/actions/runs/{r['id']}/jobs")) for r in mine)
        out.append(
            f"#{n} {pr['title']}: runs {tries}"
            + (f" ({', '.join(r['status'] for r in mine)})" if tries != 1 else "")
            + (f", landed {when(pr['merged_at']) - t:.0f}s" if pr["merged"] else f", {pr['state']}: {P.says(n)}")
        )
        if pr["merged"]:
            if pr["merge_commit_sha"] not in ok or P.git("merge-base", "--is-ancestor", pr["merge_commit_sha"], "origin/main", ok=False)[0]:
                bad.append(f"#{n}")
    tip = P.git("rev-parse", "origin/main")
    hist = P.git("log", "--reverse", "--format=%s", P.start + "..origin/main").splitlines()
    others = [r for r in runs if not r["prettyref"].startswith(PREFIX) or r["prettyref"] == f"{PREFIX}main"]
    print(
        f"== {name}{note}\n   "
        + "\n   ".join(out)
        + f"\n   main: {hist}\n   runs of main {sum(r['prettyref'] == f'{PREFIX}main' for r in runs)}, "
        + f"other runs {[(r['event'], r['prettyref'], r['status']) for r in others if r['prettyref'] != f'{PREFIX}main']}; "
        + f"UNTESTED LANDED: {bad or 'none'}; tip passed: {tip in ok}"
        + (f"; killed {L.kills} times" if L else ""),
        flush=True,
    )
    return bad


done = lambda P, *ns: until(lambda: all(P.get(n)["merged"] for n in ns or P.t))
good = lambda i: {f"f{i}": "x"}


def running(P, n):
    return until(lambda: [r for r in P.runs() if r["prettyref"] == f"{PREFIX}{n}" and r["status"] == "running"])


def five(P):
    [P.pr(f"p{i}", good(i), *([{f"g{i}": "y"}] if i == 2 else [])) for i in range(5)]
    L = Lander(P)
    done(P)
    return L, f"; branches left {P.git('ls-remote', '--heads', 'origin').count('refs/heads/')}"


def fails(k):
    def f(P):
        [P.pr(f"p{i}", {"bad-thing": "x"} if i == k else good(i)) for i in range(5)]
        L = Lander(P)
        done(P, *[n for i, n in enumerate(P.t) if i != k])
        time.sleep(4)
        return L, ""
    return f


def pair(P):
    [P.pr(*a) for a in (("left", {"left": "x"}), ("right", {"right": "x"}), ("after", good(1)))]
    L = Lander(P)
    done(P, 1, 3)
    time.sleep(4)
    return L, ""


def conflict(P):
    [P.pr(*a) for a in (("one", {"same": "one\n"}), ("two", {"same": "two\n"}), ("three", good(3)))]
    L = Lander(P)
    time.sleep(5)
    s = P.says(2)
    done(P, 1, 3)
    time.sleep(3)
    return L, f'; #2 first said "{s}"'


def hold(P):
    [P.pr(f"p{i}", good(i)) for i in range(3)]
    L = Lander(P)
    running(P, 1)
    P.label(1, "hold")
    done(P, 2, 3)
    time.sleep(2)
    s = P.says(1)
    P.unlabel(1, "hold")
    P.t[1] = time.time()
    done(P)
    return L, f'; #1 held while running, said "{s}"'


def built_on(P):
    P.pr("low", good(1))
    P.pr("high", good(2), base="low", onto="low")
    L = Lander(P)
    done(P)
    return L, "; second PR stacked on first"


def preserve_commits(P):
    n = P.pr("ext", good(1), labels=["preserve-commits"])
    orig_sha = P.git("rev-parse", "ext")
    P.outside({"moved": "x"})
    L = Lander(P)
    done(P, n)
    P.git("fetch", "-q", "origin", "main")
    kept = P.git("merge-base", "--is-ancestor", orig_sha, "origin/main", ok=False)[0] == 0
    return L, f"; original SHA {orig_sha[:8]} preserved in main: {kept}"


CASES = dict(
    five=five,
    first_fails=fails(0),
    middle_fails=fails(2),
    pair=pair,
    conflict=conflict,
    hold=hold,
    built_on=built_on,
    preserve_commits=preserve_commits,
)


passed = []


def go(name):
    P = Proj(f"{name.replace('_', '-')}-{str(int(T0))[-5:]}")
    L = None
    try:
        L, note = CASES[name](P)
        if not report(P, name, L, note):
            passed.append(name)
    except Exception as e:
        print(f"== {name}: test broke: {e!r}", flush=True)
    finally:
        L and L.kill()


if __name__ == "__main__":
    names = sys.argv[1:] or list(CASES)
    for i in range(0, len(names), 4):
        ts = [threading.Thread(target=go, args=(n,)) for n in names[i : i + 4]]
        [t.start() for t in ts]
        [t.join() for t in ts]
    if set(names) != set(passed):
        sys.exit(f"failed: {sorted(set(names) - set(passed))}")
