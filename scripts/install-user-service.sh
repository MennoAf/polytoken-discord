#!/bin/sh
set -eu

usage() {
    cat <<'EOF'
Usage: scripts/install-user-service.sh

Install the systemd user unit for the current account, then print the commands
to enable it. Create the virtual environment, configuration, and environment
file described in docs/pi-setup.md before running this installer.
EOF
}

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
    usage
    exit 0
fi
if [ "$#" -ne 0 ]; then
    usage >&2
    exit 2
fi
if [ "$(id -u)" -eq 0 ]; then
    printf '%s\n' 'Run this script as the bridge account, not root.' >&2
    exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
    printf '%s\n' 'systemctl is required for the user-service installation.' >&2
    exit 1
fi

bridge_script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
bridge_unit_source="$bridge_script_dir/../packaging/polytoken-discord.service"
bridge_config_dir="$HOME/.config/polytoken-discord"
bridge_venv_bin="$HOME/.local/share/polytoken-discord/venv/bin/polytoken-discord"
bridge_unit_dir="$HOME/.config/systemd/user"

if [ ! -f "$bridge_unit_source" ]; then
    printf 'Unit file not found: %s\n' "$bridge_unit_source" >&2
    exit 1
fi
if [ ! -x "$bridge_venv_bin" ]; then
    printf 'Install the bridge executable first: %s\n' "$bridge_venv_bin" >&2
    exit 1
fi
for bridge_required_file in config.toml environment; do
    if [ ! -f "$bridge_config_dir/$bridge_required_file" ]; then
        printf 'Create the configuration file first: %s/%s\n' \
            "$bridge_config_dir" "$bridge_required_file" >&2
        exit 1
    fi
done

# A login through sudo -iu may not export the systemd user bus variables.
if [ -z "${XDG_RUNTIME_DIR:-}" ]; then
    XDG_RUNTIME_DIR="/run/user/$(id -u)"
    export XDG_RUNTIME_DIR
fi
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
    DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    export DBUS_SESSION_BUS_ADDRESS
fi
if ! systemctl --user show-environment >/dev/null 2>&1; then
    printf '%s\n' \
        'The systemd user manager is unavailable.' \
        'As the administrator, enable lingering for this account; see docs/pi-setup.md.' >&2
    exit 1
fi

chmod 700 "$bridge_config_dir"
chmod 600 "$bridge_config_dir/config.toml" "$bridge_config_dir/environment"
install -d -m 700 "$bridge_unit_dir"
install -m 644 "$bridge_unit_source" "$bridge_unit_dir/polytoken-discord.service"
systemctl --user daemon-reload

cat <<'EOF'
Installed polytoken-discord.service for the current user.

Enable and start:
  systemctl --user enable --now polytoken-discord.service

Check status:
  systemctl --user status polytoken-discord.service

Follow logs:
  journalctl --user -u polytoken-discord.service -f
EOF
