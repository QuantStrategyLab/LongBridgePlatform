# LongPort access tokens

[Refresh LongPort Access Token](../.github/workflows/refresh-longport-token.yml)
runs weekly on Sunday at 23:15 UTC for the paper account. It checks the
legacy access token and requests renewal when fewer than 45 days remain.
It can also request renewal if it cannot decode the expiry. The schedule
does not target HK or SG.

Manual runs default to `dry_run=true` and a 30-day threshold. A dry run
reads the token to calculate the plan. It makes no renewal request and
writes no secret version. A successful renewal adds a token version in
Secret Manager. Keep versioned snapshot bindings in sync with rotations.

An expired token blocks normal renewal. Treat it as a recovery issue.
The script evaluates `force` before checking expiry. Never rely on an
expiry check when forcing a request.

[Rotate LongPort Secrets](../.github/workflows/rotate-longport-secrets.yml)
is the separate manual path for replacing the token, app key and app secret
together. Both workflows require main and the selected protected environment.
Keep credential values out of workflow inputs, logs, reports and Git.
