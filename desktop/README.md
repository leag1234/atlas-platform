# Atlas Desktop

A thin desktop client for an Atlas server, for macOS, Windows and Linux. It shows the server's web
interface in a window and, when the person agrees, connects the computer to their Atlas account so
that Atlas can read and change their files, run commands and reach the SSH machines they already use,
when they ask for it in a conversation. It holds no model and no product logic of its own: everything
runs on the server the person chooses.

## How it works

- **Window.** The server's own web interface (OpenAtelierUI or Open WebUI), with a menu to connect or
  disconnect the computer, change server and reload. The page reloads by itself when the server comes
  back after an outage.
- **Link.** After the person's consent, the app asks the server for a one-time token with the person's
  own session, enrols the computer, and opens an outgoing SSH tunnel to the server's relay with
  [upterm](https://github.com/owenthereal/upterm) (pinned version, checked by SHA-256 before use). No
  port is opened on the computer. The link ends when the app quits.
- **Commands.** The server sends commands through the tunnel; a small native helper runs them in the
  folder the person chose and streams the output back. Actions that delete, publish or act on another
  machine are approved by the person in the conversation first.
- **Administrator rights.** A command that needs `sudo` shows the system's own password dialog with
  the whole command; the password never reaches the server.

## File protection

Commands never get the person's full account. Each system has its own mechanism; on macOS and Linux
the tool folders a developer's commands need (`.cargo/bin`, `.npm`, `.gitconfig`...) stay open.

| System | Mechanism | Closed to commands |
|---|---|---|
| macOS | `sandbox-exec` profile around every command | hidden folders of the home folder (SSH keys, browser profiles), `~/Library` (keychains, other apps' data) |
| Linux | Landlock rules inherited by every command (kernel 5.13+) | hidden folders of the home folder (SSH keys, browser profiles, other apps' data) |
| Windows | a dedicated local account, `AtlasRunner`, created once behind Windows's own approval window (UAC) | hidden folders, `AppData`, everything not granted |

On Windows the account receives read and write rights on the visible folders of the person's profile,
read rights on the app folder, and nothing else; its random password is sealed with DPAPI for the
person's own account. Commands run through busybox-w32's POSIX shell. The person's SSH keys are lent through an agent the application serves on a named pipe that only the account may open; the account may read `~/.ssh/config` and `~/.ssh/known_hosts`, never the keys. `atlas-desktop --runner-removal
<home>` prints the PowerShell lines that remove the account and every grant it was given.

## Build

Requirements: Rust (stable) and the [Tauri 2 prerequisites](https://v2.tauri.app/start/prerequisites/)
of the target system, plus `cargo install tauri-cli --version "^2"`.

```bash
cd desktop/src-tauri && cargo fetch && cd ..
./fetch-sidecars.sh <target>     # aarch64-apple-darwin, x86_64-unknown-linux-gnu, x86_64-pc-windows-gnu
cd src-tauri && cargo tauri build --target <target>
```

The Windows installer can be cross-built from Linux with `mingw-w64` and `nsis`
(`cargo tauri build --target x86_64-pc-windows-gnu --bundles nsis`). The installers are not signed yet.

## Third-party programs shipped beside the app

- upterm 0.41.1 (Apache-2.0), the link program.
- busybox-w32 (GPL-2.0), Windows only, the shell commands run with.
- WebView2Loader.dll (redistributable part of the Microsoft WebView2 SDK), Windows GNU builds only.
