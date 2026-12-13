#!/bin/sh
# Install the macOS launchd agent for the polytoken-discord bridge.
#
# The agent is generated from packaging/local.polytoken-discord.plist.template
# with absolute paths and the variables from ~/.config/polytoken-discord/environment
# (KEY=VALUE lines, the same convention as docs/pi-setup.md). Secrets stay in
# that one file; the generated plist inherits them at load time.
#
# Usage:
#   scripts/install-macos-service.sh             Install the plist, print the
#                                                explicit load command. The
#                                                agent is NOT loaded.
#   scripts/install-macos-service.sh --start     Install and load the agent.
#   scripts/install-macos-service.sh --unload    Unload the agent (defeats
#                                                KeepAlive before maintenance
#                                                or cutover).
set -eu

usage() {
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

case "${1:-}" in
    "") action=install ;;
    --start) action=start ;;
    --unload) action=unload ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac

home=${HOME:?HOME must be set}
config_dir="$home/.config/polytoken-discord"
venv_bin="$home/.local/share/polytoken-discord/venv/bin/polytoken-discord"
template="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)/../packaging/local.polytoken-discord.plist.template"
launchagents="$home/Library/LaunchAgents"
plist_target="$launchagents/local.polytoken-discord.plist"
log_file="$home/Library/Logs/polytoken-discord.log"
environment_file="$config_dir/environment"

if [ "$action" != unload ]; then
    [ -x "$venv_bin" ] || { printf 'Install the bridge executable first: %s\n' "$venv_bin" >&2; exit 1; }
    [ -f "$config_dir/config.toml" ] || { printf 'Create the configuration first: %s/config.toml\n' "$config_dir" >&2; exit 1; }
    [ -f "$environment_file" ] || { printf 'Create the environment file first: %s\n' "$environment_file" >&2; exit 1; }
    [ -f "$template" ] || { printf 'Template not found: %s\n' "$template" >&2; exit 1; }
fi

if [ "$action" = unload ]; then
    if [ -f "$plist_target" ]; then
        launchctl unload "$plist_target"
        echo "Unloaded $plist_target. KeepAlive is defeated until the next load."
    else
        echo "No installed agent at $plist_target."
    fi
    exit 0
fi

# KEY=VALUE lines; blank lines and # comments ignored. Escape XML specials.
environment_pairs=$(
    grep -vE '^[[:space:]]*(#|$)' "$environment_file" |
    sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g' |
    awk -F= '
        {
            key = $1
            sub(/^[^=]*=/, "")
            printf "\t\t<key>%s</key>\n\t\t<string>%s</string>\n", key, $0
        }'
)
case "$environment_pairs" in
    *"<key>PATH</key>"*) : ;;
    *) environment_pairs="${environment_pairs}		<key>PATH</key>
		<string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
" ;;
esac

rendered=$(mktemp)
trap 'rm -f "$rendered"' EXIT
sed \
    -e "s|__VENV_BIN__|$venv_bin|g" \
    -e "s|__CONFIG__|$config_dir/config.toml|g" \
    -e "s|__LOG__|$log_file|g" \
    "$template" > "$rendered"
# __ENVIRONMENT__ sits on its own line inside <dict>; replace that one line
# with the rendered environment pairs. head/tail assembly avoids passing
# multi-line content through awk -v, which BSD awk does not accept.
marker_line=$(grep -n '^__ENVIRONMENT__$' "$rendered" | cut -d: -f1)
head -n $((marker_line - 1)) "$rendered" > "$rendered.2"
printf '%s\n' "$environment_pairs" >> "$rendered.2"
tail -n +$((marker_line + 1)) "$rendered" >> "$rendered.2"
mv "$rendered.2" "$rendered"

plutil -lint "$rendered" >/dev/null
mkdir -p -m 700 "$launchagents"
install -m 600 "$rendered" "$plist_target"

echo "Installed $plist_target."
if [ "$action" = start ]; then
    launchctl load "$plist_target"
    echo "Loaded. Follow logs with: tail -f $log_file"
else
    cat <<EOF
The agent is installed but NOT loaded. When you are ready to start it:

  launchctl load "$plist_target"
  tail -f "$log_file"

Before planned maintenance or cutover, unload it (defeats KeepAlive):

  scripts/install-macos-service.sh --unload
EOF
fi
