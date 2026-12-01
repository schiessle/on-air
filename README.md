<!--
SPDX-FileCopyrightText: 2026 Björn Schießle

SPDX-License-Identifier: GPL-3.0-or-later
-->

# on-air

Adapt your GNOME desktop automatically while you are "on air": **Do Not Disturb**
while you are in a call, and a **highlighted mouse cursor** while you share your screen.

`on-air` is a small background service for GNOME desktops using PipeWire. It
treats "an application is using the microphone" as "I'm in an audio or video call",
regardless of which tool you use (Nextcloud Talk, Teams, Webex, Zoom, Jitsi,
a browser, …).

While the microphone is in use it:

- turns on GNOME's **Do Not Disturb** (the same switch as in the quick settings menu),
- keeps the **screen from locking** (and from dimming or suspending) even if you don't
  touch the mouse or keyboard for a while, and
- sets your **Nextcloud user status** to *Do not disturb* with the message "📞 In a call"
  on every configured Nextcloud account.

When the microphone is released, the previous GNOME setting and Nextcloud status
(including a custom status message and its "clear at" time) are restored, and the
screen locks again after your normal idle time.

While you **share your screen** it also makes the mouse cursor bigger (48 px) and
colors it blue (#0082C9), so the people watching can follow it more easily. When
screen sharing stops, the previous cursor size and theme are restored.

## How it works

- The service listens to PipeWire events via `pactl subscribe` and checks which
  applications are recording (`pactl list source-outputs`).
- DND is switched on after the microphone has been in use for `activate_delay`
  seconds (default 1 s) and switched off after it has been released for
  `deactivate_delay` seconds (default 5 s), so short interruptions such as switching
  audio devices don't make the status flicker.
- These are **not** treated as a call:
  - volume level meters (e.g. pavucontrol, GNOME Settings)
  - apps that record the speaker output instead of the microphone (e.g. screen recorders)
  - paused (corked) streams
  - apps listed in `ignore_apps`
- A microphone that is muted *inside* a call app still counts as in use, because the
  app keeps the device open for the whole call.
- Nextcloud is updated through the
  [user status OCS API](https://docs.nextcloud.com/server/latest/developer_manual/client_apis/OCS/ocs-status-api.html)
  using an app password stored in GNOME Keyring.
- The screen lock is prevented with an "idle" inhibitor from the GNOME session
  manager, the same mechanism video players use. GNOME ties it to the service's
  D-Bus connection, so it is released as soon as the call ends, and also if the
  service stops or crashes. While a call is running it shows up in
  `gnome-session-inhibit --list` as `on-air: In a call (idle)`. You can still lock
  the screen manually at any time.
- When the service is stopped, any DND state it set is restored.

### Screen sharing

- On GNOME (Wayland), every screen share – whether started from a browser, Teams,
  Webex, Nextcloud Talk or another app – runs through GNOME's screen cast service.
  It shows up in PipeWire as a video stream created by `gnome-shell`. The service
  watches for it with `pw-mon` and `pw-dump`.
- GNOME's built-in screen recorder uses the same mechanism, so the cursor changes
  while recording, too.
- GNOME has no setting for the cursor color. The first time it's needed, the service
  creates a recolored copy of your current cursor theme in
  `~/.local/share/icons/on-air-<theme>-<color>` and switches `cursor-theme` to it
  while you share. The black body of the cursor takes the configured color; the
  white outline and the shadow stay as they are.
- Size and theme are only restored if they still have the values the service set,
  so changes you make during the share are kept.
- If the service is killed while you are sharing (so it cannot restore anything), it
  resets the cursor size and theme to the GNOME defaults the next time it starts.
- Some applications only pick up a cursor change when they are restarted, so their
  cursor may not change.

## Requirements

- GNOME with PipeWire (`pipewire-pulse`) – the default on Fedora Workstation
- `python3` (3.11 or newer) with `python3-gobject`, `pactl`, `pw-dump`, `pw-mon`, `gsettings` and `secret-tool`

On Fedora all of these are normally installed already. If one is missing:

```bash
sudo dnf install python3 python3-gobject pulseaudio-utils pipewire-utils glib2 libsecret
```

## Installation

### Quick setup

Run the setup script from the cloned repository as your normal user (not as root):

```bash
./setup.sh
```

It performs all of the manual steps below:

1. checks the requirements
2. installs `on-air.py` to `~/.local/bin` (mode 755)
3. creates `~/.config/on-air/config.toml` from the example (mode 600) if it doesn't
   exist yet, and offers to open it in your editor (`$VISUAL`, `$EDITOR` or `nano`)
4. asks for a Nextcloud app password for every configured account that doesn't have
   one in GNOME Keyring yet (see step 3 below on how to create them); for accounts
   that already have one, it checks the password against the server and asks whether
   to keep or replace it
5. installs, enables and (re)starts the systemd user service

Running `./setup.sh` again is safe. It replaces the script and the service file
and restarts the service, but keeps your existing `config.toml`. Stored passwords
that still work are kept if you just press Enter. Use it to update after pulling a
new version.

### Manual setup

If you prefer to do it by hand, or want to see exactly what gets installed, follow
these steps. Run the commands from the directory where you cloned this repository.

#### 1. Install the script

Copy `on-air.py` to `~/.local/bin`, which is where the systemd service expects it:

```bash
install -Dm755 on-air.py ~/.local/bin/on-air.py
```

`install -Dm755` creates `~/.local/bin` if needed and makes the script executable.
On Fedora `~/.local/bin` is already in your `PATH`, so afterwards you can run
`on-air.py` from anywhere.

#### 2. Create the configuration

```bash
install -Dm600 config.example.toml ~/.config/on-air/config.toml
```

Mode 600 keeps the file (your server URLs and user names) readable only by you.

Edit `~/.config/on-air/config.toml` and list your Nextcloud accounts:

```toml
[[accounts]]
url = "https://cloud.example.com"
user = "alice"
```

Add one `[[accounts]]` block per Nextcloud server. Remove all of them if you
only want the GNOME part.

All options:

| Option             | Default             | Description                                                    |
|--------------------|---------------------|----------------------------------------------------------------|
| `activate_delay`   | `1.0`               | Seconds the mic must be in use before DND is switched on       |
| `deactivate_delay` | `5.0`               | Seconds the mic must be released before the state is restored  |
| `gnome`            | `true`              | Also toggle GNOME's Do Not Disturb                             |
| `prevent_lock`     | `true`              | Keep the screen from dimming, locking or suspending during a call |
| `status_message`   | `"In a call"`       | Nextcloud status message during a call                         |
| `status_icon`      | `"📞"`              | Nextcloud status icon during a call                            |
| `ignore_apps`      | level meters etc.   | App names or binaries whose recording should not count as a call |
| `accounts`         | none                | Nextcloud accounts (`url`, `user`)                             |

Screen sharing options, in the `[screen_share]` section:

| Option         | Default     | Description                                                   |
|----------------|-------------|---------------------------------------------------------------|
| `enabled`      | `true`      | Change the cursor while the screen is shared                  |
| `cursor_size`  | `48`        | Cursor size while sharing; `0` leaves the size unchanged       |
| `cursor_color` | `"#0082C9"` | Cursor color while sharing; `""` leaves the color unchanged    |

Like `[[accounts]]`, the `[screen_share]` section has to come after the top-level
options. Without it, the defaults above are used.

#### 3. Store a Nextcloud app password

For every configured account, create an app password in the Nextcloud web
interface: **Settings → Security → Devices & sessions → Create new app password**.

Then store it in GNOME Keyring:

```bash
on-air.py --set-password
```

The script goes through the configured accounts in turn:

- **no password stored yet**: it asks for one
- **password stored and accepted by the server**: it asks whether to keep it (default: keep)
- **password stored but rejected by the server** (revoked or mistyped): it asks whether to
  replace it (default: replace)

You can run it again at any time, for example after adding an account or revoking an
app password. The passwords are stored in the keyring, never in the config file. You can check that an entry
exists with:

```bash
secret-tool lookup service on-air url https://cloud.example.com user alice
```

#### 4. Test it

```bash
on-air.py
```

Start a call (or `pw-record /tmp/test.wav`). The log should show
`do not disturb on`, and after you hang up, `status restored`. Stop it with Ctrl+C.

`on-air.py --status` shows which applications are using the microphone right now.

#### 5. Start it automatically at login

Install the systemd user service and enable it:

```bash
mkdir -p ~/.config/systemd/user
cp on-air.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now on-air.service
```

`enable` makes the service start every time you log in to your graphical session
(it is tied to `graphical-session.target`), and `--now` also starts it right away.

The service runs `~/.local/bin/on-air.py`. If you installed the script somewhere
else, change the `ExecStart=` line in `~/.config/systemd/user/on-air.service`.

#### Updating

After pulling a new version, either run `./setup.sh` again or copy the script
and restart the service by hand:

```bash
install -Dm755 on-air.py ~/.local/bin/on-air.py
systemctl --user restart on-air
```

If `on-air.service` changed as well, copy it again and run
`systemctl --user daemon-reload` before restarting.

#### Upgrading from mic-dnd

This project used to be called `mic-dnd`. `./setup.sh` migrates an existing
installation automatically:

- stops, disables and removes `mic-dnd.service`
- moves `~/.config/mic-dnd/` to `~/.config/on-air/`
- moves the stored app passwords in GNOME Keyring from `service=mic-dnd` to `service=on-air`
- removes `~/.local/bin/mic-dnd.py` and the generated `~/.local/share/icons/mic-dnd-*`
  cursor themes

## Managing the service

```bash
systemctl --user status on-air       # is it running?
journalctl --user -u on-air -f       # follow the log
systemctl --user restart on-air      # apply config changes
systemctl --user disable --now on-air   # stop it and don't start at login
```

After changing `config.toml`, restart the service. After editing
`on-air.service`, run `systemctl --user daemon-reload` first.

## Troubleshooting

- **`no app password in keyring`**: run `on-air.py --set-password` again and
  check the URL in the config matches exactly (with `https://`, no trailing slash
  needed).
- **DND switches on although no call is running**: run `on-air.py --status` to
  see which app holds the microphone and add its name to `ignore_apps`.
- **Nextcloud errors (HTTP 401)**: the app password was revoked or mistyped;
  create a new one and store it again.
- **Status is restored to "online" instead of my previous status**: if your
  previous status was set automatically rather than by you, the service
  sets it back to *online*.
- **I changed my status during a call**: when the call ends, the service restores
  the status it saved at the start of the call, so changes made during the call are
  overwritten.

## License

Copyright © 2026 Björn Schießle

This program is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

You should have received a copy of the GNU General Public License along with this
program (see [`COPYING`](COPYING)). If not, see <https://www.gnu.org/licenses/>.
