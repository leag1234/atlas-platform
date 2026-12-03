# SSH from Atlas

## Current state

Atlas already has two machine paths:

- Direct SSH targets are declared by the person and reached by the runner broker. The broker creates one per-person key, keeps the private key in its confined volume, pins host keys, and runs commands without exposing credentials.
- The computer relay is for a machine that Atlas cannot reach directly. The person starts a foreground connector on that computer; Atlas then reaches it through the relay.

The browser already has a terminal side view through the pinned Open Terminal service. The repository's terminal client, however, only uses its bounded file and command APIs; it has no reusable interactive PTY API contract. The runner SSH transport is also intentionally batch-only (`BatchMode=yes`), so it cannot request a password, passphrase, one-time code, or host-key confirmation.

## Design

1. Atlas always tries a direct target first. A direct target is declared with its public address and account, and the broker uses the per-person key.
2. First use opens one interactive SSH process owned by Atlas. Its visible stream is attached to the conversation terminal side view. The person's keystrokes go only to that process; Atlas receives process status and non-secret output, never the input stream.
3. On first password use, the same interactive process offers to install the existing per-person public key in `authorized_keys`. After installation, later conversations use the normal batch SSH path and require no interaction.
4. The relay remains the fallback only when Atlas cannot reach the host from its execution environment. The user-facing reason is one sentence and never presents the relay as the first option.
5. A plan delivery step is completed only when every earlier work step completed successfully. If work was skipped, the delivery is shown as not reached.

## Implementation boundary

The current pinned Open Terminal image does not expose a repository-defined interactive PTY API. Until that contract exists, Atlas can safely implement and test the backend state machine, key-install command, relay fallback wording, and plan honesty, but cannot honestly claim a browser-attached password handoff. Adding an unauthenticated or model-visible input channel would violate the secret-handling requirement.
