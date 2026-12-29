# betterci

CI for projects on Forgejo and GitHub: one way to check, land and release them.

| Tool | What it does |
|---|---|
| [`ci`](docs/ci.md) | Runs a project's checks and builds, the same everywhere |
| [`lander`](docs/lander.md) | Checks each pull request once, then lands it (Forgejo) |
| [`releaser`](docs/releaser.md) | Signs a release and publishes it to GitHub, Forgejo or both |

Releases are [TUF](https://theupdateframework.io) repositories. [Release format](docs/release-format.md) has the details.

The tools in `bin/` need Python 3.11 and nothing else, except: `lander` needs git 2.40, and `denylist-scan`, which keeps private names out of public code, needs gitleaks, podman or docker.

## Layout

- `bin/ci`, `bin/denylist-scan`, `bin/lander` — core executables
- `.forgejo/workflows/betterci-*.yml` — reusable Forgejo workflows (`betterci-check-{linux,macos,windows,docker,android,denylist,image}.yml`, `betterci-deploy.yml`, `betterci-release.yml`)
- `.github/workflows/betterci-*.yml` — reusable GitHub workflows (`betterci-check-{linux,macos,windows}.yml`, `betterci-release.yml`)
- `action.yml` — composite Action invoking `bin/ci` and `bin/denylist-scan` without host installation
- `releaser/` — signs and publishes releases
- `tests/` — unit, mock-Forgejo, git-replay, denylist, and live Forgejo 17 harness tests
