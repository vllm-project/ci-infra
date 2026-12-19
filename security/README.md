# Security tooling

This directory contains portable, read-only security audit tools and their
local credential helpers.

## Layout

- `github-audit/` contains GitHub organization audit collectors for LeakTK
  repository scans and user-activity snapshots.
- `local-secrets/` contains the macOS Keychain and Linux GPG helpers used to
  keep audit tokens out of repository files and shell history.

This is the initial upstream staging of the tools. The source implementations
are preserved for review before repository-relative helper discovery,
portable output defaults, prerequisite checks, and tests are added.
