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
| `github` | The version's release page | GitHub Pages, in `tuf/` |
| `https://<forge>/api/packages/<owner>/generic/<program>` | A Forgejo package repository | The same repository, under `tuf/` |

For GitHub, serve Pages from the branch `gh-pages`. `releaser` makes the branch on the first release and leaves other files in it alone. The job's token needs `contents: write` and `pages: write`. GitHub may serve a file from Pages for 10 minutes after it changes.

| Variable | Use |
|---|---|
| `RELEASER_KEY` | The project's release key |
| `RELEASER_TOKEN` | Writes to a package repository. GitHub uses the job's own `GITHUB_TOKEN` |
| `RELEASER_TO` | Replaces `to`, so a public project can keep a private address out of `ci.toml` |

## In a release

`betterci-release.yml` runs `releaser publish` when `ci.toml` has a `[releaser]` section. On GitHub, add `pages: write` to the permissions of the workflow that calls it. On Forgejo, the files go to the package repository and there is no release page.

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
  pages: write
jobs:
  releaser:
    uses: you-had-one-job/betterci/.github/workflows/betterci-releaser.yml@v1
    with:
      withdraw: ${{ inputs.withdraw }}
    secrets: inherit
```

On Forgejo, use `.forgejo` in place of `.github`. GitHub turns schedules off in a public project after 60 days without activity, so a project that is quiet for longer has to turn it on again, or make a release, before its list runs out.

## Commands

- `releaser init -keys <folder>` makes the release key, two root keys and the first root file. Commit the root file. Keep the root keys out of CI.
- `releaser publish` signs the files in `$CI_DIST` and publishes them as `$GITHUB_REF_NAME`. A published version never changes: publishing it again only repairs its files.
- `releaser withdraw <version>` takes a version off the list.
- `releaser renew` signs the list again when it has less than half a year left. A list lasts a year.
- `releaser rotate -root-key <file> -release-key <new file>` replaces a lost or stolen release key. Either root key works. The list then starts empty.
