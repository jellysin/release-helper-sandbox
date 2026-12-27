# JellySin Release Helper Sandbox

Test target for the maintainers of [jellysin/release-helper](https://github.com/jellysin/release-helper): its tags, releases and plugin entries are test data.
It is not a plugin, so do not install it; see [how the sandbox works](docs/sandbox.md). Licence: [EUPL-1.2](LICENSE).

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
