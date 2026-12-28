# lander

Checks each pull request once, then lands it. Stateless PR queue for Forgejo 17+. Candidate branches use the `lander/` prefix (`lander/<n>`, `lander/main`, `lander/base-<branch>`).

- `lander --config config.toml` — run webhook listener (`POST /`, `GET /healthz`) and check every repo each 60 seconds in case a webhook is lost
- `lander owner/repo ...` — run against one or more repos using `FORGE` and `TOKEN`
- PRs targeting `main` or `release/*` are checked speculatively and fast-forward merged (preserving exact contributor SHAs via 2-parent merge when `preserve-commits` or external author is detected).
- Labels: `hold` keeps a checked PR from landing, `first` moves it to the front. A failed PR waits for a new push, or for `hold` to be added and removed.
- `review_first = true` for a repo means its PRs start as drafts, and a push to a ready PR makes it a draft again.
- `required_jobs = ["check-denylist"]` refuses to land a PR whose check ran without that job, so editing the workflow file can't drop it.
- PRs targeting `upstream/*` are checked on their exact head SHA and force-published to `upstream/*` once green so upstream rebase/squash loops work without publishing unchecked commits.
