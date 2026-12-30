# ci

Runs a project's check, build and deploy commands the same way on a laptop, on Forgejo and on GitHub.

## Settings: `ci.toml`

```toml
image = "ci/Containerfile"
inputs = ["uv.lock"] # optional extra files outside ci/ hashed into the tool image key
timeout = 1200
cpus = "2"
memory = "4g"
capabilities = []
mounts = [] # optional named read-only mounts allowlisted by CI_DATA_MOUNTS on the runner

[hooks]
fetch = "ci/fetch"   # optional, runs with network before check
check = "ci/check"
deploy = "ci/deploy" # optional, runs on main push workflows

[targets.fast]
timeout = 300

[release]
build = "ci/release-build"     # writes artifacts into $CI_DIST
verify = "ci/release-verify"   # optional, verifies artifacts in $CI_DIST
publish = "ci/release-publish" # optional, extra publish step after release creation
```

If `ci.toml` is absent and `ci/check` exists, `ci` runs `ci/check` with default limits.

## Commands

- `ci [check [target]]` — run the project's check in an isolated box (Linux/macOS/Windows)
- `ci deploy [target]` — run `[hooks].deploy`
- `ci pr <n> [target]` — fetch `lander/<n>` and run the check on that commit
- `ci release build|verify|publish [target]` — run the matching `[release]` hook against `$CI_DIST`
- `ci init [--public]` — scaffold `ci.toml`, `ci/Containerfile`, and `.forgejo/workflows/check.yml` (plus `.github/workflows/check.yml` with `--public`)
- `--verdict <path>` — write JSON verdict (`pass`, `fail`, `timeout`, `no_result`)
- `--assert-pass <path>` — exit `0` only if verdict is `pass`
- `--retryable <path>` — exit `0` if failure is retryable

Linux defaults to `CI_MODE=container` (fail-closed: a missing Containerfile or unallowlisted mount exits `1`). macOS and Windows default to `CI_MODE=native`. Tool images are bounded per repo via `CI_MAX_IMAGES` (default `4`).

Exit codes: `0` pass, `1` fail/OOM/missing Containerfile, `124` timeout, `75` no result.

## Releasing on GitHub

A project that releases on GitHub must grant the shared workflow its permissions, or GitHub refuses to start it:

```yaml
on:
  push:
    tags: ["v*.*.*"]
permissions:
  contents: write
  packages: write
jobs:
  release:
    uses: you-had-one-job/betterci/.github/workflows/betterci-release.yml@v1
    secrets: inherit
```

If `ci.toml` has a `[releaser]` section, the release workflows also sign the files and publish them with [releaser](releaser.md).
