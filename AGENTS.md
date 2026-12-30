# AGENTS.md

## Scope and Priorities

Follow runtime instructions first, then this file, then the repository's
configured tooling. Treat the implementation and configuration as newer than
examples or assumptions in documentation.

Keep changes small and directly related to the request. Do not refactor or
clean up unrelated code. State assumptions and tradeoffs when they materially
affect the solution.

## Project Context

- This is a Home Assistant custom integration for Viessmann climate devices.
- Integration code is in `custom_components/vi_climate_devices/`; tests are in
  `tests/`.
- `vi_api_client` is a separate codebase. Never edit its files from this
  repository. Explain the required library change, its rationale, and the
  expected version bump instead.
- The client has a flat feature model: look up dot-named `Feature` objects with
  `device.get_feature(...)`; do not navigate nested API properties.
- A refreshed device returned by `refresh_device` replaces the old object. Use
  `set_feature` for writes. Only for an API command that no writable feature
  represents, such as the ventilation level, use `run_command` with
  parameters checked against `Device.get_command_parameters`. Never construct
  raw API payloads.
- Preserve explicitly defined entities. Automatic discovery is a fallback for
  unmapped features.
- When Viessmann deprecates a feature that backs a defined entity, map it to
  its successor in `FEATURE_SUCCESSORS` (`const.py`). The entity keeps the
  deprecated feature in its unique ID, reads the successor when the device
  reports it, and falls back to the deprecated feature otherwise. Only sensors
  resolve successors. `tests/test_deprecations.py` fails for a deprecated
  defined feature that is neither mapped nor recorded with a reason.
- Keep the single-coordinator model. Do not poll individual features or add a
  separate analytics coordinator without an explicit product decision.
- The production integration and `scripts` run under Pyright strict, while
  tests stay in standard type-checking mode; the Home Assistant
  cached-property override documented in `pyproject.toml` is the only
  project-wide exception.
- Narrow client feature values only with the shared `FeatureValue` helpers in
  `utils.py` (`get_feature_number_value`, `get_feature_string_value`,
  `get_feature_string_options`, `get_feature_bool_value`,
  `get_feature_status_entries`, `normalize_sensor_value`); never cast raw values or convert them with
  `str()` or `float()` before narrowing.

## Python and Tests

For Python implementation, test, or review work, read
[CONTRIBUTING.md](CONTRIBUTING.md) before starting.

## Local Quality Gate

Before proposing a commit or push, run the complete quality gate. For
development setup and commands, read the [Development](README.md#development)
section in `README.md`.

## Git, Pull Requests, and Releases

- `main` is protected. Use short-lived branches and pull requests; never
  commit or merge directly to `main` without an explicitly confirmed emergency
  bypass.
- Before creating a new branch, run `git fetch origin` and fast-forward local
  `main` to `origin/main` so work starts from the latest merged state (for
  example after Renovate PRs).
- When a pull request implements an issue, include `Closes #<issue-number>` in
  its body so GitHub closes the issue when the pull request merges.
- Stage only requested files. Before committing, show the files, summary, and
  proposed Conventional Commit message; no additional confirmation is needed.
- Wait for the GitHub `quality-check`, `hassfest`, and `hacs` jobs before
  treating a PR as merge-ready.
  Use GitHub squash merge only with explicit authorization.
- For multi-line GitHub issue or PR bodies, use a heredoc or `--body-file` so
  GitHub receives real newlines, then verify the rendered body.
- After a merge, fast-forward local `main` and delete the confirmed merged
  local branch.
- Releases must keep `pyproject.toml` and `manifest.json` versions aligned.
  For a release, analyze commits since the previous tag, propose the semantic
  version bump and changelog, and wait for confirmation. Land the version bump
  and the confirmed changelog as `release-notes/vX.Y.Z.md` through a PR, then
  create the tag on the merged `main` commit, for example on the GitHub
  release page: stable releases use `vX.Y.Z`, prereleases use
  `vX.Y.Z-alpha.N`, `-beta.N`, or `-rc.N`. The tag workflow publishes that
  file as the GitHub Release body; without it, it falls back to an annotated
  tag's message. A release is live only after both its `main` and tag
  workflows pass; then verify the published GitHub release body.
- Write release notes as `# Changelog`, followed by only the applicable
  sections in this order: `### Breaking Changes 🚨`, `### New Features 💫`,
  `### Other Changes ☀️`, and `### Bug Fixes 🐞`. Omit empty sections instead
  of adding `None` entries. Each entry is
  ``- `short-sha` Summary. ([#PR](https://github.com/owner/repo/pull/PR))``.

## Documentation Drift

After changes to architecture, dependencies, setup, tests, CI, GitHub policy,
or releases, check `README.md`, `CONTRIBUTING.md`, `AGENTS.md`,
`pyproject.toml`, and relevant `.github/workflows/` files. Update affected
documentation in the same change, or explicitly state that no update was
needed.

## Agent skills

### Issue tracker

Issues and specs live in this repository's GitHub Issues. See
`docs/agents/issue-tracker.md`.

Write GitHub issues, tickets, and specifications in English, even when the
surrounding conversation is in another language.

### Triage labels

Use the canonical triage-label vocabulary. See
`docs/agents/triage-labels.md`.

### Domain docs

This repository uses a single-context domain-document layout. See
`docs/agents/domain.md`.
