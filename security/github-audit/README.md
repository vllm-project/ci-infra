# GitHub security audit tools

This directory contains two read-only security collection tools:

- `run-leaktk-scans.mjs` scans Git repository history for values matching LeakTK secret-detection rules.
- `collect-github-user-activity.mjs` collects one user's activity within a specified GitHub organization and time window for offline analysis.

Neither script modifies GitHub. They do not revoke credentials, change repository settings, post messages, or automatically classify a person or event as malicious.

## Prerequisites

Run the examples from `security/github-audit` in this repository with Node.js 18 or newer on your `PATH`. Repository scans also require Git and LeakTK (`leaktk`). Authenticated repository inventory uses the GitHub CLI (`gh`). Public-only inventory and the activity collector use Node's built-in `fetch` to call the GitHub API.

## Credential storage and naming

For authenticated runs, install the checked-in helper for your operating system on your `PATH` and store a GitHub fine-grained personal access token under your own account.

- **Linux** uses `gpg-secret`. Follow the per-user setup to initialize your GPG recipient. For pinentry over SSH, run `export GPG_TTY="$(tty)"` in the shell that launches the script. [Linux helper setup](../local-secrets/linux/README.md)
- **macOS** uses `keychain-secret` and the login Keychain. [macOS helper setup](../local-secrets/macos/README.md)

Store the token at the helper's hidden prompt. For example, on Linux run:

```bash
gpg-secret set github/vllm-project/audit
```

On macOS the equivalent is:

```bash
keychain-secret set github/vllm-project/audit
```

Both scripts accept `--secret-name` followed by the name used with `set`. The existing `--keychain-secret` spelling is an alias on both platforms. The activity collector defaults to `github/ORG/audit` and the scanner defaults to `github/ORG/org-read`.

Use short-lived tokens where practical. Seven days is a reasonable duration for a bounded audit. Revoke the token when the work is complete.

## Required GitHub permissions

Use a fine-grained personal access token whose resource owner is the organization being audited. Select all repositories for organization-wide work or only the repositories explicitly in scope.

### LeakTK repository scans

Minimum repository permissions:

- **Contents: Read-only** — permits cloning repository history.
- **Metadata: Read-only** — permits repository discovery and is normally added automatically by GitHub.

No organization permission or write permission is required for repository scanning. Repository Administration read access may be useful for a broader administrative audit, but LeakTK itself does not require it.

### User activity collection

Recommended permissions:

- **Organization Administration: Read-only** — required for the organization audit-log endpoint.
- **Repository Metadata: Read-only** — supports repository and search metadata.
- **Repository Contents: Read-only** — supports commit search and related evidence.

The authenticated GitHub user must also be an owner of the organization to retrieve its audit log. A token permission cannot elevate a non-owner account.

Repository Administration read access is optional and is not a substitute for Organization Administration read access.

Do not grant write permissions to either script.

## LeakTK repository scanner

### Inventory without scanning

Validate token access and repository selection first:

```bash
node run-leaktk-scans.mjs \
  --org vllm-project \
  --secret-name github/vllm-project/org-read \
  --repo llm-compressor \
  --repo speculators \
  --repo compressed-tensors \
  --inventory-only
```

The inventory excludes archived repositories and templates.

### Scan selected repositories

Repeat `--repo` for every repository in scope:

```bash
node run-leaktk-scans.mjs \
  --org vllm-project \
  --secret-name github/vllm-project/org-read \
  --repo llm-compressor \
  --repo speculators \
  --repo compressed-tensors
```

### Scan every active repository in an organization

Omit `--repo`:

```bash
node run-leaktk-scans.mjs \
  --org vllm-project \
  --secret-name github/vllm-project/org-read
```

Organization-wide scans are sequential and can take a long time. The scanner checkpoints summaries after every repository, so partial output remains useful after interruption.

### Public repositories without a token

For public-only work, use:

```bash
node run-leaktk-scans.mjs \
  --org vllm-project \
  --public-only \
  --repo llm-compressor
```

Public inventory skips the token helper and queries the GitHub API anonymously.

### LeakTK output

The default output directory is:

```text
~/Codex/leaktk-scans/ORGANIZATION/TIMESTAMP/
```

Each run contains:

- `REPOSITORY.json` — raw LeakTK response.
- `REPOSITORY.csv` — remediation-oriented finding rows.
- `summary.json` and `summary.csv` — repository status and finding counts.
- `ORGANIZATION-all-findings.csv` — combined findings for the run.

Directories are mode `0700`; files are mode `0600`.

**Raw JSON and CSV results can contain the actual matched credential, surrounding text, contributor email, commit message, and repository path. Do not paste raw findings into Slack, tickets, email, or chat.** Share only redacted metadata unless an approved private security channel requires the value.

A finding is a candidate, not automatic proof of a live credential. Validate its repository reachability, current branch presence, context, and remediation state without authenticating with the exposed value unless explicit authority exists.

## GitHub user activity collector

This collector gathers activity for one username inside one organization. It does not collect the user's activity from unrelated organizations.

### New snapshot

Both dates are required and inclusive:

```bash
node collect-github-user-activity.mjs \
  --org vllm-project \
  --user USERNAME \
  --start-date 2026-11-28 \
  --end-date 2026-12-02 \
  --secret-name github/vllm-project/audit
```

The effective interval is closed at UTC day boundaries:

```text
[START-DATE 00:00:00 UTC, END-DATE 23:59:59.999 UTC]
```

The collector retrieves:

- Account profile metadata for identity correlation.
- Organization-scoped authored pull requests and issues.
- Organization-scoped commits attributed to the user.
- Organization-scoped commented issues and pull requests.
- Organization-scoped reviewed pull requests.
- Recent public events filtered to repositories in the specified organization.
- Organization audit-log events filtered by actor and evidence window.

An audit event attributed to a username is activity authenticated as that identity. It may have been performed interactively or by a PAT, GitHub App, or other automation. Use fields such as `user_programmatic_access_name` when available before attributing an action to a person.

### Activity output

The default output directory is:

```text
~/Codex/github-user-activity/ORGANIZATION/USERNAME/TIMESTAMP/
```

Files include:

- `profile.json`
- `snapshot-metadata.json`
- `authored-pull-requests.json`
- `authored-issues.json`
- `commits.json`
- `commented-items.json`
- `reviewed-pull-requests.json`
- `public-events.json`
- `audit-log.json`
- `summary.json`

Directories are mode `0700`; files are mode `0600`.

### Resume a partial snapshot

Specify the existing output directory:

```bash
node collect-github-user-activity.mjs \
  --org vllm-project \
  --user USERNAME \
  --start-date 2026-11-28 \
  --end-date 2026-12-02 \
  --secret-name github/vllm-project/audit \
  --output /absolute/path/to/existing/snapshot
```

`snapshot-metadata.json` records the organization, username, evidence window, and format version. Valid completed JSON stages from that matching snapshot are reused; a directory with different scope is rejected. An audit-log result recorded as `unavailable` is retried, allowing a run to resume after token permissions are corrected.

### Rate limiting

The collector serializes API calls with a minimum 2.5-second interval. If GitHub returns a secondary rate limit:

- GitHub's `Retry-After` value is honored when present.
- Otherwise, retries wait 60, 120, 240, and then up to 300 seconds.
- Completed stages remain on disk and can be resumed.
- If all retries are exhausted, the command exits with a rate-limit error; it is not recorded as an authorization failure.

Do not repeatedly start new output directories after a rate-limit response. Wait for the rate limit to clear, then resume the latest partial snapshot.

## Coverage limitations

The scripts record limitations in their summaries, but reviewers should understand them before drawing conclusions:

- GitHub Search API queries are capped at 1,000 results.
- Public event timelines expose at most 300 events from the preceding 30 days.
- Comment and review searches identify matching threads; they do not collect every individual comment body.
- Organization audit-log collection requires organization-owner status and Organization Administration read access.
- Personal security events that never involved the specified organization may not appear in the organization audit log.
- LeakTK is pattern-based. A zero-finding scan is not absolute proof that no secret exists.
- Encrypted, encoded, split, or low-entropy credential material may evade ordinary secret patterns.

## Recommended team workflow

1. Define the organization, repositories or username, and evidence window in writing.
2. Create a short-lived, read-only fine-grained token with only the necessary permissions.
3. Store the token with the local helper for your operating system.
4. Run inventory-only mode before a LeakTK scan.
5. Run collection into a new timestamped directory.
6. Preserve raw artifacts unchanged and analyze derived summaries separately.
7. Redact credential values from collaboration tools and ordinary tickets.
8. Treat detections as unconfirmed until repository context and reachability are checked.
9. Revoke the audit token when collection is complete.

## Troubleshooting

### `No secret named ...`

Run `gpg-secret list` on Linux or `keychain-secret list` on macOS to check the stored names. Pass the name used with `set`, for example `--secret-name github/vllm-project/audit`. On macOS, omit the displayed service prefix such as `keychain-secret/`.

### Audit log returns `403 Resource not accessible by personal access token`

Confirm both:

- The account is an organization owner.
- The token has **Organizations → Administration → Read-only**.

Repository Administration permission does not satisfy this requirement.

### GitHub returns a secondary rate limit

Allow the script to wait and retry. If interrupted, rerun with `--output` pointing to the partial snapshot.

### Direct execution cannot find Node

Run `command -v node` in the shell that launches the scripts. Add the Node.js installation directory to that shell's `PATH`, or invoke the script with the absolute path to your Node.js executable.

### Imported evidence has broader permissions

Files copied from ZIP archives or other sources may retain mode `0644`. Normalize sensitive evidence after import:

```bash
chmod 600 *.log *.md *.zip
chmod -R go-rwx __MACOSX
```

Do not delete source evidence until retention and incident-response requirements are understood.
