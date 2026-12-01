#!/usr/bin/python3

# SPDX-FileCopyrightText: 2026 Björn Schießle
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""on-air: adapt the desktop while you are live in a call or sharing your screen.

Microphone in use -> GNOME and Nextcloud "Do not disturb".
Screen shared     -> bigger, colored mouse cursor.

Watches PipeWire (through its PulseAudio interface) for recording streams. As soon as
any application captures from a real microphone, GNOME notification banners are
disabled and the Nextcloud user status is set to DND with an "In a call" message on
every configured account. When the microphone is released, the previous state is
restored.

While the screen is shared (a GNOME/Mutter screen cast is running), the mouse cursor
is made bigger and recolored so viewers can follow it more easily.
"""

import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from pathlib import Path

APP = "on-air"
CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP / "config.toml"

DEFAULTS = {
    "activate_delay": 1.0,     # seconds the mic must be active before switching to DND
    "deactivate_delay": 5.0,   # grace period after the mic is released before restoring
    "gnome": True,
    "prevent_lock": True,      # keep the screen from dimming/locking during a call
    "status_message": "In a call",
    "status_icon": "📞",
    # Applications (application.name or application.process.binary, case-insensitive)
    # whose recording streams should not trigger DND.
    "ignore_apps": ["pavucontrol", "gnome-control-center", "easyeffects", "gnome-settings-daemon"],
    "accounts": [],
    "screen_share": {
        "enabled": True,
        "cursor_size": 48,          # 0 = leave the size unchanged
        "cursor_color": "#0082C9",  # "" = leave the color unchanged
    },
}

# Screen sharing reacts faster than the mic: the cursor should change right away.
SCREEN_ACTIVATE_DELAY = 0.5
SCREEN_DEACTIVATE_DELAY = 1.0

log = logging.getLogger(APP)


# --------------------------------------------------------------------------- mic

def _pactl_json(*args):
    out = subprocess.run(["pactl", "-f", "json", *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out or "[]")


def active_mic_users(ignore_apps):
    """Return the names of applications currently recording from a real source."""
    sources = {s["index"]: s for s in _pactl_json("list", "sources")}
    users = []
    for so in _pactl_json("list", "source-outputs"):
        props = so.get("properties", {})
        name = props.get("application.name") or props.get("node.name") or "?"
        binary = props.get("application.process.binary", "")
        if {name.lower(), binary.lower()} & ignore_apps:
            continue
        if props.get("media.name", "").lower() == "peak detect":   # level meters
            continue
        if so.get("corked"):
            continue
        src = sources.get(so.get("source"), {})
        if src.get("name", "").endswith(".monitor") or src.get("properties", {}).get("device.class") == "monitor":
            continue  # recording the speaker output (screen recorder etc.), not the mic
        users.append(name)
    return users


# ------------------------------------------------------------------ screen cast

def active_screen_casts():
    """Return a description for each running GNOME (Mutter) screen cast.

    Every screen share on GNOME Wayland - via the desktop portal from a browser,
    Teams, Webex, Talk, ... - is a PipeWire video stream created by gnome-shell.
    """
    objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, check=True).stdout or "[]")
    nodes = {o["id"]: (o.get("info") or {}).get("props") or {} for o in objs if o.get("type", "").endswith(":Node")}
    casts = []
    for nid, props in nodes.items():
        if props.get("media.class") != "Stream/Output/Video":
            continue
        if "gnome-shell" not in (props.get("node.name"), props.get("application.process.binary")):
            continue
        viewers = sorted({
            nodes.get(o["info"]["input-node-id"], {}).get("application.name") or
            nodes.get(o["info"]["input-node-id"], {}).get("node.name") or "?"
            for o in objs
            if o.get("type", "").endswith(":Link") and (o.get("info") or {}).get("output-node-id") == nid
        })
        casts.append(f"screen cast to {', '.join(viewers)}" if viewers else "screen cast")
    return casts


# ---------------------------------------------------------------------- gsettings

def gget(schema, key):
    return subprocess.run(["gsettings", "get", schema, key], capture_output=True, text=True).stdout.strip()


def gset(schema, key, value):
    subprocess.run(["gsettings", "set", schema, key, str(value)], check=False)


# ------------------------------------------------------------------------ cursor

ICON_DIRS = [Path.home() / ".local/share/icons", Path.home() / ".icons",
             Path("/usr/local/share/icons"), Path("/usr/share/icons")]
XCURSOR_IMAGE = 0xFFFD0002


def _recolor_xcursor(data, rgb):
    """Recolor an Xcursor file: dark pixels become `rgb`, light ones stay white.

    Pixels are premultiplied ARGB. Semi-transparent pixels (the drop shadow) are
    blended back towards their original value so the shadow stays dark.
    """
    data = bytearray(data)
    _, _, _, ntoc = struct.unpack_from("<4sIII", data, 0)
    cache = {}
    for i in range(ntoc):
        typ, _, pos = struct.unpack_from("<III", data, 16 + 12 * i)
        if typ != XCURSOR_IMAGE:
            continue
        hsize, _, _, _, width, height = struct.unpack_from("<IIIIII", data, pos)
        start = pos + hsize
        pixels = memoryview(data)[start:start + 4 * width * height].cast("I")
        for j, v in enumerate(pixels):
            new = cache.get(v)
            if new is None:
                a, r, g, b = v >> 24, (v >> 16) & 255, (v >> 8) & 255, v & 255
                if a == 0:
                    new = v
                else:
                    r, g, b = (min(255, c * 255 // a) for c in (r, g, b))   # un-premultiply
                    light = (0.299 * r + 0.587 * g + 0.114 * b) / 255
                    w = max(0.0, (a - 128) / 127)                          # 0 for shadow, 1 for body
                    r, g, b = (round(o + (t + (255 - t) * light - o) * w)
                               for o, t in zip((r, g, b), rgb))
                    r, g, b = (c * a // 255 for c in (r, g, b))             # premultiply again
                    new = (a << 24) | (r << 16) | (g << 8) | b
                cache[v] = new
            pixels[j] = new
        pixels.release()
    return bytes(data)


def colored_cursor_theme(base, color):
    """Return the name of a copy of cursor theme `base` recolored to `color`, building it if needed."""
    rgb = tuple(int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    name = f"{APP}-{re.sub(r'[^a-z0-9]+', '-', base.lower())}-{color.lstrip('#').lower()}"
    dest = ICON_DIRS[0] / name
    if (dest / "cursors").is_dir():
        return name
    src = next((d / base / "cursors" for d in ICON_DIRS if (d / base / "cursors").is_dir()), None)
    if src is None:
        raise RuntimeError(f"cursor theme {base!r} not found")
    log.info("cursor: building recolored theme %s from %s", name, src)
    tmp = dest.with_name(dest.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "cursors").mkdir(parents=True)
    for entry in src.iterdir():
        target = tmp / "cursors" / entry.name
        if entry.is_symlink():
            target.symlink_to(os.readlink(entry))
        elif entry.is_file():
            target.write_bytes(_recolor_xcursor(entry.read_bytes(), rgb))
    (tmp / "index.theme").write_text(
        f"[Icon Theme]\nName={APP} {base} {color}\nComment=Generated by {APP} for screen sharing\nInherits={base}\n")
    tmp.rename(dest)
    return name


class Cursor:
    """Bigger, colored mouse cursor while the screen is shared."""
    SCHEMA = "org.gnome.desktop.interface"

    def __init__(self, size, color):
        self.size = int(size or 0)
        self.color = color or ""
        if self.color and not re.fullmatch(r"#?[0-9A-Fa-f]{6}", self.color):
            raise ValueError(f"cursor_color must look like #0082C9, not {self.color!r}")
        self.saved = {}   # key -> (previous value, value we set)

    @classmethod
    def cleanup_leftovers(cls):
        """Reset a recolored theme left behind if the service was killed while sharing."""
        theme = gget(cls.SCHEMA, "cursor-theme").strip("'")
        if theme.startswith(f"{APP}-"):
            log.info("cursor: resetting leftover theme %s", theme)
            subprocess.run(["gsettings", "reset", cls.SCHEMA, "cursor-theme"], check=False)
            subprocess.run(["gsettings", "reset", cls.SCHEMA, "cursor-size"], check=False)

    def _set(self, key, value):
        prev = gget(self.SCHEMA, key)
        gset(self.SCHEMA, key, value)
        self.saved[key] = (prev, gget(self.SCHEMA, key))

    def activate(self):
        self.saved = {}
        if self.size:
            self._set("cursor-size", self.size)
        if self.color:
            base = gget(self.SCHEMA, "cursor-theme").strip("'")
            self._set("cursor-theme", colored_cursor_theme(base, self.color))
        log.info("cursor: screen sharing look on (size %s, color %s)", self.size or "unchanged", self.color or "unchanged")

    def restore(self):
        for key, (prev, ours) in self.saved.items():
            if gget(self.SCHEMA, key) == ours:   # don't override changes made during the share
                gset(self.SCHEMA, key, prev)
        if self.saved:
            log.info("cursor: restored")
        self.saved = {}


# ------------------------------------------------------------------------- gnome

class IdleInhibitor:
    """Keeps GNOME from going idle (screen dimming, lock, automatic suspend) during a call.

    Takes an "idle" inhibitor from the GNOME session manager - the same mechanism
    video players use. GNOME ties it to this process's D-Bus connection, so it is
    released automatically if on-air exits or is killed.
    """
    INHIBIT_IDLE = 8

    def __init__(self):
        self.cookie = None
        self.bus = None

    def _call(self, method, args, reply):
        try:
            from gi.repository import Gio, GLib   # python3-gobject, only needed for this feature
        except ImportError as e:
            raise RuntimeError(f"python3-gobject is required to prevent the screen lock ({e})")
        try:
            if self.bus is None:
                self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            return self.bus.call_sync("org.gnome.SessionManager", "/org/gnome/SessionManager",
                                      "org.gnome.SessionManager", method, GLib.Variant(*args),
                                      GLib.VariantType(reply) if reply else None,
                                      Gio.DBusCallFlags.NONE, -1, None)
        except GLib.Error as e:
            raise RuntimeError(f"GNOME session manager: {e.message}")

    def activate(self):
        if self.cookie is None:
            self.cookie = self._call("Inhibit", ("(susu)", (APP, 0, "In a call", self.INHIBIT_IDLE)), "(u)")[0]
            log.info("screen lock: prevented while in the call")

    def restore(self):
        if self.cookie is not None:
            cookie, self.cookie = self.cookie, None
            self._call("Uninhibit", ("(u)", (cookie,)), None)
            log.info("screen lock: allowed again")


class Gnome:
    KEY = ("org.gnome.desktop.notifications", "show-banners")

    def __init__(self):
        self.saved = None

    def activate(self):
        current = gget(*self.KEY)
        if current == "false":
            # Already in DND (set by the user or another tool) - leave it alone, and
            # don't "restore" it afterwards either.
            self.saved = None
            log.info("GNOME: already in do not disturb, leaving it untouched")
            return
        self.saved = current
        gset(*self.KEY, "false")
        log.info("GNOME: do not disturb on")

    def restore(self):
        if self.saved is None:
            return
        if gget(*self.KEY) != "false":
            # Someone else already switched DND off during the call - respect that.
            log.info("GNOME: do not disturb was already switched off, nothing to restore")
            self.saved = None
            return
        gset(*self.KEY, self.saved)
        log.info("GNOME: notifications restored (show-banners=%s)", self.saved)
        self.saved = None


# --------------------------------------------------------------------- nextcloud

def lookup_password(url, user):
    res = subprocess.run(["secret-tool", "lookup", "service", APP, "url", url, "user", user],
                         capture_output=True, text=True)
    return res.stdout.strip() or None


class Nextcloud:
    API = "/ocs/v2.php/apps/user_status/api/v1/user_status"

    def __init__(self, url, user, message, icon):
        self.url = url.rstrip("/")
        self.user = user
        self.message = message
        self.icon = icon
        self.saved = None

    def _req(self, method, path, data=None):
        password = lookup_password(self.url, self.user)
        if not password:
            raise RuntimeError(f"no app password in keyring for {self.user}@{self.url} (run: {sys.argv[0]} --set-password)")
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(self.url + self.API + path, data=body, method=method)
        req.add_header("Authorization", "Basic " + b64encode(f"{self.user}:{password}".encode()).decode())
        req.add_header("OCS-APIRequest", "true")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.load(resp)["ocs"]["data"]

    def activate(self):
        cur = self._req("GET", "")
        if self.saved is None:
            self.saved = cur
        self._req("PUT", "/status", {"statusType": "dnd"})
        self._req("PUT", "/message/custom", {"statusIcon": self.icon, "message": self.message})
        log.info("Nextcloud %s: do not disturb on (was %s)", self.url, cur.get("status"))

    def restore(self):
        prev, self.saved = self.saved, None
        if prev is None:
            return
        status = prev.get("status") if prev.get("statusIsUserDefined") else "online"
        if status in (None, "offline"):
            status = "invisible" if prev.get("statusIsUserDefined") else "online"
        self._req("PUT", "/status", {"statusType": status})
        if prev.get("messageId"):
            self._req("PUT", "/message/predefined",
                      {"messageId": prev["messageId"], **({"clearAt": prev["clearAt"]} if prev.get("clearAt") else {})})
        elif prev.get("message") or prev.get("icon"):
            data = {"message": prev.get("message") or ""}
            if prev.get("icon"):
                data["statusIcon"] = prev["icon"]
            if prev.get("clearAt"):
                data["clearAt"] = prev["clearAt"]
            self._req("PUT", "/message/custom", data)
        else:
            self._req("DELETE", "/message")
        log.info("Nextcloud %s: status restored to %s", self.url, status)


# ---------------------------------------------------------------------- daemon

class Trigger:
    """Switches a set of targets on while `probe()` reports activity, with debouncing."""

    def __init__(self, name, probe, targets, on_delay, off_delay, active_msg):
        self.name = name
        self.active_msg = active_msg
        self.probe = probe
        self.targets = targets
        self.delays = {True: on_delay, False: off_delay}
        self.active = False
        self.lock = threading.Lock()
        self.timer = None
        self.pending = None
        self.poke_timer = None

    def poke(self):
        """Re-check soon; bursts of events are coalesced into one check."""
        if self.poke_timer and self.poke_timer.is_alive():
            return
        self.poke_timer = threading.Timer(0.3, self.evaluate)
        self.poke_timer.daemon = True
        self.poke_timer.start()

    def _probe(self):
        try:
            return self.probe()
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as e:
            log.warning("%s: cannot query PipeWire: %s", self.name, e)
            return None

    def evaluate(self):
        users = self._probe()
        if users is None:
            return
        want = bool(users)
        if self.timer and self.timer.is_alive():
            if self.pending == want:
                return              # already waiting to switch to this state
            self.timer.cancel()
        self.timer = None
        if want == self.active:
            return
        self.pending = want
        if want:
            log.info("%s: %s", self.active_msg, ", ".join(users))
        self.timer = threading.Timer(self.delays[want], self._confirm, args=(want,))
        self.timer.daemon = True
        self.timer.start()

    def _confirm(self, want):
        users = self._probe()
        if users is not None and bool(users) == want:
            self.apply(want)

    def apply(self, on):
        with self.lock:
            if on == self.active:
                return
            self.active = on
            for t in self.targets:
                try:
                    t.activate() if on else t.restore()
                except (OSError, urllib.error.URLError, RuntimeError, KeyError, ValueError) as e:
                    log.warning("%s failed: %s", type(t).__name__, e)

    def stop(self):
        for t in (self.timer, self.poke_timer):
            if t:
                t.cancel()
        self.apply(False)


def describe(target):
    return {Gnome: lambda t: "GNOME do not disturb", Cursor: lambda t: "cursor",
            IdleInhibitor: lambda t: "prevent screen lock"}.get(
        type(target), lambda t: t.url)(target)


class Daemon:
    def __init__(self, cfg):
        ignore = {a.lower() for a in cfg["ignore_apps"]}
        mic_targets = ([Gnome()] if cfg["gnome"] else []) + \
                      ([IdleInhibitor()] if cfg["prevent_lock"] else []) + [
            Nextcloud(a["url"], a["user"], cfg["status_message"], cfg["status_icon"]) for a in cfg["accounts"]
        ]
        self.triggers = []
        self.watchers = []
        if mic_targets:
            mic = Trigger("microphone", lambda: active_mic_users(ignore), mic_targets,
                          cfg["activate_delay"], cfg["deactivate_delay"], "microphone in use by")
            self.triggers.append(mic)
            self.watchers.append((["pactl", "subscribe"],
                                  lambda l: "source-output" in l or "on source #" in l or "on server" in l, mic))
        sc = {**DEFAULTS["screen_share"], **cfg.get("screen_share", {})}
        if sc["enabled"] and (sc["cursor_size"] or sc["cursor_color"]):
            screen = Trigger("screen", active_screen_casts, [Cursor(sc["cursor_size"], sc["cursor_color"])],
                             SCREEN_ACTIVATE_DELAY, SCREEN_DEACTIVATE_DELAY, "screen shared via")
            self.triggers.append(screen)
            self.watchers.append((["pw-mon", "-N", "-o", "-a"],
                                  lambda l: l.lstrip().startswith(("added:", "removed:")), screen))
        self.procs = []

    def _watch(self, cmd, relevant, trigger):
        while True:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(proc)
            for line in proc.stdout:
                if relevant(line):
                    trigger.poke()
            proc.wait()
            self.procs.remove(proc)
            log.warning("%s exited (%s), restarting", cmd[0], proc.returncode)
            threading.Event().wait(3)
            trigger.poke()

    def shutdown(self, *_):
        log.info("shutting down, restoring state")
        for t in self.triggers:
            t.stop()
        for p in list(self.procs):
            p.terminate()
        sys.exit(0)

    def run(self):
        signal.signal(signal.SIGTERM, self.shutdown)
        signal.signal(signal.SIGINT, self.shutdown)
        Cursor.cleanup_leftovers()
        for t in self.triggers:
            log.info("watching %s; targets: %s", t.name, ", ".join(map(describe, t.targets)))
        if not self.triggers:
            log.warning("nothing to do - check %s", CONFIG_PATH)
        for cmd, relevant, trigger in self.watchers:
            threading.Thread(target=self._watch, args=(cmd, relevant, trigger), daemon=True).start()
            trigger.evaluate()
        while True:
            signal.pause()


# ------------------------------------------------------------------------ cli

def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def check_password(url, user):
    """Return 'missing', 'valid', 'invalid' or 'unreachable' for the stored app password."""
    if not lookup_password(url, user):
        return "missing"
    try:
        Nextcloud(url, user, "", "")._req("GET", "")
        return "valid"
    except urllib.error.HTTPError as e:
        return "invalid" if e.code in (401, 403) else "unreachable"
    except (OSError, ValueError, KeyError):
        return "unreachable"


def confirm(question, default=True):
    reply = input(f"{question} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    return default if not reply else reply.startswith("y")


def set_password(cfg):
    if not cfg["accounts"]:
        sys.exit(f"No accounts configured in {CONFIG_PATH}")
    for a in cfg["accounts"]:
        url, user = a["url"].rstrip("/"), a["user"]
        print(f"\nNextcloud account {user} @ {url}")
        state = check_password(url, user)
        if state == "valid":
            print("  An app password is stored and the server accepts it.")
            if confirm("  Keep it?"):
                continue
        elif state == "invalid":
            print("  An app password is stored, but the server rejects it (revoked or mistyped).")
            if not confirm("  Replace it?"):
                continue
        elif state == "unreachable":
            print("  An app password is stored, but the server could not be reached to check it.")
            if confirm("  Keep it?"):
                continue
        print("  Create an app password in Nextcloud: Settings → Security → Devices & sessions")
        subprocess.run(["secret-tool", "store", "--label", f"{APP}: {user}@{url}",
                        "service", APP, "url", url, "user", user], check=True)
        print("  Stored." if check_password(url, user) == "valid"
              else "  Stored, but the server did not accept it - check the password and the user name.")


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = load_config()
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--set-password":
        set_password(cfg)
    elif arg == "--status":
        print("microphone in use by:", ", ".join(active_mic_users({a.lower() for a in cfg["ignore_apps"]})) or "nobody")
        print("screen shared:      ", ", ".join(active_screen_casts()) or "no")
    elif arg in ("", "--run"):
        Daemon(cfg).run()
    else:
        sys.exit(f"usage: {sys.argv[0]} [--run | --set-password | --status]")


if __name__ == "__main__":
    main()
