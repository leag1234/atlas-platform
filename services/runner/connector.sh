#!/bin/sh
# Atlas: let your Atlas conversations use an MCP server of this computer.
#
# Atlas can then ask that server, and only that server, what you allowed in the
# conversation. Nothing listens on this computer: upterm (Apache-2.0, a pinned
# and checksummed release) dials out to the Atlas relay, and every request that
# comes back through it runs the Atlas connector gateway (gateway.py, readable
# in ~/.atlas/connectors), never a shell. The gateway starts the server you pick
# below and refuses what you did not allow. It logs every call in
# ~/.atlas/connectors/calls.log. You can forbid more in
# ~/.atlas/connectors/policy.json; Atlas cannot widen that file.
#
#   sh ~/.atlas/connector.sh ATLAS_URL TOKEN NAME   add a connector (first time too)
#   sh ~/.atlas/connector.sh                        connect again
#   sh ~/.atlas/connector.sh --persistent           stay connected in the background
#   sh ~/.atlas/connector.sh --stop                 end a background connection
#
# Ctrl-C ends the access. "Forget the connector" in Atlas removes it for good.
set -eu
umask 077

DIR="$HOME/.atlas/connectors"
VERSION=0.41.1
SUM_darwin_amd64=fc4b80d3f57b42b4addf5c4b182ea16334d6e1196e988b9ea0ff69a123709b17
SUM_darwin_arm64=47076b7012ec914d403e6c8d91de80732ac8d6dba5e8d62439f1bfcce5f15c86
SUM_linux_amd64=3007d4ce09e9f70a390e1b52e5a0b591fc9fa473196ca76d8f72b5f1cd723b31
SUM_linux_arm64=25353fd52538acb9b2a5c95f2d9d3caa6df14f50413c2a56f33cded83b9bc1e9
UPTERM="$DIR/bin/upterm-$VERSION"
LABEL=org.atlas.connectors
NAME=atlas-connectors

say() { printf '%s\n' "$*"; }
fail() { printf 'Atlas: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "$1 is required: $2"; }
field() { python3 -c 'import json,sys; v=json.load(open(sys.argv[1])).get(sys.argv[2]); print("" if v is None else v)' "$1" "$2"; }

platform() {
  case "$(uname -s)" in
    Darwin) OS=macos; GOOS=darwin ;;
    Linux) OS=linux; GOOS=linux ;;
    *) fail "this system is not supported (macOS and Linux are)." ;;
  esac
  case "$(uname -m)" in
    x86_64|amd64) GOARCH=amd64 ;;
    arm64|aarch64) GOARCH=arm64 ;;
    *) fail "this processor is not supported (x86_64 and arm64 are)." ;;
  esac
}

sha256() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else sha256sum "$1" | cut -d' ' -f1; fi
}

install_upterm() {
  [ -x "$UPTERM" ] && return 0
  base=$(field "$DIR/agent.json" upterm_download)
  eval "expected=\${SUM_${GOOS}_${GOARCH}}"
  work=$(mktemp -d)
  archive="$work/upterm.tar.gz"
  say "Downloading upterm $VERSION ($GOOS/$GOARCH)..."
  curl -fsSL "$base/upterm_${GOOS}_${GOARCH}.tar.gz" -o "$archive" || fail "upterm could not be downloaded."
  [ "$(sha256 "$archive")" = "$expected" ] || { rm -rf "$work"; fail "the upterm download does not match its checksum; nothing was installed."; }
  tar -xzf "$archive" -C "$work" upterm
  mkdir -p "$DIR/bin"
  mv "$work/upterm" "$UPTERM"
  chmod 755 "$UPTERM"
  rm -rf "$work"
}

install_gateway() {
  origin=$1
  curl -fsSL "$origin/api/atlas/connect/connector/gateway.py" -o "$DIR/gateway.py.new" || fail "the Atlas connector gateway could not be downloaded."
  python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$DIR/gateway.py.new" || { rm -f "$DIR/gateway.py.new"; fail "the downloaded gateway is not a Python program; nothing was changed."; }
  mv "$DIR/gateway.py.new" "$DIR/gateway.py"
  chmod 600 "$DIR/gateway.py"
}

# Which program serves this connector on this computer: picked here, by you.
choose() {
  connector=$1
  python3 - "$DIR/connectors.json" "$connector" "$OS" <<'PY'
import json, os, shlex, sys
path, connector, osname = sys.argv[1:]
home = os.path.expanduser("~")
places = [
    os.path.join(home, "Library/Application Support/Claude/claude_desktop_config.json")
    if osname == "macos" else os.path.join(home, ".config/Claude/claude_desktop_config.json"),
    os.path.join(home, ".cursor/mcp.json"),
]
found = []
for place in places:
    try:
        servers = json.load(open(place)).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        continue
    for name, entry in sorted(servers.items()):
        if isinstance(entry, dict) and isinstance(entry.get("command"), str):
            argv = [entry["command"]] + [str(a) for a in entry.get("args") or []]
            env = {str(k): str(v) for k, v in (entry.get("env") or {}).items()}
            found.append((name, os.path.basename(os.path.dirname(place)) or place, argv, env))
command = os.environ.get("ATLAS_CONNECTOR_COMMAND", "")
env = {}
if not command:
    if not sys.stdin.isatty():
        try:
            sys.stdin = open("/dev/tty")
        except OSError:
            sys.exit("Atlas: run this command in a terminal, or set ATLAS_CONNECTOR_COMMAND.")
    print("Which MCP server of this computer is '%s'?" % connector)
    for index, (name, origin, argv, _) in enumerate(found, 1):
        print("  %d. %s (from %s): %s" % (index, name, origin, " ".join(shlex.quote(a) for a in argv)))
    print("Type its number%s, or the command that starts it (stdio)." % ("" if found else " (none found)"))
    answer = input("> ").strip()
    if answer.isdigit() and 1 <= int(answer) <= len(found):
        _, _, argv, env = found[int(answer) - 1]
    elif answer:
        argv = shlex.split(answer)
    else:
        sys.exit("Atlas: no server chosen; nothing was changed.")
else:
    argv = shlex.split(command)
try:
    data = json.load(open(path))
except (OSError, ValueError):
    data = {"connectors": {}}
data.setdefault("connectors", {})[connector] = {"command": argv, "env": env}
with open(path + ".new", "w") as stream:
    json.dump(data, stream, indent=2)
os.chmod(path + ".new", 0o600)
os.replace(path + ".new", path)
print("'%s' runs: %s" % (connector, " ".join(shlex.quote(a) for a in argv)))
PY
}

enrol() {
  origin=$1 token=$2
  mkdir -p "$DIR" && chmod 700 "$DIR"
  [ -f "$DIR/host_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C atlas-connectors -f "$DIR/host_ed25519"
  python3 - "$token" "$(cat "$DIR/host_ed25519.pub")" "$OS" "$(uname -m)" > "$DIR/enrol.json" <<'PY'
import json, sys
token, key, osname, arch = sys.argv[1:]
print(json.dumps(dict(token=token, host_key=key, os=osname, arch=arch)))
PY
  code=$(curl -sS -o "$DIR/agent.json.new" -w '%{http_code}' -H 'Content-Type: application/json' --data-binary "@$DIR/enrol.json" "$origin/api/atlas/connect/connector/enrol") || code=000
  rm -f "$DIR/enrol.json"
  if [ "$code" != 200 ]; then
    error=$(field "$DIR/agent.json.new" error 2>/dev/null || echo "status $code")
    rm -f "$DIR/agent.json.new"
    case "$error" in
      connect_token_expired_or_used) fail "this command was already used or is more than 15 minutes old: ask Atlas for a new one." ;;
      *) fail "Atlas refused this computer ($error)." ;;
    esac
  fi
  mv "$DIR/agent.json.new" "$DIR/agent.json"
  python3 - "$DIR/agent.json" "$origin" <<'PY'
import json, sys
path, origin = sys.argv[1:]
data = json.load(open(path))
data.update(origin=origin)
json.dump(data, open(path, "w"))
folder = path.rsplit("/", 1)[0]
open(folder + "/atlas_guest.pub", "w").write(data["guest_key"] + "\n")
open(folder + "/known_hosts", "w").write(data["relay_known_host"] + "\n")
PY
}

announce() {
  user=$1
  msg="$DIR/announce.txt"
  printf 'atlas-connect-v1\n%s\n%s\n%s\n' "$(field "$DIR/agent.json" agent_id)" "$user" "$(date +%s)" > "$msg"
  sig=$(ssh-keygen -Y sign -f "$DIR/host_ed25519" -n atlas-connect < "$msg" 2>/dev/null) || fail "this computer's Atlas key could not sign."
  python3 - "$DIR/agent.json" "$msg" "$sig" > "$DIR/announce.json" <<'PY'
import json, sys
path, msg, sig = sys.argv[1:]
print(json.dumps(dict(agent=json.load(open(path))["agent"], message=open(msg).read(), signature=sig)))
PY
  code=$(curl -sS -o "$DIR/announce.reply" -w '%{http_code}' -H 'Content-Type: application/json' --data-binary "@$DIR/announce.json" "$(field "$DIR/agent.json" origin)/api/atlas/connect/connector/announce") || code=000
  rm -f "$DIR/announce.json" "$msg"
  [ "$code" = 200 ]
}

stop_session() {
  "$UPTERM" session stop "$NAME" >/dev/null 2>&1 || true
  announce - || true
}

start_session() {
  "$UPTERM" session stop "$NAME" >/dev/null 2>&1 || true
  python=$(command -v python3)
  tries=0
  # Every guest request runs the gateway: no shell, no file transfer, no ports.
  until "$UPTERM" host --server "$(field "$DIR/agent.json" relay_url)" \
      --private-key "$DIR/host_ed25519" --known-hosts "$DIR/known_hosts" \
      --authorized-keys "$DIR/atlas_guest.pub" \
      --force-command "$python $DIR/gateway.py" \
      --no-sftp --no-forwarding --accept --detach -o json \
      --name "$NAME" -- sh -c 'exec tail -f /dev/null' > "$DIR/session.json" 2> "$DIR/session.err"; do
    tries=$((tries + 1))
    [ "$tries" -lt 10 ] || fail "the Atlas relay could not be reached ($(tail -n 1 "$DIR/session.err"))."
    sleep 3
  done
  user=$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1]))["sshConfig"]; print([l.split()[1].strip("\"") for l in c.splitlines() if l.strip().startswith("User ")][0])' "$DIR/session.json")
  announce "$user" || { "$UPTERM" session stop "$NAME" >/dev/null 2>&1 || true; fail "Atlas did not accept this computer ($(field "$DIR/announce.reply" error))."; }
}

service_file() {
  if [ "$OS" = macos ]; then
    printf '%s\n' "$HOME/Library/LaunchAgents/$LABEL.plist"
  else
    printf '%s\n' "$HOME/.config/systemd/user/atlas-connectors.service"
  fi
}

persistent() {
  file=$(service_file)
  mkdir -p "$(dirname "$file")"
  if [ "$OS" = macos ]; then
    cat > "$file" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>/bin/sh</string><string>$HOME/.atlas/connector.sh</string><string>--service</string></array>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>$PATH</string></dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardErrorPath</key><string>$DIR/service.log</string>
</dict></plist>
EOF
    [ "${ATLAS_CONNECT_DRY_RUN:-}" ] || { launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true; launchctl bootstrap "gui/$(id -u)" "$file"; }
  else
    cat > "$file" <<EOF
[Unit]
Description=Atlas connectors of this computer
[Service]
Environment=PATH=$PATH
ExecStart=/bin/sh $HOME/.atlas/connector.sh --service
Restart=always
RestartSec=10
[Install]
WantedBy=default.target
EOF
    [ "${ATLAS_CONNECT_DRY_RUN:-}" ] || { systemctl --user daemon-reload && systemctl --user enable --now atlas-connectors.service; }
  fi
  say "Your Atlas connectors stay available in the background, also after a restart. End it with: sh ~/.atlas/connector.sh --stop"
}

stop_persistent() {
  file=$(service_file)
  if [ -f "$file" ]; then
    if [ "$OS" = macos ]; then launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    else systemctl --user disable --now atlas-connectors.service 2>/dev/null || true; fi
    rm -f "$file"
  fi
  if [ -x "$UPTERM" ] && [ -f "$DIR/agent.json" ]; then stop_session; fi
  say "Atlas can no longer use the connectors of this computer."
}

platform
need python3 "install the developer tools (macOS: xcode-select --install)."
need ssh-keygen "install OpenSSH."
need curl "install curl."
need tar "install tar."

case "${1:-}" in
  --stop) stop_persistent; exit 0 ;;
  --persistent) [ -f "$DIR/agent.json" ] || fail "add a connector first."; install_upterm; persistent; exit 0 ;;
  --service)
    [ -f "$DIR/agent.json" ] || fail "add a connector first."
    install_upterm; start_session
    trap 'stop_session; exit 0' INT TERM HUP
    "$UPTERM" session wait "$NAME" >/dev/null 2>&1 || true
    stop_session; exit 0 ;;
  http://*|https://*)
    [ $# -eq 3 ] || fail "usage: sh ~/.atlas/connector.sh ATLAS_URL TOKEN NAME"
    mkdir -p "$DIR" && chmod 700 "$DIR"
    choose "$3"
    install_gateway "$1"
    enrol "$1" "$2"
    if [ -f "$(service_file)" ]; then
      # Already in the background: restart it so the new connector is served.
      install_upterm; persistent; exit 0
    fi ;;
  "") [ -f "$DIR/agent.json" ] || fail "ask Atlas for the connector command first." ;;
  *) fail "unknown option $1" ;;
esac

install_upterm
start_session
trap 'stop_session; say "Atlas can no longer use the connectors of this computer."; exit 0' INT TERM HUP
say "Atlas can now use the connectors of this computer you allowed."
say "Leave this window open, or run: sh ~/.atlas/connector.sh --persistent"
say "Press Ctrl-C to end the access."
"$UPTERM" session wait "$NAME" >/dev/null 2>&1 || true
stop_session
say "The connection ended."
