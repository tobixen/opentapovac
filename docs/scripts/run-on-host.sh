#!/bin/sh
# Run an opentapovac script on the daemon's host, as root, with the service's
# own Python, config and Tapo credentials.  For scripts that talk to the robot
# directly (map edits, split-doorstep-kitchen.py): the robot sits on a network
# only that host reaches.
#
#   docs/scripts/run-on-host.sh [USER@]HOST SCRIPT.py [ARG...]
#
# The Python, the config and the credentials file are read from the running
# unit (systemctl show opentapovac: ExecStart, Environment, LoadCredential),
# so a new deploy needs no change here.  OPENTAPOVAC_CREDENTIALS on the host
# overrides the credentials file; if the unit names none,
# /etc/opentapovac/credentials.yaml.  They reach the script as
# $KASA_USERNAME/$KASA_PASSWORD, which load_credentials() reads.
# Needs sudo without a password on the host.  Files the script writes (map
# backups) land in ~/opentapovac-scripts there.  The script travels over ssh's
# stdin; nothing is left behind but its output files.
set -e
[ $# -ge 2 ] || { echo "usage: $0 [USER@]HOST SCRIPT.py [ARG...]" >&2; exit 2; }
host=$1 script=$2
shift 2
args=
for a; do
    args="$args '$(printf %s "$a" | sed "s/'/'\\\\''/g")'"
done
{ sed -n '/^#--- remote$/,$p' "$0"; cat "$script"; } |
    ssh "$host" "T=\$(mktemp); cat > \$T; s=0; sh \$T$args || s=\$?; rm -f \$T; exit \$s"
exit $?
#--- remote
# Runs on the host as `sh FILE ARG...`; FILE is this part followed by the script.
set -e
unit=opentapovac
exe=$(systemctl show -p ExecStart --value $unit | sed -n 's/.*path=\([^ ;]*\).*/\1/p')
[ -n "$exe" ] || { echo "no ExecStart for $unit" >&2; exit 1; }
cfg=$(systemctl show -p Environment --value $unit | tr ' ' '\n' | sed -n 's/^OPENTAPOVAC_CONFIG=//p')
cred=${OPENTAPOVAC_CREDENTIALS:-$(systemctl show -p LoadCredential --value $unit | tr ' ' '\n' | sed -n 's/^credentials\.yaml://p')}
cred=${cred:-/etc/opentapovac/credentials.yaml}
# A Nix package wraps the entry point; the wrapped one sets up its sys.path in one line
wrapped=$(dirname "$exe")/.$(basename "$exe")-wrapped
[ -f "$wrapped" ] || wrapped=$exe
py=$(head -1 "$wrapped" | sed 's/^#! *//')
dir=$(mktemp -d)
{
    grep '^import sys;import site' "$wrapped" || true
    cat <<EOF
import os, sys, yaml
_d = yaml.safe_load(open("$cred"))
os.environ["KASA_USERNAME"], os.environ["KASA_PASSWORD"] = _d["user"], _d["pass"]
sys.argv[0] = "script"
EOF
    sed '1,/^#--- script$/d' "$0"
} > "$dir/run.py"
mkdir -p ~/opentapovac-scripts
cd ~/opentapovac-scripts
s=0
sudo -n env ${cfg:+OPENTAPOVAC_CONFIG=$cfg} "$py" "$dir/run.py" "$@" || s=$?
rm -rf "$dir"
exit $s
#--- script
