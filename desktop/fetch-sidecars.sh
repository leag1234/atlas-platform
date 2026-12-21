#!/usr/bin/env bash
# Fetch the programs Atlas Desktop ships beside its executable, and check each one against the
# fingerprint pinned in the source. Usage: ./fetch-sidecars.sh <rust-target-triple>
set -euo pipefail
target="${1:?usage: fetch-sidecars.sh <target triple, e.g. x86_64-pc-windows-gnu>}"
here="$(cd "$(dirname "$0")" && pwd)"
bin="$here/src-tauri/binaries"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
UPTERM_VERSION=0.41.1
pinned() {  # fingerprint of upterm for a platform key, read from src/link.rs
  grep -oE "\(\"$1\", \"[0-9a-f]{64}\"\)" "$here/src-tauri/src/link.rs" | grep -oE "[0-9a-f]{64}"
}
check() {  # $1 file  $2 expected sha256
  local got; got="$(shasum -a 256 "$1" 2>/dev/null || sha256sum "$1")"; got="${got%% *}"
  [ "$got" = "$2" ] || { echo "checksum mismatch for $1" >&2; exit 1; }
}
case "$target" in
  aarch64-apple-darwin)      key=macos-aarch64;   asset=upterm_darwin_arm64.tar.gz; exe= ;;
  x86_64-unknown-linux-gnu)  key=linux-x86_64;    asset=upterm_linux_amd64.tar.gz;  exe= ;;
  x86_64-pc-windows-gnu)     key=windows-x86_64;  asset=upterm_windows_amd64.tar.gz; exe=.exe ;;
  *) echo "unsupported target: $target" >&2; exit 1 ;;
esac
curl -fsSL -o "$work/upterm.tgz" "https://github.com/owenthereal/upterm/releases/download/v$UPTERM_VERSION/$asset"
tar xzf "$work/upterm.tgz" -C "$work"
check "$work/upterm$exe" "$(pinned "$key")"
install -m 0755 "$work/upterm$exe" "$bin/upterm-$target$exe"
if [ "$target" = x86_64-pc-windows-gnu ]; then
  # busybox-w32 (Ron Yorston, GPL-2.0): the POSIX shell and tools commands run with on Windows.
  curl -fsSL -o "$work/busybox.exe" "https://frippery.org/files/busybox/busybox-w64u-FRP-6354-g5f09fb446.exe"
  check "$work/busybox.exe" 36b266923fc5765b42f5f981319f39568498fba60b53ccf26e8fc1e575e2a9a9
  install -m 0755 "$work/busybox.exe" "$bin/busybox-$target.exe"
  # The WebView2 loader must sit next to the executable of a GNU build; it comes with the webview2-com-sys crate.
  dll="$(ls -d "${CARGO_HOME:-$HOME/.cargo}"/registry/src/*/webview2-com-sys-*/x64/WebView2Loader.dll 2>/dev/null | tail -1 || true)"
  [ -n "$dll" ] || { echo "run 'cargo fetch' in src-tauri first (WebView2Loader.dll comes with webview2-com-sys)" >&2; exit 1; }
  install -m 0644 "$dll" "$bin/WebView2Loader.dll"
fi
echo "sidecars ready for $target"
