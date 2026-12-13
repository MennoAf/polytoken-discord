# Installing the bridge

This guide runs the bridge on any macOS or Linux machine where your projects
live. It covers four stages: create the Discord application, invite the bot,
install and configure the bridge, then keep it running as a service.

## 1. Prerequisites

- **Polytoken 0.10.x** — install or update with the official installer
  (`curl -fsS https://get.polytoken.dev | bash`). The bridge accepts any patch
  release inside the 0.10 series automatically; run `polytoken --version` to
  confirm you are on 0.10.x.
- **Python 3.12** and [uv](https://docs.astral.sh/uv/) for the dependency lock.
- A Discord account that can manage the server (guild) you will connect to.

## 2. Create the Discord application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications)
   and click **New Application**. Name it (for example `polytoken-bridge`) and
   create it.
2. Open the **Bot** tab and click **Reset Token**. Copy the token now — it is
   shown once.
3. Still on the Bot tab, enable **MESSAGE CONTENT INTENT** under Privileged
   Gateway Intents and save. Without it the bridge cannot read ordinary
   messages.

## 3. Invite the bot to your server

In **OAuth2 → URL Generator**, check the scopes `bot` and
`applications.commands`, then tick these Bot Permissions:

| Permission | Why |
| --- | --- |
| View Channels | See the channels it serves |
| Manage Channels | Create the private per-project channels for `/pin` |
| Manage Threads | Manage project threads |
| Send Messages | Deliver output |
| Send Messages in Threads | Deliver output in threads |
| Create Public Threads | `/thread` |
| Add Reactions | The 📥 / ✅ acknowledgements |
| Read Message History | Reconcile delivered output after restarts |

Copy the generated URL (or build it from your Application ID):

```
https://discord.com/oauth2/authorize?client_id=YOUR_APPLICATION_ID&scope=bot+applications.commands&permissions=326417583184
```

Open it, pick your server, and authorize. A private test server is the safest
first home for the bot.

Collect two IDs with Discord's **Developer Mode** enabled (User Settings →
Advanced): right-click your server icon → **Copy Server ID** (the guild ID),
and right-click your own name → **Copy User ID** (the owner ID).

## 4. Install the bridge

```bash
git clone https://github.com/MennoAf/polytoken-discord.git
cd polytoken-discord
uv venv --python 3.12
uv pip install --python .venv/bin/python --require-hashes -r requirements.lock
uv pip install --python .venv/bin/python -c requirements.lock .
```

## 5. Configure

```bash
mkdir -p ~/.config/polytoken-discord
.venv/bin/polytoken-discord init     # writes a template to ~/.config/polytoken-discord/config.toml
chmod 600 ~/.config/polytoken-discord/config.toml
```

Edit `config.toml`:

- `discord.guild_id` — your server's ID.
- `discord.owner_ids` — your user ID; only these accounts can run commands.
- `runtime.binary` — absolute path to your `polytoken` executable.
- `runtime.expected_version` — keep the 0.10 series default.
- `[discovery.roots.*]` — the folders whose immediate subdirectories become
  selectable projects in `/pin`. See [config.example.toml](../config.example.toml)
  for every option, including depth, budgets, and explicit project aliases.

Create the environment file next to the config with your bot token. Keep it
private:

```bash
printf 'DISCORD_BOT_TOKEN=paste-your-token-here\n' > ~/.config/polytoken-discord/environment
chmod 600 ~/.config/polytoken-discord/environment
```

Integration variables for spawned sessions (for example MCP credentials) can
be added to the same file and selectively passed through with the
`[runtime.environment]` section — see the example config's comments. The
Discord token itself is never passed to spawned sessions.

## 6. Check and run in the foreground

```bash
set -a; . ~/.config/polytoken-discord/environment; set +a
.venv/bin/polytoken-discord --config ~/.config/polytoken-discord/config.toml doctor
.venv/bin/polytoken-discord --config ~/.config/polytoken-discord/config.toml serve
```

`doctor` validates the binary contract, discovery roots, owner allowlist,
token, and state directory. `serve` connects to Discord. In your server, run
`/pin`, pick a project, send a message, and watch output arrive; `/status`
shows the queue and context usage, `/model` switches models, `/compact`
compacts context, and `/permissions` shows the autonomy posture.

Stop the foreground run with Ctrl+C.

## 7. Keep it running

**macOS (launchd):**

```bash
scripts/install-macos-service.sh           # install; prints the load command
scripts/install-macos-service.sh --start   # install and load
scripts/install-macos-service.sh --unload  # defeat KeepAlive for maintenance
```

Logs land in `~/Library/Logs/polytoken-discord.log`. The installer never loads
the agent on its own.

**Linux (systemd user service):**

```bash
scripts/install-user-service.sh            # installs ~/.config/systemd/user/polytoken-discord.service
systemctl --user enable --now polytoken-discord.service
journalctl --user -u polytoken-discord.service -f
```

Enable lingering for your account so the service starts at boot:
`sudo loginctl enable-linger "$USER"`.

## 8. Updating

The bridge tracks the Polytoken 0.10 contract series: patch releases
(0.10.4, 0.10.5, …) are accepted automatically. When a new minor series
ships, validate it before changing the pin:

```bash
scripts/check-contracts.sh "$(command -v polytoken)"
```

If the diff is additive-only, export the contracts under
`contracts/<version>/`, add the series to `SUPPORTED_CONTRACT_SERIES` in
`src/polytoken_discord/config.py`, and run the test suite. Never change
`expected_version` alone.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `RuntimeIncompatible` on startup | Your binary is outside the supported series; check `polytoken --version` and the series policy above. |
| Autocomplete shows no models | Open `/model` with no arguments once — the first picker warms the catalog. |
| `/stop` refuses | The session has queued work, questions, or background jobs; see `/queue` and `/jobs`. |
| Command list is stale after an update | Restart the service; guild commands re-sync on connect. |
| Answers say "no longer pending" | Another surface (button, modal, TUI) answered first — exactly one answer wins. |
