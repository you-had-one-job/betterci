# lander

Checks each pull request once, then lands it. Stateless PR queue for Forgejo 17+. Candidate branches use the `lander/` prefix (`lander/<n>`, `lander/main`, `lander/base-<branch>`).

- `lander --config config.toml` — run webhook listener (`POST /`, `GET /healthz`) and check every repo each 60 seconds in case a webhook is lost
- Without `repos` in the config, it serves every repo its account can push to, except archived, empty and pull-mirrored ones. To add a repo, give the account write access.
- `lander owner/repo ...` — run against one or more repos using `FORGE` and `TOKEN`
- PRs targeting `main` or `release/*` are checked speculatively and fast-forward merged (preserving exact contributor SHAs via 2-parent merge when `preserve-commits` or external author is detected).
- Labels: `hold` keeps a checked PR from landing, `first` moves it to the front. A failed PR waits for a new push, or for `hold` to be added and removed.
- PRs targeting `upstream/*` are checked on their exact head SHA and force-published to `upstream/*` once green so upstream rebase/squash loops work without publishing unchecked commits.

## Options

A repo sets its own options in `ci.toml`. They are read from the default branch, so a PR can't change the rules it lands under.

```toml
[lander]
required_jobs = ["check-denylist"]
```

- `required_jobs`: don't land a PR whose check ran without these jobs, so editing the workflow file can't drop them. Set it to `["check-denylist"]` in a repo that is mirrored to a public one.
- `review_first = true`: PRs start as drafts, and a push to a ready PR makes it a draft again.
- `workflow`: the workflow to start. `check.yml` if not set.
- `release_branches`, `upstream_branches`: patterns, `["release/*"]` and `["upstream/*"]` if not set.
- `protected_branches`: more branches that lander must never force-push.
- `internal_author_emails`, `committer_name`, `committer_email`: whose commits may be rebased, and who by.
- `max_spec`: how many PRs to check at once. 5 if not set.
