# JellySin Release Helper Sandbox

This repository publishes a test Jellyfin plugin so maintainers can follow a release from pull request to catalog entry.

[![Release type: test data](https://img.shields.io/badge/release-test_data-8246ad?style=for-the-badge)](https://jellysin.github.io/release-helper/status/#release-sandbox)
[![CI](https://img.shields.io/github/actions/workflow/status/jellysin/release-helper-sandbox/ci.yml?branch=main&style=for-the-badge&label=CI)](https://github.com/jellysin/release-helper-sandbox/actions/workflows/ci.yml)
[![Licence: EUPL 1.2](https://img.shields.io/badge/licence-EUPL_1.2-126864?style=for-the-badge)](LICENSE)

**Do not install these releases or add the test catalog to Jellyfin.**
For working plugins, follow the [JellySin installation guide](https://jellysin.github.io/repo/get-started/).

## Trace a test release

1. Find the Release Helper commit and run ID in [the last merged change](cycle/last-run.txt).
2. Open the matching [release cycle](https://github.com/jellysin/release-helper-sandbox/actions/workflows/cycle.yml) to see how [Release Helper](https://github.com/jellysin/release-helper) packages the plugin and records its provenance.
3. Check that the run finished successfully, then look up the version in the [test catalog](catalog/manifest.json). The workflow records the run ID first. If the run is still in progress or failed before the catalog change landed, the version may be missing.

Read [how the sandbox works](docs/sandbox.md) for the two roles this repository plays and the permissions each needs.

<!-- praetor:readme-governance:start -->
[![HISS Adopted][praetor-hiss-badge]][praetor-hiss-agents]

Praetor manages this repository's declared governance policy. This managed
block records adoption state; it is not a verification certificate.

**Verification**: `make verify-all` runs the repository's configured
verification cascade.

**HISS Audit**: `praetorctl audit` enforces policy, generated-surface
integrity, and the debt ratchet.

**Context Sync**: `praetorctl compile-context --verify` verifies every
generated agent context against `AGENTS.md`.

**Debt Baseline**: `.standards-baseline.json` anchors the debt ratchet at
0 recorded infractions; audit forbids growth.

[praetor-hiss-badge]: https://img.shields.io/badge/Standards-HISS%20Adopted-blue
[praetor-hiss-agents]: https://github.com/jellysin/release-helper-sandbox/blob/HEAD/AGENTS.md
<!-- praetor:readme-governance:end -->
