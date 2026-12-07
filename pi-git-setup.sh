#!/usr/bin/env bash
# ONE TIME per Pi: make ~/Documents a copy of the public mhnp-pi-open repo that ./update.sh can bring up to date.
# Safe to run again. Works on a brand-new Pi and on one that already follows the old private repo.
#
#   bash pi-git-setup.sh
#
# What it does
#   1. checks the Pi can reach the repo over the normal web address (https). The repo is public and holds nothing
#      secret, so no key or login is needed and nothing is stored on the Pi for GitHub;
#   2. turns ~/Documents into a checkout of the repo. Your .env, venv, database, model files and reports are
#      never touched (they are not in the repo). Any code file that differs from the repo is copied to
#      Archive/pre-git-<date>/ first, so nothing is lost;
#   3. if this Pi followed the old private repo (over SSH), points it at the public one instead. The old
#      read-only key can then be deleted on GitHub (it is no longer used).
set -euo pipefail

REPO="${REPO:-DenverBruit/mhnp-pi-open}"
URL="${URL:-https://github.com/$REPO.git}"
DIR="${DIR:-$HOME/Documents}"

command -v git >/dev/null || { echo "Installing git..."; sudo apt-get update -qq && sudo apt-get install -y -qq git; }

if ! git ls-remote --exit-code -q "$URL" main >/dev/null 2>&1; then
    echo "ERROR: could not reach $URL. Check the Pi's internet connection and try again." >&2
    exit 1
fi
echo "GitHub reachable ($REPO)."

mkdir -p "$DIR"
cd "$DIR"
if [ ! -d .git ]; then
    git init -q -b main
    git remote add origin "$URL"
elif [ "$(git remote get-url origin 2>/dev/null || true)" != "$URL" ]; then
    echo "Pointing this Pi at $URL (it followed: $(git remote get-url origin 2>/dev/null || echo 'nothing'))."
    git remote remove origin 2>/dev/null || true
    git remote add origin "$URL"
fi
git config core.fileMode false        # files uploaded through github.com lose their "executable" mark; ignore that
git fetch -q origin main

# Keep a copy of any local code file that differs from the repo's version before replacing it.
stamp="$(date +%Y%m%d-%H%M%S)"
saved=0
while IFS= read -r f; do
    [ -f "$f" ] || continue
    if ! git show "origin/main:$f" 2>/dev/null | cmp -s - "$f"; then
        mkdir -p "Archive/pre-git-$stamp/$(dirname "$f")"
        cp -p "$f" "Archive/pre-git-$stamp/$f"
        saved=$((saved + 1))
    fi
done < <(git ls-tree -r --name-only origin/main)
[ "$saved" -gt 0 ] && echo "Saved $saved local file(s) that differed from the repo in Archive/pre-git-$stamp/"

git checkout -q -f -B main origin/main
git branch -q -u origin/main main
chmod +x ./*.sh 2>/dev/null || true

echo
echo "Done. $DIR now follows $REPO ($(git log -1 --format='%h %s')). .env, venv and data were left alone."
echo "From now on, update this Pi with:   bash $DIR/update.sh"
if [ -f "$HOME/.ssh/mhnp_pi_deploy" ]; then
    echo "This Pi has an old GitHub key (~/.ssh/mhnp_pi_deploy). It is no longer used: delete its entry on GitHub (the old private mhnp-pi repo > Settings > Deploy keys) and then the file."
fi
if [ "$saved" -gt 0 ]; then
    echo "The monitor is still running the OLD code until you restart it:  sudo systemctl restart noise_monitor.service"
fi
