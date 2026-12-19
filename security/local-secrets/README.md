# Local token helpers

Platform-specific helpers provide a consistent named-secret workflow without
putting plaintext credentials in this repository, shell profiles, or command
history.

## Choose a platform

- [`macos/`](macos/README.md) uses the macOS login Keychain through
  the `security` command.
- [`linux/`](linux/gpg-secret.md) uses per-user GPG keys and encrypted files.

The helpers share a similar `set`, `get`, `list`, and `delete` interface, but
their storage systems and initialization steps are platform-specific. Follow
the guide for the machine where the helper will run.

## Deployment boundary

These directories contain shared helper code and user onboarding guidance;
they never contain tokens, passphrases, private keys, or encrypted user stores.

This import publishes the helpers and their onboarding documentation. Fleet
deployment remains an independently reviewed infrastructure change. macOS
users install the Apple helper locally as described in its guide.

The helper scripts are self-contained and deliberately portable. They contain
no credentials, passphrases, private keys, or encrypted user stores.
