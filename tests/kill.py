"""kill.py ROUNDS SIDE_BY_SIDE [MODE]: SIGKILL bin/lander 25 times while five PRs land.

Fails if anything untested lands, or if the PRs haven't landed 150 s after the last kill."""
from cases import *  # noqa: F403,F401


def pushing(L, what=b"push"):
    return any(what in c for c in cmds(L.p.pid) if b"push" in c.split(b"\0"))


def cmds(g):
    for p in os.listdir("/proc"):
        try:
            if p.isdigit() and os.getpgid(int(p)) == g:
                yield open(f"/proc/{p}/cmdline", "rb").read()
        except OSError:
            pass


res = []


def trial(i, mode):
    P = Proj(f"kill-{mode}-{i}-{str(int(T0))[-5:]}", "3")
    [P.pr(f"p{k}", good(k)) for k in range(5)]
    log = f"/out/land-{P.name[4:]}.log"
    t = time.time()
    L = Lander(P)
    ended, last_kill = None, t
    while time.time() - last_kill < 150:
        if L.kills < 25:
            size = os.path.getsize(log)
            if mode == "random":
                time.sleep(random.uniform(0.1, 4))
            elif mode == "landing":
                until(lambda: "passed, landing" in open(log).read()[size:], 6, 0.02)
                time.sleep(random.uniform(0, 1.5))
            else:
                until(lambda: pushing(L, b"--force-with-lease" if mode == "prbranch" else b"push"), 6, 0.003)
                time.sleep(random.uniform(0, 0.3))
            L.kill()
            L.start()
            last_kill = time.time()
        else:
            time.sleep(0.5)
        if all(P.get(n)["merged"] for n in P.t):
            ended = time.time() - t
            break
    L.kill()
    text = open(log).read()
    bad = report(P, f"kill {mode} {i}", L, f"; all five landed in {ended and round(ended)} s")
    runs = [r for r in P.runs() if r["prettyref"] != f"{PREFIX}main"]
    res.append((mode, bool(ended), bool(bad), L.kills, len(runs), text.count("forge missed"), text.count("marking it merged"), ended or 0))


if __name__ == "__main__":
    rounds, side, modes = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:] or ["random", "landing", "pushing", "prbranch"]
    for r in range(rounds):
        ts = [threading.Thread(target=trial, args=(r * side + s, modes[(r * side + s) % len(modes)])) for s in range(side)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    for m in modes:
        x = [r for r in res if r[0] == m]
        if x:
            print(
                f"TOTAL {m}: {len(x)} tries, all five landed in {sum(r[1] for r in x)}, "
                f"something untested landed in {sum(r[2] for r in x)}, kills {sum(r[3] for r in x)}, "
                f"runs per PR {sum(r[4] for r in x) / len(x) / 5:.2f}, slowest {max(r[7] for r in x):.0f} s",
                flush=True,
            )
    sys.exit(len(res) != rounds * side or any(bad or not ended for _, ended, bad, *_ in res))
