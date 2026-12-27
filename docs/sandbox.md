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
check only the newest version on `main` (`version.txt`) for a missing tag or a missing published
release, and dispatches tag preparation and publication through `.github/scripts/dispatch-run.sh` when
either is missing. When recovery succeeds, the release-please run later in the cycle marks that release
PR tagged too. A failed recovery does not stop the cycle, but the cycle ends red naming the tag that
stayed behind. If only the publication is missing, the cycle still releases a new version. If the tag is
missing, release-please opens no further release PR until that tag exists.

## Write access

Every workflow writes with its own job token, scoped to this repository. No token of another
repository is stored here. main is protected by `.github/rulesets/main.json` (pull requests, signed
commits, linear history, the CI, governance and CodeQL `analyze (python)` and `analyze (actions)`
checks): the cycle lands each change through a pull
request it squash-merges once the forge reports it mergeable, as a consumer would. Because
`.github/rulesets/main.json` also requires review thread resolution, `.github/scripts/land.py` stops
immediately when a pull request is `BLOCKED` by an unresolved review thread and names the open thread
URLs instead of polling until timeout.
