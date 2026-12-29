#!/usr/bin/env bash
# Install or update the local speech engine of one Atlas instance, as root on its host. Safe to
# run again: nothing is copied or restarted when nothing changed.
# Usage: install.sh INSTANCE BUILT_DIR [--start]
#   INSTANCE    staging or production: each has its own service, socket and release
#   BUILT_DIR   what build.sh wrote; every file is checked against release.sha256
#   --start     enable and (re)start the service, then wait until it answers; without it the
#               files and the unit are put in place and nothing runs
# Remove: systemctl disable --now atlas-dictation-engine@INSTANCE (Atlas then uses the next
# engine of ATLAS_DICTATION_ENGINES at the next dictation, without a restart).
set -Eeuo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
instance="${1:?instance}"
built="$(realpath "${2:?directory written by build.sh}")"
start="${3:-}"
[[ "$instance" =~ ^[a-z][a-z0-9]{0,20}$ ]] || { echo "invalid instance name" >&2; exit 2; }
[[ -z "$start" || "$start" == --start ]] || { echo "unknown option $start" >&2; exit 2; }
root=/opt/atlas-dictation
unit=atlas-dictation-engine@.service
release="$root/releases/$(sha256sum "$here/release.sha256" | cut -c1-12)"
verify() { (cd "$1" && sha256sum -c --quiet "$here/release.sha256"); }

if [[ ! -d "$release" ]]; then
  verify "$built"
  mkdir -p "$root/releases"
  partial="$(mktemp -d "$root/releases/.partial.XXXXXX")"
  trap 'rm -rf "$partial"' EXIT
  cp -r "$built/bin" "$built/models" "$built/licences" "$partial/"
  mkdir "$partial"/{dev,proc,run,sys,tmp,var,var/tmp} # mount points of the service's root
  verify "$partial"
  chown -R root:root "$partial"
  chmod -R u=rwX,go=rX "$partial"
  mv -T "$partial" "$release"
  trap - EXIT
else
  verify "$release"
fi
changed=
if [[ "$(readlink "$root/$instance" || true)" != "$release" ]]; then
  ln -sfn "$release" "$root/.$instance.new"
  mv -T "$root/.$instance.new" "$root/$instance"
  changed=1
fi
if ! cmp -s "$here/$unit" "/etc/systemd/system/$unit"; then
  install -m 644 "$here/$unit" "/etc/systemd/system/$unit"
  systemctl daemon-reload
  changed=1
fi
echo "installed: $root/$instance -> $release"
[[ -n "$start" ]] || exit 0

service="atlas-dictation-engine@$instance.service"
systemctl enable --quiet "$service"
if [[ -n "$changed" ]] || ! systemctl is-active --quiet "$service"; then
  systemctl restart "$service"
fi
socket="/run/atlas-dictation-$instance/engine.sock"
for _ in $(seq 60); do
  if answer="$(python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX); s.settimeout(5); s.connect(sys.argv[1])
s.sendall(b"I\0\0\0\0")
size = int.from_bytes(s.recv(4), "little"); body = b""
while len(body) < size: body += s.recv(size - len(body))
print(body.decode())' "$socket" 2>/dev/null)"; then
    echo "running: $service $answer"
    exit 0
  fi
  sleep 1
done
systemctl status "$service" --no-pager >&2 || true
exit 1
