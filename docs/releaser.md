# releaser

Signs a project's release files and publishes them as a [TUF](https://theupdateframework.io) repository ([details](release-format.md)). It doesn't install anything.

## Settings

```toml
[releaser]
roots = "ci/releaser"   # root files, made by `releaser init`
to = ["github"]         # the default; can list several places
```

| `to` | Files | Metadata |
|---|---|---|
| `github` | The version's release page | The latest release's page |
| `https://<forge>/api/packages/<owner>/generic/<program>` | A Forgejo package repository | The same repository, under `tuf/` |

On GitHub, each new version's page gets four small files next to the program: `timestamp.json`, and a numbered `root.json`, `snapshot.json` and `targets.json`. `releaser` then makes that release the latest one, because readers look there. A prerelease or an older version leaves them where they are. Don't delete the latest release, even after `withdraw`: the list goes with it. The job's token needs `contents: write`. Leave GitHub's immutable releases off, or the list can't be renewed. GitHub can serve the old list for about a minute after a change.

| Variable | Use |
|---|---|
| `RELEASER_KEY` | The project's release key |
| `RELEASER_TOKEN` | Writes to a package repository. GitHub uses the job's own `GITHUB_TOKEN` |
| `RELEASER_TO` | Replaces `to`, so a public project can keep a private address out of `ci.toml` |

## In a release

`betterci-release.yml` runs `releaser publish` when `ci.toml` has a `[releaser]` section. On Forgejo, the files go to the package repository and there is no release page.

Add a second workflow that keeps the list from running out, and can take a version back:

```yaml
name: releaser
on:
  schedule:
    - cron: "17 5 1 * *"
  workflow_dispatch:
    inputs:
      withdraw:
        description: A version to take back. Empty renews the list.
        type: string
permissions:    # GitHub only
  contents: write
jobs:
  releaser:
    uses: you-had-one-job/betterci/.github/workflows/betterci-releaser.yml@v1
    with:
      withdraw: ${{ inputs.withdraw }}
    secrets: inherit
```

This workflow gets the signing key. To choose yourself when its code changes, put a release's commit in place of `v1`: everything it runs from betterci is pinned with it.

On Forgejo, use `.forgejo` in place of `.github`. GitHub turns schedules off in a public project after 60 days without activity, so a project that is quiet for longer has to turn it on again, or make a release, before its list runs out.

## Commands

- `releaser init -keys <folder>` makes the release key, two root keys and the first root file. Commit the root file. Keep the root keys out of CI.
- `releaser publish` signs the files in `$CI_DIST` and publishes them as `$GITHUB_REF_NAME`. A published version never changes: publishing it again only repairs its files.
- `releaser withdraw <version>` takes a version off the list. That version can't be published again; use a new one.
- `releaser renew` signs the list again when it has less than half a year left. A list lasts a year.
- `releaser rotate -root-key <file> -release-key <new file>` replaces a lost or stolen release key. Either root key works. The list then starts empty.
