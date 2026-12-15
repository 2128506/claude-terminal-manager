#!/bin/sh
# Install ctm for the current user (no root needed apart from the apt line below).
#   ./install.sh               install / update
#   ./install.sh --uninstall   remove ctm and its Claude Code hooks
set -e

APP_ID=io.github._2128506.ClaudeTerminalManager
# Earlier app ids, whose menu entries, autostart entries and icons are removed.
OLD_APP_IDS="io.github.ctm.ClaudeTerminalManager"
SRC=$(cd "$(dirname "$0")" && pwd)
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DEST="$DATA/ctm"
BIN="$HOME/.local/bin"
APPS="$DATA/applications"
AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/$APP_ID.desktop"

if [ "$1" = "--uninstall" ]; then
    if [ -f "$DEST/ctm.py" ]; then
        if ! /usr/bin/python3 "$DEST/ctm.py" --uninstall-hooks; then
            echo "Could not remove ctm's hooks from ~/.claude/settings.json; nothing was removed."
            exit 1
        fi
    fi
    rm -f "$BIN/ctm" "$APPS/$APP_ID.desktop" "$AUTOSTART"
    for old in $OLD_APP_IDS; do
        rm -f "$APPS/$old.desktop" "$(dirname "$AUTOSTART")/$old.desktop"
    done
    rm -rf "$DEST"
    echo "ctm removed. Your layout is kept in ${XDG_STATE_HOME:-$HOME/.local/state}/ctm (delete it if you like)."
    exit 0
fi

if ! /usr/bin/python3 -c "import gi; gi.require_version('Gtk','3.0'); gi.require_version('Vte','2.91'); from gi.repository import Gtk, Vte" 2>/dev/null; then
    echo "Missing GTK3/VTE Python bindings. Install them with:"
    echo "    sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-vte-2.91"
    exit 1
fi

mkdir -p "$DEST" "$BIN" "$APPS"
install -m 755 "$SRC/ctm.py" "$SRC/ctm-hook.py" "$SRC/ctm-rx.py" "$DEST/"
# rx for sessions in remote workspaces: ctm puts this folder on their PATH.
mkdir -p "$DEST/bin"
ln -sf ../ctm-rx.py "$DEST/bin/rx"
install -D -m 644 "$SRC/icons/$APP_ID.svg" "$DEST/icons/$APP_ID.svg"
sed -i '1s|.*|#!/usr/bin/python3|' "$DEST/ctm.py"
ln -sf "$DEST/ctm.py" "$BIN/ctm"

/usr/bin/python3 "$DEST/ctm.py" --desktop-entry > "$APPS/$APP_ID.desktop"
sed -i "s|^Exec=.*|Exec=/usr/bin/python3 $DEST/ctm.py|" "$APPS/$APP_ID.desktop"
# Keep an existing autostart entry pointing at the installed copy.
# Replace entries under earlier app ids; an old autostart entry becomes a new one.
for old in $OLD_APP_IDS; do
    rm -f "$APPS/$old.desktop" "$DEST/icons/$old.svg"
    if [ -f "$(dirname "$AUTOSTART")/$old.desktop" ]; then
        rm -f "$(dirname "$AUTOSTART")/$old.desktop"
        touch "$AUTOSTART"
    fi
done
[ -f "$AUTOSTART" ] && cp "$APPS/$APP_ID.desktop" "$AUTOSTART"
command -v update-desktop-database >/dev/null && update-desktop-database -q "$APPS" || true

/usr/bin/python3 "$DEST/ctm.py" --install-hooks

echo
echo "Installed. Start it from the menu (Claude Terminal Manager) or run: ctm"
echo "Turn on 'Start ctm when I log in' in Settings to have sessions resume after a reboot."
