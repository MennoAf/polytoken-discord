# Raspberry Pi installation

This guide targets a Raspberry Pi 4 with 8 GB RAM, 64-bit Raspberry Pi OS Lite,
and cloud model access configured in Polytoken. It covers initial remote access
from a Mac and a phone, followed by a separate bridge account, `polybot`.
You need suitable Pi power and cooling, boot storage and a way to write it, and
an internet connection. This guide installs bridge 0.2.0, pinned to Polytoken 0.9.11 and Python
3.12; execution on your Pi remains a live validation step.

The examples use the administrator account `jason`. Replace that name if your
administrator account differs. The bridge account needs no sudo privileges.

## 0. Prepare the OS and remote access

Skip this section if your Pi already has working 64-bit Raspberry Pi OS,
OpenSSH, and Tailscale. Otherwise, start on the **Mac**.

### Write Raspberry Pi OS and enable SSH

Create an SSH key for the Mac, with a passphrase. If this filename already
exists, reuse the key or choose a different filename; do not overwrite it.

```bash
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
ssh-keygen -t ed25519 -a 64 -f "$HOME/.ssh/pi_agent" -C "mac-to-agent-pi"
cat "$HOME/.ssh/pi_agent.pub"
```

Install [Raspberry Pi Imager](https://www.raspberrypi.com/software/). Select the
Pi 4, **Raspberry Pi OS Lite (64-bit)**, and the intended boot storage. Writing
the image erases that selected storage. In OS customisation, set the hostname
to `agent-pi`, create the administrator `jason` with a password, configure your
locale and Wi-Fi if needed, and enable SSH with public-key authentication.
Paste the Mac's public key from the command above. Ethernet can be used instead
of Wi-Fi. Finish writing and verifying the image, insert the storage, and boot
the Pi. These choices follow the official [headless setup instructions](https://www.raspberrypi.com/documentation/computers/getting-started.html)
and [SSH key guidance](https://www.raspberrypi.com/documentation/computers/remote-access.html).

From the Mac, connect over the local network:

```bash
ssh -o IdentitiesOnly=yes -i "$HOME/.ssh/pi_agent" jason@agent-pi.local
```

If the `.local` hostname does not resolve, use the Pi's local IP address from
your router. **In that Pi SSH session**, check the architecture and update the
OS:

```bash
uname -m
dpkg --print-architecture
sudo apt update
sudo apt full-upgrade -y
sudo apt install -y curl ca-certificates git
sudo reboot
```

The architecture outputs must be `aarch64` and `arm64`. Reconnect after the Pi
reboots. If you installed a 32-bit OS, install the 64-bit image before continuing.

### Add Tailscale to the Pi, Mac, and phone

As `jason` on the Pi, install Tailscale and authenticate it:

```bash
curl -fsSL https://tailscale.com/install.sh -o "$HOME/install-tailscale.sh"
sh "$HOME/install-tailscale.sh"
sudo systemctl enable --now tailscaled
sudo tailscale up
tailscale ip -4
```

Open the authentication link on the Mac and sign in. Install Tailscale on the
[Mac](https://tailscale.com/docs/install/macos) and your phone:
[Android](https://tailscale.com/docs/install/android) or
[iPhone](https://tailscale.com/docs/install/ios). Sign both into the same
Tailscale network. On iPhone, allow Tailscale to add its VPN configuration when
prompted. The Pi commands follow Tailscale's
[Linux installation guide](https://tailscale.com/docs/install/linux).

From the Mac, replace `YOUR_PI_TAILSCALE_IP` with the address printed above:

```bash
ssh -o IdentitiesOnly=yes -i "$HOME/.ssh/pi_agent" jason@YOUR_PI_TAILSCALE_IP
```

This uses normal OpenSSH through Tailscale. No router port forwarding or
separate Tailscale SSH configuration is needed. Test this connection before
depending on remote access away from home.

### Android SSH with ConnectBot

Install [ConnectBot](https://connectbot.org/). Generate a separate
passphrase-protected Ed25519 key inside it and copy its **public** key. Add an
SSH host with username `jason`, the Pi's Tailscale IP, port 22, and the phone's
key. Follow ConnectBot's [key setup](https://connectbot.org/guides/ssh-keys/)
and [host setup](https://connectbot.org/guides/add-host/) instructions, then
authorize the phone's public key on the Pi using the shared steps below.

### iPhone SSH with Blink Shell

Install [Blink Shell](https://blink.sh/) and open its settings by entering
`config` in its terminal. In **Keys**, select **+**, then **Generate New**, and
create an Ed25519 key named `agent-pi-phone`. Copy its public key. Blink stores
the private key in the iOS Keychain; its current key-generation flow does not
ask for a key passphrase. See its [SSH key instructions](https://docs.blink.sh/basics/ssh-keys).

If you already have a dedicated phone key, **config → Keys → +** also opens
Blink's key-import assistant; the [official import instructions](https://docs.blink.sh/cloud-providers/aws#managing-log-in-with-keys)
describe importing an existing private key. Generating a separate phone key
keeps the Mac's private key on the Mac.

Under **config → Hosts → +**, set alias `agent-pi`, hostname to the Pi's
Tailscale IP, port `22`, user `jason`, and select `agent-pi-phone` in **Keys**.
Leave password authentication unused. After authorizing the public key below,
run `ssh agent-pi` in Blink. These fields follow Blink's
[host configuration documentation](https://docs.blink.sh/basics/hosts).

### Authorize and test the phone's SSH key

In the existing Pi SSH session from the Mac, as `jason`, append the phone's
public key on a new line:

```bash
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
nano "$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Keep the Mac's existing authorized key. On the phone's first SSH connection,
compare the host fingerprint to the value printed in the trusted Mac session.
Test with Tailscale connected on the phone and Wi-Fi disabled to confirm access
over mobile data. The private keys stay on their respective devices.

### Copy the bridge source to the Pi

Extract the supplied source archive on the Mac so you have a folder named
`polytoken-discord`. Open a terminal in that folder's parent directory and copy
it to `jason`'s home on the Pi:

```bash
scp -o IdentitiesOnly=yes -i "$HOME/.ssh/pi_agent" -r ./polytoken-discord \
  jason@YOUR_PI_TAILSCALE_IP:~/
```

Continue with the following section in your Pi SSH session.

## 1. Prepare the account and source folder

With the supplied `polytoken-discord` source folder in the administrator's home
directory on the Pi, run these commands **as `jason`**. The account-creation
command is for a new `polybot` account; reuse an existing non-sudo account if you
already created it for this bridge.

```bash
sudo apt update
sudo apt install -y curl ca-certificates git
sudo adduser --disabled-password --gecos "" polybot
sudo chmod 700 /home/polybot
sudo loginctl enable-linger polybot

sudo install -d -o polybot -g polybot -m 700 \
  /home/polybot/src/polytoken-discord
sudo cp -a "$HOME/polytoken-discord/." /home/polybot/src/polytoken-discord/
sudo chown -R polybot:polybot /home/polybot/src/polytoken-discord

sudo -iu polybot
```

The remaining commands run **as `polybot`**, unless stated otherwise.

```bash
umask 077
mkdir -p "$HOME/.local/bin" "$HOME/projects"
export PATH="$HOME/.local/bin:$PATH"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
```

Keep `~/.local/bin` on PATH in `~/.profile` for future logins. The service has its
own explicit PATH. The user-bus exports above are useful after `sudo -iu` and do
not need to be added to the system-wide environment.

## 2. Install the tested Polytoken binary

```bash
curl -fsS https://get.polytoken.dev -o "$HOME/install-polytoken.sh"
PT_VERSION=0.10.3 PT_INSTALL_DIR="$HOME/.local/bin" \
  bash "$HOME/install-polytoken.sh"
polytoken --version
```

The [official installer](https://docs.polytoken.dev/installation/) selects the
Linux ARM64 binary and verifies its published checksum. Version 0.10.3 is the
bridge's pinned target. Patch releases inside the 0.10 series are accepted
automatically; installing a new minor series later requires a compatibility
check first (`scripts/check-contracts.sh`).

Configure your provider and default model as this account:

```bash
polytoken config ui
polytoken config edit --user
```

Merge this block into Polytoken's **global** YAML configuration:

```yaml
updates:
  channel: stable
  automatic_check: false
```

Keep your provider/model settings when adding the block. These settings belong
to Polytoken's configuration, not the bridge TOML file. Step 5 validates them
after loading the provider environment. Complete any provider login and
first-launch license acknowledgement interactively as `polybot` before
starting the service.

Create or clone your actual project directories under `~/projects`, with
`polybot` owning the files it should edit. For example, this creates an empty
project folder the picker can discover:

```bash
mkdir -p "$HOME/projects/weft"
```

Git metadata is optional. Polytoken permission settings govern tool access;
a headless launch does not require a permission bypass.

## 3. Install the bridge in a fixed virtual environment

The package requires Python 3.12 or newer; the supplied dependency lock targets
**Python 3.12**. Use that version for this deployment. A newer Python version
requires regenerated and tested conditional dependencies. The following uses
uv to provision Python, install the hash-checked runtime dependencies, and
install the bridge without resolving those dependencies again. Systemd runs
the resulting executable directly.

```bash
curl -LsSf https://astral.sh/uv/install.sh -o "$HOME/install-uv.sh"
sh "$HOME/install-uv.sh"
export PATH="$HOME/.local/bin:$PATH"

uv python install 3.12
uv venv --python 3.12 "$HOME/.local/share/polytoken-discord/venv"
cd "$HOME/src/polytoken-discord"
uv pip install --python "$HOME/.local/share/polytoken-discord/venv/bin/python" \
  --require-hashes -r requirements.lock
uv pip install --python "$HOME/.local/share/polytoken-discord/venv/bin/python" \
  --no-deps .
```

See the [uv installation documentation](https://docs.astral.sh/uv/getting-started/installation/)
if uv is already managed through another installer.

## 4. Create the Discord application and configuration

In the [Discord Developer Portal](https://discord.com/developers/applications),
create an application and bot. Enable **Message Content Intent**. Invite the
application to your test guild with the `bot` and `applications.commands`
scopes. Give it View Channels, Send Messages, Read Message History, Add
Reactions, Manage Channels, Manage Threads, Create Public Threads, and Send
Messages in Threads. Add Reactions is used to acknowledge incoming messages.

Use Discord Developer Mode to copy the server ID and your user ID. A private
guild is simplest for initial use. `/pin` and `/project create` create channels with
visibility granted to the bot and configured owners and denied to `@everyone`.
`/bind` leaves existing channel permissions unchanged; check their audience
before routing project work there.

```bash
mkdir -p "$HOME/.config/polytoken-discord"
cp config.example.toml "$HOME/.config/polytoken-discord/config.toml"
chmod 600 "$HOME/.config/polytoken-discord/config.toml"
nano "$HOME/.config/polytoken-discord/config.toml"
```

Set the real guild and owner IDs. Keep `runtime.expected_version = "0.10.3"`.
Set `runtime.binary` to `/home/polybot/.local/bin/polytoken`. The example
`[discovery.roots.code]` points at `~/projects`; edit it if your code lives
elsewhere. The bridge refreshes immediate child folders every 30 seconds by
default. Add another named root when needed, or use depth 2 or 3 for nested
layouts. Hidden/build/vendor directories and directory symlinks are excluded.
The defaults cap a scan at 200 projects and 5,000 directory entries; the picker
reports a partial list if a limit or unavailable root prevents a complete scan.
Optional `[projects.NAME]` entries explicitly allow other directories.

New project folders need no new alias entry or service restart. `/pin` and
`/projects` also refresh immediately. Only configured roots and explicit
projects are available; Discord cannot supply an arbitrary host path.

Start with `max_sessions = 3`; actual capacity depends on the tools and subagents
those sessions launch.

Create the service's private environment file:

```bash
touch "$HOME/.config/polytoken-discord/environment"
chmod 600 "$HOME/.config/polytoken-discord/environment"
nano "$HOME/.config/polytoken-discord/environment"
```

Enter the bot token as a plain assignment:

```dotenv
DISCORD_BOT_TOKEN='replace-with-your-bot-token'
```

Add the provider environment variables referenced by your Polytoken
configuration to the same file. Use simple `NAME='value'` assignments, without
`export` or shell commands. A systemd service does not inherit the environment
of the terminal from which you configured the provider.

## 5. Check and start the service

```bash
set -a
. "$HOME/.config/polytoken-discord/environment"
set +a

polytoken config validate --user

"$HOME/.local/share/polytoken-discord/venv/bin/polytoken-discord" \
  --config "$HOME/.config/polytoken-discord/config.toml" doctor
```

Before enabling the service, enter one configured project directory and run
`polytoken` interactively. Confirm model access, finish any first-launch
acknowledgement, and quit that test session. This uses the provider environment
you just loaded.

```bash
cd "$HOME/src/polytoken-discord"
sh scripts/install-user-service.sh
systemctl --user enable --now polytoken-discord.service
systemctl --user status polytoken-discord.service
journalctl --user -u polytoken-discord.service -f
```

Run `/pin` with no arguments. Select a discovered folder from its paged picker;
the bot creates a dedicated private channel or reopens its remembered channel.
Send a small prompt there and confirm the session with `/status`. `/projects`
refreshes the list and shows bindings and scan warnings. Add a new empty folder
under your code root and verify that a refresh offers it. Test `/unpin`, then
select that same project again with `/pin`; the channel and session should be
reused. Use `/bind project:<project>` only when you deliberately want to bind an
existing channel, or `/project create` for an explicit custom channel name.

In a project conversation, `/model` and `/facet` open native paged pickers.
Select an available choice while idle and verify that `/status` still shows
the same native session ID. The model command also accepts optional `name` and
`effort` parameters. An uncertain switch pauses subsequent prompts;
`/selection-recover` explicitly retains the observed state after you inspect it.

The model picker supports concrete models. Logical model groups such as
`@mg:research` are not offered or accepted by the bridge because native public
state does not authoritatively identify the current logical group. See the
[model-group limitation](model-group-limitation.md) for the native evidence.

Assistant output arrives as committed text blocks, using snapshot polling
about every two seconds. Check a permission button, the Answer dialog, and a
text reply to a question message. Also check a goal proposal's summary and
Accept/Reject controls. Version 0.2.0 fixes both the previously omitted
state-only goal request and the generic-event discriminator bug. The
[interaction report](interaction-coverage.md) lists all seven recognized
request kinds, their response forms, and the distinction between schema tests
and actual native executions.

Try `/cancel` during work, `/stop` after the
session is idle, its queue and questions are resolved, background jobs have
finished, and any local TUI is detached; then try `/resume`. `/new` and changing
the project's channel binding use the same native retirement checks. `/queue`
lists unresolved message IDs. After inspecting an uncertain outcome,
`/recover` offers acknowledgement or explicit retry; a retry archives the old
attempt and creates a new operation ID, and may repeat effects.

Also test an incoming attachment. The bridge saves incoming files privately
and passes their local paths to Polytoken, with a default total limit of 20 MiB
per message. It delivers committed assistant text, without automatically
uploading generated artifacts. Retrieve those files over SSH or SCP. Real
Discord delivery, provider login, ARM64 execution, and a complete Pi reboot
remain deployment gates. Local tests and dependency-wheel resolution do not
replace these checks.

Complete provider login and browser authentication locally. MCP OAuth, plugin
onboarding, every goal-management command, and the complete native TUI are not
implemented as Discord workflows. Unknown request kinds remain visible with
instructions to attach locally.

The unit starts at boot through the lingering user manager. `KillMode=control-group`
means stopping or restarting it also terminates the child Polytoken processes
it launched. Graceful bridge shutdown also requests a stop for its adopted
sessions. History remains on disk; in-flight execution is interrupted.
Use retained session IDs for recovery. The command-level idle and unattached
guards do not prevent interruption during service shutdown. Do not run a second
foreground bridge against the same database while the service is active.

## 6. Attach locally, optionally through Herdr

After SSH login as the administrator, switch with `sudo -iu polybot`. Use the
session ID shown by Discord:

```bash
polytoken attach SESSION_ID
```

`/detach` or Ctrl+D returns to the shell while work continues. Confirming a
Polytoken quit stops that daemon. Detach before using `/stop`, `/new`, or changing
the Discord channel's project; their stop requests atomically refuse an
attached TUI. `polytoken continue SESSION_ID` can resume a stopped session. All
interfaces use the runtime account's local credentials.

For an optional terminal workspace:

```bash
curl -fsSL https://herdr.dev/install.sh -o "$HOME/install-herdr.sh"
sh "$HOME/install-herdr.sh"
herdr
```

Run `polytoken attach SESSION_ID` inside a Herdr pane. Herdr's official Linux
AArch64 binary supports the Pi's architecture; Polytoken session restoration
requires Herdr 0.9.2 or later. Herdr owns the terminal workspace, while the
Discord bridge connects directly to the daemon. See [the upstream integration
notes](https://docs.polytoken.dev/using-polytoken/tui-orchestrators/).

Avoid `polytoken reap --force` as routine cleanup: a Discord-controlled daemon
may have no attached TUI and be selected by that sweep.

## Updates and backups

Keep the bridge release, its Python 3.12 dependency lock, and Polytoken version
as a tested set. Finish active work and detach local clients before maintenance.
Keep the previous artifact and runtime binary until the new set passes. Put
the chosen bridge release in `~/src/polytoken-discord`, then, **as `polybot`**:

```bash
systemctl --user stop polytoken-discord.service
cd "$HOME/src/polytoken-discord"
uv pip install --python "$HOME/.local/share/polytoken-discord/venv/bin/python" \
  --require-hashes -r requirements.lock
uv pip install --python "$HOME/.local/share/polytoken-discord/venv/bin/python" \
  --no-deps .

set -a
. "$HOME/.config/polytoken-discord/environment"
set +a
"$HOME/.local/share/polytoken-discord/venv/bin/polytoken-discord" \
  --config "$HOME/.config/polytoken-discord/config.toml" doctor
```

Only after the installation and `doctor` succeed, start the service and perform
a real session check:

```bash
systemctl --user start polytoken-discord.service
systemctl --user status polytoken-discord.service
```

When upgrading an earlier configuration, keep existing explicit project aliases
for their recorded channel bindings and merge in discovery roots as desired.
The old bind-current `/pin project:...` workflow is now `/bind project:...`;
`/pin` opens the project picker and creates or reuses a project channel.

Polytoken supports selecting a specific version:

```bash
polytoken update --channel stable --target-version 0.10.3
```

Change the pin only after validating the candidate. Refer to [Polytoken's
update documentation](https://docs.polytoken.dev/installation/updating/) for
signed metadata verification and recovery behavior.

For a consistent backup, stop the bridge and any separately launched Polytoken
daemons that use the same data directories. With the default paths:

```bash
systemctl --user stop polytoken-discord.service
bridge_backup_dir="$HOME/backups/polytoken-discord/$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 700 "$bridge_backup_dir"
tar -czf "$bridge_backup_dir/state.tar.gz" -C "$HOME" \
  .config/polytoken-discord \
  .local/state/polytoken-discord \
  .config/polytoken \
  .local/share/polytoken
systemctl --user start polytoken-discord.service
```

The archive includes tokens/provider authentication and conversation data.
Keep it private when copying it off the Pi. Back up project files separately,
including work that has not yet been committed. If you use custom XDG or
Polytoken data paths, include those actual paths instead. Restore while the
service is stopped, with ownership assigned to `polybot`, then run `doctor`
before starting it.
