#!/usr/bin/env bash
# Bring this meter up to date with the mhnp-pi-open repo, restart the monitor, and roll back if it doesn't come up.
#
#   bash ~/Documents/update.sh            update now
#   bash ~/Documents/update.sh --check    only show what would change
#   bash ~/Documents/update.sh --force    also throw away local edits to code files on this Pi
#
# Safe by design
#   * nothing changes if GitHub can't be reached, or if this Pi has unsaved local edits (unless --force);
#   * the new code is syntax-checked before the monitor is restarted;
#   * after the restart it waits WAIT seconds (default 40); if the monitor isn't running properly, the previous
#     version goes back automatically and the monitor is restarted on it;
#   * .env, venv, the local database, model files and reports are never touched (they aren't in the repo).
# Every update and rollback is noted in update.log.
set -uo pipefail

DIR="${DIR:-$HOME/Documents}"
SERVICE="${SERVICE:-noise_monitor.service}"
WAIT="${WAIT:-40}"
PY="${PY:-$DIR/venv/bin/python3}"
MODE="${1:-}"

cd "$DIR" || { echo "No folder $DIR"; exit 1; }
[ -d .git ] || { echo "This Pi isn't set up for updates yet: run  bash pi-git-setup.sh  first."; exit 1; }
note() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> update.log; }
short() { git log -1 --format='%h (%ad) %s' --date=short "$1"; }

if ! git fetch -q origin main; then
    echo "Could not reach GitHub. Check the Pi's internet. If it still follows the old private repo, run  bash pi-git-setup.sh  to point it at the public one."
    exit 1
fi
OLD="$(git rev-parse HEAD)"
NEW="$(git rev-parse origin/main)"
if [ "$OLD" = "$NEW" ]; then
    echo "Already up to date: $(short HEAD)"
    exit 0
fi

echo "This Pi:  $(short HEAD)"
echo "Newest:   $(short origin/main)"
echo "Changes:"
git log --format='  %h %ad %s' --date=short HEAD..origin/main
CHANGED="$(git diff --name-only HEAD origin/main)"
echo "Files:    $(echo $CHANGED)"
[ "$MODE" = "--check" ] && exit 0

if ! git diff --quiet HEAD; then
    echo "This Pi has local edits to code files:"
    git diff --stat HEAD
    if [ "$MODE" != "--force" ]; then
        echo "Nothing changed. Copy anything you want to keep, then run again with --force to replace them."
        exit 1
    fi
    mkdir -p Archive
    git diff HEAD > "Archive/local-edits-$(date +%Y%m%d-%H%M%S).patch"
    echo "(Saved those edits in Archive/ as a .patch file, then discarded them.)"
fi

restart_and_check() {
    # OK = after WAIT seconds the monitor is still the same run we started (no crash and automatic restart),
    # and that run's log shows the sensor thread started (on the 311 filer: that the filer started).
    local inv log
    sudo systemctl restart "$SERVICE" || return 1
    inv="$(systemctl show -p InvocationID --value "$SERVICE")"
    echo "Restarted; checking the monitor for ${WAIT}s..."
    sleep "$WAIT"
    systemctl is-active --quiet "$SERVICE" || return 1
    [ -n "$inv" ] && [ "$(systemctl show -p InvocationID --value "$SERVICE")" = "$inv" ] || return 1
    log="$(journalctl _SYSTEMD_INVOCATION_ID="$inv" --no-pager -o cat 2>/dev/null)"
    printf '%s\n' "$log" | grep -qE "Event mode:|ROLE=filer:"     # a meter's sensor thread started, or the 311 filer started
}

roll_back() {
    echo "PROBLEM: $1. Going back to $(short "$OLD")."
    git checkout -q -f -B main "$OLD"
    git branch -q -u origin/main main
    chmod +x ./*.sh 2>/dev/null || true
    note "ROLLBACK to $(git rev-parse --short "$OLD") from $(git rev-parse --short "$NEW"): $1"
    if restart_and_check; then
        echo "Rolled back; the monitor is running the previous version again."
    else
        echo "Rolled back, but the monitor still isn't running properly. Check:  journalctl -u $SERVICE -n 50"
    fi
    echo "The new version is still on GitHub; fix it there, push, and run update.sh again."
    exit 1
}

git checkout -q -f -B main origin/main
git branch -q -u origin/main main
chmod +x ./*.sh 2>/dev/null || true

pyfiles="$(ls ./*.py 2>/dev/null)"
if [ -n "$pyfiles" ] && ! "$PY" -m py_compile $pyfiles; then
    roll_back "the new code has a syntax error"
fi

if ! restart_and_check; then
    roll_back "the monitor didn't start properly on the new version (see: journalctl -u $SERVICE -n 50)"
fi

note "updated $(git rev-parse --short "$OLD") -> $(git rev-parse --short HEAD)"
echo "Updated: now running $(short HEAD)"
if printf '%s\n' "$CHANGED" | grep -qx "setup.sh"; then
    echo "Note: setup.sh changed too. When convenient run  bash setup.sh  (it may install packages or change settings)."
fi
