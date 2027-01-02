# ci

Runs a project's check, build and deploy commands the same way on a laptop, on Forgejo and on GitHub.

## Settings: `ci.toml`

```toml
image = "ci/Containerfile" # or a public image, such as "docker.io/library/python:3.15"
inputs = ["uv.lock"] # files and folders that the Containerfile copies in
timeout = 1200
cpus = "2"
memory = "4g"
capabilities = []
mounts = [] # optional named read-only mounts allowlisted by CI_DATA_MOUNTS on the runner

[hooks]
fetch = "ci/fetch"   # optional, runs with network before check
check = "ci/check"
deploy = "ci/deploy" # optional, runs on main push workflows

[targets.mac] # a check of its own, beside the main one
check = "ci/check-mac"
runner = "macos-15"  # default "ubuntu-latest"
paths = ["mac/**", "!**/*.md"] # start it only for changes here

[release]
build = "ci/release-build"     # writes artifacts into $CI_DIST
verify = "ci/release-verify"   # optional, verifies artifacts in $CI_DIST
publish = "ci/release-publish" # optional, extra publish step after release creation
```

If `ci.toml` is absent and `ci/check` exists, `ci` runs `ci/check` with default limits.

## Commands

- `ci [check [target]]` — run the project's check in an isolated box (Linux/macOS/Windows)
- `ci plan` — choose the targets that a change affects, for a workflow to start
- `ci tools [target]` — print the tools image, building and publishing it first if the registry lacks it
- `ci deploy [target]` — run `[hooks].deploy`
- `ci pr <n> [target]` — fetch `lander/<n>` and run the check on that commit
- `ci release build|verify|publish [target]` — run the matching `[release]` hook against `$CI_DIST`
- `ci init [--public]` — scaffold `ci.toml`, `ci/Containerfile`, and `.forgejo/workflows/check.yml` (plus `.github/workflows/check.yml` with `--public`)
- `--verdict <path>` — write JSON verdict (`pass`, `fail`, `timeout`, `no_result`)
- `--assert-pass <path>` — exit `0` only if verdict is `pass`
- `--retryable <path>` — exit `0` if failure is retryable

Linux defaults to `CI_MODE=container` (fail-closed: a missing Containerfile or unallowlisted mount exits `1`). macOS and Windows default to `CI_MODE=native`. Tool images are bounded per repo via `CI_MAX_IMAGES` (default `4`).

## Targets

One workflow starts every target that a pull request affects:

```yaml
name: check
on:
  workflow_dispatch: # lander starts it. On GitHub, use pull_request
jobs:
  check:
    uses: you-had-one-job/betterci/.github/workflows/betterci-check.yml@v1 # on Forgejo too
    secrets: # on Forgejo, to publish the tools image
      REGISTRY_USER: ${{ secrets.REGISTRY_USER }}
      REGISTRY_TOKEN: ${{ secrets.REGISTRY_TOKEN }}
```

- Each target with its own `check` is a job. The check in `[hooks]` is one too, called `linux`. Without either, `ci/check` is.
- A target with `paths` runs if the change touches one of them. `*` stops at a slash, `**` doesn't, and `!` leaves files out. A path that matches no file is an error.
- It also runs if `ci.toml`, the workflow that starts the check, its own scripts or its tools image change. On the default branch everything runs, and so it does on any branch where you start the workflow by hand.
- A change is compared with where it left the default branch, so it also counts pull requests queued ahead of it.
- A check finds that commit in `CI_BASE_SHA`, for tools that only look at what changed. It is empty when everything runs.
- A target can use files that another one made. Name that target in `needs`. It writes to `$CI_OUT`, and the other reads `$CI_IN/<target>`. So a slow build doesn't hold a scarce runner:

  ```toml
  [targets.apk]
  check = "ci/build-apk"

  [targets.android]
  check = "ci/check-android"
  capabilities = ["kvm"]
  needs = ["apk"]
  ```

  If one starts, so does the other. A target that others need can't need one itself. The files can be 512 MB and are kept for a day. On a laptop, `ci check android` runs `apk` first.
- Files that a failed check wrote to `$CI_REPORTS` are attached to the run as `reports-<target>` for 7 days, up to 100 MB. On a public repository everyone can read them.
- If nothing is affected, a job called `check (none)` passes.

## The tools image

A check runs in the project's tools image with no network but localhost. What starts the container differs:

| Where | What starts it |
|---|---|
| Forgejo | The runner: the job itself runs in the image (`CI_MODE=job`), so an ordinary runner is enough |
| GitHub | `ci`, with the Docker on GitHub's machines |
| A laptop | `ci`, with podman or docker |

On Forgejo the `plan` job makes sure that it exists. The image is named after a hash of the Containerfile and `inputs`, so it is only rebuilt when they change. The build sees no other file: one that is copied in but not listed fails it. Buildah does that, without a Docker service. Publishing one deletes the project's oldest, keeping ten.

- The image needs Python 3.11, bash and git. If the project also releases on Forgejo, it needs Node too, for the artifact actions.
- Rebuilding needs the secrets `REGISTRY_USER` and `REGISTRY_TOKEN`, which can write packages. Pull requests from forks don't get them, so they can't change the tools. The build itself never sees them.
- The runner sets the memory limit. `CI_CPUS` tells the check how many processors to use, because it may see all of the host's.
- `capabilities` (except `kvm`), `sandbox` and `mounts` need `CI_MODE=container`.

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

`build`, `verify` and `publish` find the tag in `GITHUB_REF_NAME` and the commit in `GITHUB_SHA`, on both forges. Put their files in `$CI_DIST`. Only `publish` sees the tokens.

If `ci.toml` has a `[releaser]` section, the release workflows also sign the files and publish them with [releaser](releaser.md).
