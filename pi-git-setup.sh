#!/usr/bin/env bash
# ONE TIME per Pi: give this Pi read-only access to the mhnp-pi-open repo, and make ~/Documents a copy of it
# that ./update.sh can bring up to date. Safe to run again.
#
#   bash pi-git-setup.sh
#
# What it does
#   1. makes a key just for this Pi (~/.ssh/mhnp_pi_deploy) and shows you its public half to add on GitHub as a
#      READ-ONLY deploy key. Each Pi has its own, so a lost Pi is cut off by deleting its key on GitHub;
#   2. talks to GitHub over port 443 (some home networks block the usual port 22), and checks it is really GitHub;
#   3. turns ~/Documents into a checkout of the repo. Your .env, venv, database, model files and reports are
#      never touched (they are not in the repo). Any code file that differs from the repo is copied to
#      Archive/pre-git-<date>/ first, so nothing is lost.
set -euo pipefail

REPO="${REPO:-DenverBruit/mhnp-pi-open}"
DIR="${DIR:-$HOME/Documents}"
KEY="$HOME/.ssh/mhnp_pi_deploy"
ALIAS="github-mhnp"
# GitHub's published SSH host key fingerprint (docs.github.com > "GitHub's SSH key fingerprints")
GITHUB_ED25519_FP="SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"

command -v git >/dev/null || { echo "Installing git..."; sudo apt-get update -qq && sudo apt-get install -y -qq git; }

mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
if [ ! -f "$KEY" ]; then
    ssh-keygen -q -t ed25519 -N "" -C "$(hostname)-mhnp-pi" -f "$KEY"
fi

if ! grep -q "^Host $ALIAS\$" "$HOME/.ssh/config" 2>/dev/null; then
    cat >> "$HOME/.ssh/config" <<EOF

Host $ALIAS
  HostName ssh.github.com
  Port 443
  User git
  IdentityFile $KEY
  IdentitiesOnly yes
EOF
    chmod 600 "$HOME/.ssh/config"
fi

# Trust GitHub's host key only if it matches the fingerprint GitHub publishes.
if ! ssh-keygen -F "[ssh.github.com]:443" >/dev/null 2>&1; then
    scanned="$(ssh-keyscan -t ed25519 -p 443 ssh.github.com 2>/dev/null || true)"
    fp="$(printf '%s\n' "$scanned" | ssh-keygen -lf - 2>/dev/null | awk '{print $2}' | head -n1)"
    if [ -z "$scanned" ] || [ "$fp" != "$GITHUB_ED25519_FP" ]; then
        echo "ERROR: could not confirm GitHub's identity (got '${fp:-nothing}'). Check the network and try again." >&2
        exit 1
    fi
    printf '%s\n' "$scanned" >> "$HOME/.ssh/known_hosts"
fi

# GitHub's test login always exits with status 1 (it gives no shell), even when the key works, so read its message instead.
github_ok() { local out; out="$(ssh -o BatchMode=yes -o ConnectTimeout=15 -T "$ALIAS" 2>&1 || true)"; [[ "$out" == *"successfully authenticated"* ]]; }

if ! github_ok; then
    echo
    echo "=== Add this Pi's key on GitHub ==="
    echo "In the $REPO repo: Settings > Deploy keys > Add deploy key"
    echo "  Title:  $(hostname)"
    echo "  Key:    (copy the whole line below)"
    echo
    cat "$KEY.pub"
    echo
    echo "  Leave 'Allow write access' UNTICKED, then click Add key."
    echo
    read -r -p "Press Enter once you've added it... " _
    if ! github_ok; then
        echo "ERROR: GitHub still doesn't accept this Pi's key. Check it was pasted whole, in the $REPO repo." >&2
        exit 1
    fi
fi
echo "GitHub access OK (read-only)."

mkdir -p "$DIR"
cd "$DIR"
if [ ! -d .git ]; then
    git init -q -b main
    git remote add origin "git@$ALIAS:$REPO.git"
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
if [ "$saved" -gt 0 ]; then
    echo "The monitor is still running the OLD code until you restart it:  sudo systemctl restart noise_monitor.service"
fi
