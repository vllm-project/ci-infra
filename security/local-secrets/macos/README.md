# Local Keychain secrets

`keychain-secret` stores named local credentials in the macOS login Keychain.
The secret values are never written to this repository or printed by the
helper unless explicitly requested with `get`.

For `set`, the helper delegates secret entry to the protected prompt provided
by Apple's `security` command. The value is not stored in a shell variable or
passed in a process argument.

The helper uses the current macOS user as the Keychain account and stores each
secret under this service name:

```text
keychain-secret/<name>
```

Names are deliberately general and slash-separated. For example,
`github/vllm-project/dev`, `github/vllm-project/admin`, and `openai/codex` can
all be managed by the same helper.

## Commands

From this repository's root, run the checked-in helper directly or
install it at your preferred local path:

```zsh
secret_helper="$PWD/security/local-secrets/macos/keychain-secret"
```

Store or replace a secret with hidden terminal input:

```zsh
"$secret_helper" set openai/codex
```

Retrieve a secret only when passing it straight to the process that needs it:

```zsh
"$secret_helper" get openai/codex | codex login --with-api-key
```

List stored service names (including their Keychain namespace, never their
values):

```zsh
"$secret_helper" list
```

Delete a no-longer-needed secret:

```zsh
"$secret_helper" delete openai/codex
```

`delete` removes a Keychain item immediately; confirm the name before running
it. For credential rotation, store the replacement, update and validate the
consumer, then revoke the old credential with its provider.

## EnMaaS usage

Store the Red Hat EnMaaS API token under `redhat/enmaas`:

```zsh
"$secret_helper" set redhat/enmaas
```

The EnMaaS Codex provider reads the `ENMAAS_KEY` environment variable. Start
Codex with the EnMaaS profile while loading that variable directly from
Keychain:

```zsh
ENMAAS_KEY="$("$secret_helper" get redhat/enmaas)" \
  codex --profile enmaas
```

When running from this helper's directory, use the script directly:

```zsh
ENMAAS_KEY="$(./keychain-secret get redhat/enmaas)" \
  codex --profile enmaas
```

The `enmaas` profile selects the EnMaaS model provider; omitting
`--profile enmaas` uses the base Codex configuration instead.

## GitHub usage

Keep a lower-privilege development PAT as the persistent GitHub CLI and HTTPS
Git credential. Use a higher-privilege administrative PAT only for the single
administrative command that needs it.

```zsh
"$secret_helper" set github/vllm-project/dev
"$secret_helper" get github/vllm-project/dev | \
  gh auth login --hostname github.com --with-token
gh auth setup-git
```

For a one-off administrative request, inject the token into just that command:

```zsh
GH_TOKEN="$("$secret_helper" get github/vllm-project/admin)" \
  gh api orgs/vllm-project/…
```

Do not make the administrative PAT the persistent GitHub CLI credential.

## Legacy `coda/` items

The earlier GitHub-only helper used the Keychain service prefix
`coda/<name>`. The helper recognizes those entries for `get` and `list`, so
existing GitHub consumers continue to work. When both service prefixes contain
the same name, the current `keychain-secret/<name>` entry takes precedence.

To retire a legacy source without deleting the current item with the same name:

```zsh
"$secret_helper" delete --legacy github/vllm-project/dev
```
