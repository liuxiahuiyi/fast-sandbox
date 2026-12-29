# Agent instructions

These rules apply to every AI agent or contributor working on this repository. The full project
guide is in [CONTRIBUTING.md](CONTRIBUTING.md).

- Every new or changed line of code needs tests, including the boundary cases and the
  configuration defaults, invalid values and effects. Confirm that the tests fail when the
  behaviour is broken.
- Update the documentation in the same change: `docs/DESIGN.md`, `docs/API.md`, `docs/MCP.md`,
  `docs/DEPLOYMENT.md`, `README.md` and `deploy/config.example.toml`.
- Before finishing, run the checks in CONTRIBUTING.md. Do not commit or push unless the user asks.
- Never put company-internal names, hosts, client IDs or secrets in code, docs or commits.
