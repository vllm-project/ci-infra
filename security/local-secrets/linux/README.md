# Local Linux secrets with GPG

`gpg-secret` stores named local credentials as GPG-encrypted files. It relies
only on GnuPG, which is available in the standard RHEL repositories. Secret
values are never written to this repository or printed by the helper unless
explicitly requested with `get`.

Names are deliberately general and slash-separated. For example,
`github/vllm-project/dev`, `github/vllm-project/admin`, and `openai/codex` can
all be managed by the same helper.

## System-wide deployment

An administrator or configuration-management system installs GnuPG and a
terminal pinentry program once for all users:

```bash
sudo dnf install gnupg2 pinentry
```

Install the checked-in helper once as a root-owned executable available to
every user:

```bash
sudo install -o root -g root -m 0755 \
  security/local-secrets/linux/gpg-secret /usr/local/bin/gpg-secret
```

Perform both steps through the bastion's normal configuration-management
workflow so new and rebuilt hosts receive the same setup. Verify the shared
installation without accessing any secrets:

```bash
command -v gpg pinentry gpg-secret
ls -l /usr/local/bin/gpg-secret
```

The helper is shared, but secrets are not. Each user creates their own GPG key
and encrypted store under their own home directory. Do not share GPG private
keys or secret stores between user accounts.

For Debian/Ubuntu or Arch Linux, install the equivalent distribution packages:

```bash
# Debian/Ubuntu
sudo apt install gnupg2 pinentry-curses

# Arch Linux
sudo pacman -S gnupg pinentry
```

## Per-user setup

Make terminal pinentry work over SSH, and add the same line to your shell
profile:

```bash
export GPG_TTY="$(tty)"
```

List existing secret keys:

```bash
gpg --list-secret-keys --keyid-format=long
```

If needed, create a dedicated key:

```bash
gpg --full-generate-key
```

Protect the private key with a strong passphrase, keep an offline backup, and
record its revocation certificate. Prefer the full fingerprint when selecting
the key.

Initialize the helper for the current user:

```bash
secret_helper="$(command -v gpg-secret)"
"$secret_helper" init <gpg-key-fingerprint>
```

The selected fingerprint is stored with mode `0600` under
`${XDG_CONFIG_HOME:-$HOME/.config}/gpg-secret/recipient`. Encrypted secrets are
stored under `${XDG_DATA_HOME:-$HOME/.local/share}/gpg-secret/secrets/`. Their
filenames reveal secret names, but their contents remain GPG-encrypted.

## Commands

Store or replace a secret with hidden terminal input:

```bash
"$secret_helper" set openai/codex
```

Retrieve a secret only when passing it straight to the process that needs it:

```bash
"$secret_helper" get openai/codex | codex login --with-api-key
```

List stored names (never their values):

```bash
"$secret_helper" list
```

Delete a no-longer-needed secret:

```bash
"$secret_helper" delete openai/codex
```

`delete` removes an encrypted entry immediately; confirm the name before
running it. For credential rotation, store the replacement, update and
validate the consumer, then revoke the old credential with its provider.

## EnMaaS usage

Store the Red Hat EnMaaS API token under `redhat/enmaas`:

```bash
"$secret_helper" set redhat/enmaas
```

Start Codex with the EnMaaS profile while loading `ENMAAS_KEY` directly from
the encrypted store:

```bash
ENMAAS_KEY="$("$secret_helper" get redhat/enmaas)" \
  codex --profile enmaas
```

The `enmaas` profile selects the EnMaaS model provider; omitting
`--profile enmaas` uses the base Codex configuration instead.

## GitHub usage

Use a lower-privilege development PAT for routine GitHub CLI and HTTPS Git
operations. Load it from the encrypted store only for the command that needs
it. Use a higher-privilege administrative PAT only for a single administrative
command.

If the development PAT is already active in GitHub CLI, copy it without
displaying it:

```bash
gh auth token | "$secret_helper" set github/vllm-project/dev
```

Validate the stored token without making another persistent plaintext copy:

```bash
GH_TOKEN="$("$secret_helper" get github/vllm-project/dev)" \
  gh api user --jq .login
```

Use it for a Git operation through GitHub CLI's credential helper:

```bash
GH_TOKEN="$("$secret_helper" get github/vllm-project/dev)" \
  git -c credential.helper='!gh auth git-credential' fetch origin
```

For a one-off administrative request, inject the token into just that command:

```bash
GH_TOKEN="$("$secret_helper" get github/vllm-project/admin)" \
  gh api orgs/vllm-project/…
```

Do not make the administrative PAT the persistent GitHub CLI credential.

After validating the development token, this removes the GitHub CLI's
persistent local copy without revoking the token at GitHub:

```bash
gh auth logout --hostname github.com
```

Keeping `GH_TOKEN` scoped to one command avoids GitHub CLI's plaintext-storage
fallback on Linux systems without a secure credential store.

## Recovery and synchronization

Back up the GPG private key separately from the encrypted secret directory.
The encrypted files are unusable if the private key is lost.

Do not add the encrypted secret directory to this repository. If it
is synchronized through a separate private system, review the filenames first
because secret names are not encrypted, and ensure the GPG private key is
backed up through a separate secure channel.
