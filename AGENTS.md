# JobHunt

Branching rules (mandatory):

- Never push directly to `main`, `staging`, or `release/*`. Always open a PR.
- New work: branch from `staging`, PR into `staging`. Squash merge.
- Never branch from `main`. Never merge `main` into anything.
- `release/X.Y` is cut from `staging` and is feature-locked: only `fix:` PRs, squash merged.
- A fix merged into `release/X.Y` must be cherry-picked to `staging` in its own PR, titled
  `fix: ... (from release/X.Y)`. The release isn't done until every fix is back on staging.
- Only a `release/*` branch may be PR'd into `main`, squash merged and tagged `vX.Y.0` (`vX.Y.1` and up for fixes to a
  shipped release, made on the release branch that shipped). Do not open PRs into `main` unless explicitly asked to
  ship a release. On a conflict into `main`, the release branch's version wins. Keep release branches; never delete.
