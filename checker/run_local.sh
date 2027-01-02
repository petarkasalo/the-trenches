#!/bin/bash
# Runs The Trenches checker on this Mac and saves the results to the repo's "data" branch.
# launchd starts it every 10 minutes while the Mac is awake
# (~/Library/LaunchAgents/com.thetrenches.checker.plist). Log: ~/Library/Logs/the-trenches-checker.log
#
# Security: no new keys. Pushing uses your existing GitHub CLI login (stored in the macOS
# keychain). The ntfy channel name is read from ~/.the_trenches_ntfy_topic and never printed.
set -euo pipefail
export PATH=/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin
REPO="petarkasalo/the-trenches"
CODE="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$HOME/Library/Caches/the-trenches"
mkdir -p "$WORK"
cd "$WORK"
rm -rf out && mkdir out
[ -d git/.git ] || git init -q git

# 1. Previous results (the repo is public, so reading needs no login).
if git -C git fetch -q --depth=1 "https://github.com/$REPO.git" data; then
  git -C git archive FETCH_HEAD | tar -x -C out
fi

# 2. Run the checker from the local copy of the code.
export GITHUB_REPOSITORY="$REPO"
if [ -s "$HOME/.the_trenches_ntfy_topic" ]; then
  NTFY_TOPIC="$(tr -d '[:space:]' < "$HOME/.the_trenches_ntfy_topic")"
  export NTFY_TOPIC
fi
echo "$(date '+%Y-%m-%d %H:%M') $(python3 -I "$CODE/checker/check.py" "$CODE/rules.json" out)"

# 3. Save as a single replaced commit on the data branch.
cd out
rm -rf .git
git init -q -b data
git add -A
git -c user.name="trenches-bot" -c user.email="312841564+petarkasalo@users.noreply.github.com" commit -q -m "data"
git -c credential.helper= -c credential.helper='!gh auth git-credential' push -q -f "https://github.com/$REPO.git" data
