# How the sandbox works

This repository is a test target for [jellysin/release-helper](https://github.com/jellysin/release-helper).
It is not a plugin. Its tags, releases, attestations and plugin repository entries are test data, made by
automation to prove that release-helper's release path works against the real forge.

Nothing consumes this repository. Do not install its "plugin" in a Jellyfin server and do not list
`catalog/manifest.json` as a plugin repository.

## What runs here

The sandbox plays both roles that release-helper serves:

- a plugin repository: `plugin/` holds a fixture plugin descriptor and a fixture assembly, and
  `version.txt` the version of the last merged release PR;
- a plugin catalog: `catalog/manifest.json` is the manifest and `catalog/plugins.json` the allowlist.
  release-helper's catalog action reads the allowlist and adds the new release to the manifest.

A release cycle runs release-helper from one commit of its main branch. It pushes a releasable commit,
lets release-helper's reusable release-please workflow open the release PR and merges it, creates the
tag and the draft with the prepare action, packages, attests and publishes the release on that tag,
imports it into the catalog with the catalog action, checks the result, and runs the release-please
workflow again to see the merged PR marked tagged. The reusable workflow is called at the commit
release-helper's consumers pin. The workflows under `.github/workflows` hold the details.

Before opening new changes, `.github/workflows/cycle.yml` runs `.github/scripts/land.py unreleased` to
check only the newest version on `main` (`version.txt`) for a missing tag, checking for a published
release only when that tag already exists. A tag that names anything but the version commit fails the
lookup. When the tag or the release is missing, it dispatches tag preparation and publication through
`.github/scripts/dispatch-run.sh` (using GitHub's workflow dispatch `return_run_details=true` response
and `.github/scripts/wait-run.sh`). When recovery succeeds, the release-please
run later in the cycle marks that release PR tagged too, and `.github/scripts/land.py acknowledged`
checks that the recovered release PR carries `autorelease: tagged` without `autorelease: pending`. A
failed lookup, recovery or acknowledgement check does not stop the rest of the cycle, and the final step
turns the cycle red (naming the tag when recovery or acknowledgement failed). If only the publication is
missing, the cycle still releases a new version: publication runs the workflow file its tag records, so
no later commit can repair a tag with a broken file, and waiting for it would stop every later cycle.
That version then stays unpublished, and the red cycle that names it is the record. If the tag is
missing, release-please opens no further release PR until that tag exists.
If preparation stops after a failed unreleased lookup or after finding an unfinished release, its
last step reports the problem before the dependent cycle job is skipped.

## Write access

Every workflow writes with its own job token, scoped to this repository. No token of another
repository is stored here. main is protected by `.github/rulesets/main.json` (pull requests, signed
commits, linear history, the CI, governance and CodeQL `analyze (python)` and `analyze (actions)`
checks): the cycle lands each change through a pull
request it squash-merges once the forge reports it mergeable, as a consumer would. Because
`.github/rulesets/main.json` also requires review thread resolution, `.github/scripts/land.py` checks up
to ten 100-thread GraphQL pages when a pull request is `BLOCKED`, stops at the first page with an
unresolved review thread to name the open thread URLs instead of polling until timeout, and fails naming
the pull request when more than ten pages are all resolved.

The catalog pull request comes after publication. A later cycle cannot recreate that exact import,
so the current cycle waits through temporary review blocks and checks for open threads on its last
poll. It merges only when GitHub reports `CLEAN`. If the block persists, follow the reported thread
links and finish the existing pull request. Each of the two jobs reserves 30 minutes for API calls and
30 minutes for other steps in addition to polling; `prepare` also reserves time for the recovery.
Unusually slow responses can still hit a job deadline.
