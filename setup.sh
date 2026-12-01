#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Björn Schießle
#
# SPDX-License-Identifier: GPL-3.0-or-later

# Install or update on-air for the current user.
#
# Safe to run again after pulling a new version: the script and the systemd unit
# are replaced, an existing config.toml and stored app passwords are kept.

set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/on-air"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
CONFIG="$CONFIG_DIR/config.toml"

info() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

ask() { # ask "question" -> returns 0 for yes (default yes)
    [[ -t 0 ]] || return 1
    local reply
    read -r -p "$1 [Y/n] " reply
    [[ -z "$reply" || "$reply" =~ ^[Yy] ]]
}

if [[ $EUID -eq 0 ]]; then
    die "run this script as your normal user, not as root"
fi

# --- requirements --------------------------------------------------------------
info "Checking requirements"
missing=()
for cmd in python3 pactl pw-dump pw-mon gsettings secret-tool systemctl; do
    command -v "$cmd" >/dev/null || missing+=("$cmd")
done
if (( ${#missing[@]} )); then
    die "missing commands: ${missing[*]}
       On Fedora: sudo dnf install python3 python3-gobject pulseaudio-utils pipewire-utils glib2 libsecret"
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || die "Python 3.11 or newer is required"
python3 -c 'import gi' 2>/dev/null \
    || die "python3-gobject is missing. On Fedora: sudo dnf install python3-gobject"

# --- migration from the old name "mic-dnd" -------------------------------------
OLD_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/mic-dnd"
OLD_UNIT="$UNIT_DIR/mic-dnd.service"

if [[ -e "$OLD_UNIT" ]]; then
    info "Migrating from mic-dnd: stopping and removing mic-dnd.service"
    # stopping it restores any DND / cursor state it set
    systemctl --user disable --now mic-dnd.service || true
    rm -f "$OLD_UNIT"
fi

if [[ -d "$OLD_CONFIG_DIR" ]]; then
    if [[ -e "$CONFIG_DIR" ]]; then
        warn "both $OLD_CONFIG_DIR and $CONFIG_DIR exist; keeping $CONFIG_DIR, remove the old one yourself"
    else
        info "Migrating from mic-dnd: moving $OLD_CONFIG_DIR to $CONFIG_DIR"
        mkdir -p "$(dirname "$CONFIG_DIR")"
        mv "$OLD_CONFIG_DIR" "$CONFIG_DIR"
    fi
fi

if [[ -e "$CONFIG" ]]; then
    # Move app passwords stored under the old keyring service name. The password is
    # passed to secret-tool via stdin, never on the command line.
    python3 - "$CONFIG" <<'EOF'
import subprocess, sys, tomllib
with open(sys.argv[1], "rb") as f:
    accounts = tomllib.load(f).get("accounts", [])
def lookup(service, url, user):
    return subprocess.run(["secret-tool", "lookup", "service", service, "url", url, "user", user],
                          capture_output=True, text=True).stdout.strip()
for a in accounts:
    url, user = a["url"].rstrip("/"), a["user"]
    old = lookup("mic-dnd", url, user)
    if not old:
        continue
    if not lookup("on-air", url, user):
        subprocess.run(["secret-tool", "store", "--label", f"on-air: {user}@{url}",
                        "service", "on-air", "url", url, "user", user], input=old, text=True, check=True)
        print(f"==> Migrating from mic-dnd: moved app password for {user}@{url} in the keyring")
    subprocess.run(["secret-tool", "clear", "service", "mic-dnd", "url", url, "user", user], check=False)
EOF
fi

if [[ -e "$BIN_DIR/mic-dnd.py" ]] || compgen -G "$HOME/.local/share/icons/mic-dnd-*" >/dev/null; then
    info "Migrating from mic-dnd: removing the old script and generated cursor themes"
    rm -f "$BIN_DIR/mic-dnd.py"
    rm -rf "$HOME"/.local/share/icons/mic-dnd-*
fi
if [[ "$(gsettings get org.gnome.desktop.interface cursor-theme)" == "'mic-dnd-"* ]]; then
    gsettings reset org.gnome.desktop.interface cursor-theme
    gsettings reset org.gnome.desktop.interface cursor-size
fi

# --- script --------------------------------------------------------------------
info "Installing on-air.py to $BIN_DIR"
install -Dm755 "$SRC_DIR/on-air.py" "$BIN_DIR/on-air.py"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "$BIN_DIR is not in your PATH; call the script as $BIN_DIR/on-air.py" ;;
esac

# --- configuration -------------------------------------------------------------
new_config=false
if [[ -e "$CONFIG" ]]; then
    info "Keeping existing configuration $CONFIG"
else
    info "Creating configuration $CONFIG"
    install -Dm600 "$SRC_DIR/config.example.toml" "$CONFIG"
    new_config=true
fi
chmod 700 "$CONFIG_DIR"

if $new_config && ask "Edit the configuration now to add your Nextcloud accounts?"; then
    "${VISUAL:-${EDITOR:-nano}}" "$CONFIG"
fi

if grep -Eq '^[[:space:]]*url[[:space:]]*=.*example[0-9]*\.com' "$CONFIG"; then
    warn "$CONFIG still contains the example accounts (example.com).
         Edit it, then run: $BIN_DIR/on-air.py --set-password"
elif grep -q '^[[:space:]]*\[\[accounts\]\]' "$CONFIG"; then
    if [[ -t 0 ]]; then
        # Asks per account: stores a missing password, and for an existing one
        # checks it against the server and asks whether to keep or replace it.
        info "Checking Nextcloud app passwords in GNOME Keyring"
        "$BIN_DIR/on-air.py" --set-password
    else
        info "Not interactive, skipping app passwords. Run later: $BIN_DIR/on-air.py --set-password"
    fi
else
    info "No Nextcloud accounts configured, only GNOME Do Not Disturb will be used"
fi

# --- systemd service -----------------------------------------------------------
info "Installing systemd user service to $UNIT_DIR"
install -Dm644 "$SRC_DIR/on-air.service" "$UNIT_DIR/on-air.service"
systemctl --user daemon-reload
systemctl --user enable on-air.service
# restart (not just start) so an update takes effect immediately
systemctl --user restart on-air.service

if systemctl --user --quiet is-active on-air.service; then
    info "Done. on-air is running and will start automatically at login."
    echo "    Log:    journalctl --user -u on-air -f"
    echo "    Status: systemctl --user status on-air"
else
    die "the service did not start, see: journalctl --user -u on-air"
fi
