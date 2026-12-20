#!/bin/sh
# Installs or updates the printer-plug-off service. Run it on the printer with sudo,
# from the folder with these files:
#
#   sudo sh install.sh http://192.168.1.50                 first install: the Shelly plug
#   sudo sh install.sh http://192.168.1.50 --min-w 8 --max-w 600
#                                                         ... and the printer's power range
#   sudo sh install.sh                                     update: keep the settings
#   sudo sh install.sh --min-w 8 --max-w 600               change only the range
#
# Settings go to /etc/default/printer-plug-off (PLUG_URL, DELAY_S, MIN_W, MAX_W, LOG); edit
# that file to change them later. MIN_W..MAX_W is the plug's draw (W) that looks like this
# printer at shutdown; by default 2..4000, which only skips an empty plug. To fit it to your
# printer, run `printer-plug-off --check` with the printer idle and while it heats: it shows
# the draw now. The log goes to ~/printer_data/logs/printer_plug_off.log of the user who
# runs sudo, if that folder exists (Mainsail and Fluidd show it), else only to the systemd
# journal (journalctl -u printer-plug-off).
# https://github.com/vladimirgamalyan/orcaslicer-printer-power
set -eu
cd "$(dirname "$0")"

CONFIG=/etc/default/printer-plug-off
DEFAULT_MIN_W=2
DEFAULT_MAX_W=4000
PLUG_URL=""
MIN_W=""
MAX_W=""

usage() {
    echo "Usage: sudo sh $0 [http://PLUG_ADDRESS] [--min-w WATTS] [--max-w WATTS]" >&2
    exit 2
}

is_number() {
    case "$1" in
        ""|.|*[!0-9.]*|*.*.*) return 1 ;;
    esac
    return 0
}

while [ $# -gt 0 ]; do
    case "$1" in
        --min-w|--max-w)
            [ $# -ge 2 ] || usage
            is_number "$2" || { echo "Not a number of watts: $1 $2" >&2; exit 2; }
            if [ "$1" = --min-w ]; then MIN_W="$2"; else MAX_W="$2"; fi
            shift 2 ;;
        -*) usage ;;
        *)
            [ -z "$PLUG_URL" ] || usage
            PLUG_URL="$1"
            shift ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "Run it as root: sudo sh $0 http://PLUG_ADDRESS" >&2
    exit 1
fi

case "$PLUG_URL" in
    "")
        if [ ! -f "$CONFIG" ]; then
            echo "First install needs the address of the printer's Shelly plug." >&2
            usage
        fi ;;
    *[!A-Za-z0-9.:/_-]*)
        echo "Not a plug address: $PLUG_URL" >&2
        exit 2 ;;
    http://*|https://*) ;;
    *) PLUG_URL="http://$PLUG_URL" ;;
esac

# The current value of a setting in the settings file ("" if there is none).
current() {
    if [ -f "$CONFIG" ]; then
        sed -n "s/^$1=//p" "$CONFIG" | tail -n 1
    fi
}

# The range that will be in effect must not be inside out.
EFFECTIVE_MIN="${MIN_W:-$(current MIN_W)}"
EFFECTIVE_MAX="${MAX_W:-$(current MAX_W)}"
EFFECTIVE_MIN="${EFFECTIVE_MIN:-$DEFAULT_MIN_W}"
EFFECTIVE_MAX="${EFFECTIVE_MAX:-$DEFAULT_MAX_W}"
if ! awk -v lo="$EFFECTIVE_MIN" -v hi="$EFFECTIVE_MAX" 'BEGIN { exit !(lo + 0 <= hi + 0) }'
then
    echo "MIN_W ($EFFECTIVE_MIN) is above MAX_W ($EFFECTIVE_MAX)" >&2
    exit 2
fi

# Sets KEY=VALUE in the settings file, replacing the line or adding it.
set_key() {
    if grep -q "^$1=" "$CONFIG"; then
        sed -i "s|^$1=.*|$1=$2|" "$CONFIG"
    else
        echo "$1=$2" >> "$CONFIG"
    fi
    echo "Set $1=$2 in $CONFIG"
}

if [ ! -f "$CONFIG" ]; then
    LOG=""
    USER_NAME="${SUDO_USER:-}"
    if [ -n "$USER_NAME" ] && [ "$USER_NAME" != root ]; then
        USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
        if [ -n "$USER_HOME" ] && [ -d "$USER_HOME/printer_data/logs" ]; then
            LOG="$USER_HOME/printer_data/logs/printer_plug_off.log"
        fi
    fi
    cat > "$CONFIG" <<CONF
# printer-plug-off settings, described in the header of /usr/local/sbin/printer-plug-off.
# The Shelly Gen2+ plug the printer is powered through.
PLUG_URL=$PLUG_URL
# Seconds from arming the plug's timer to power-off: time for the system to shut down.
DELAY_S=30
# The plug's draw at shutdown that looks like this printer, W. Outside this range the plug
# is left alone: something else is plugged into it. The default 2..4000 only skips an empty
# plug; printer-plug-off --check shows the draw now, to fit the range to your printer.
MIN_W=$EFFECTIVE_MIN
MAX_W=$EFFECTIVE_MAX
# Log file; empty: only the systemd journal.
LOG=$LOG
CONF
    chmod 644 "$CONFIG"
    echo "Wrote $CONFIG"
else
    [ -z "$PLUG_URL" ] || set_key PLUG_URL "$PLUG_URL"
    [ -z "$MIN_W" ] || set_key MIN_W "$MIN_W"
    [ -z "$MAX_W" ] || set_key MAX_W "$MAX_W"
fi

install -m 755 printer-plug-off /usr/local/sbin/printer-plug-off
install -m 644 printer-plug-off.service /etc/systemd/system/printer-plug-off.service
# Halt instead of power-off when the plug's timer is set (see the hook's header).
install -d /usr/lib/systemd/system-shutdown
install -m 755 printer-plug-off-halt /usr/lib/systemd/system-shutdown/printer-plug-off-halt
systemctl daemon-reload
systemctl enable printer-plug-off.service
systemctl restart printer-plug-off.service
systemctl --no-pager --lines=0 status printer-plug-off.service || true
/usr/local/sbin/printer-plug-off --check
