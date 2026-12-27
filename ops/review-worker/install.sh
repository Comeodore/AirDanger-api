#!/bin/bash
# Installs the worker or upgrades it in place. Safe to repeat.
set -euo pipefail
cd "$(dirname "$0")"
ROOT=/root/airdanger-review
LIB=/usr/local/lib/airdanger-review
AGENT_HOME=/home/adreview

for f in review_ops.py run-request firewall CLAUDE.md airdanger-review login \
    systemd/airdanger-review{.path,.service,-bot.service,-daily.service,-daily.timer,-firewall.service,-marks.service,-marks.timer}; do
  [ -s "$f" ] || { echo "$PWD/$f is missing: nothing was changed." >&2; exit 1; }
done
if [ "$(systemctl show -p ActiveState --value airdanger-review.service)" = activating ]; then
  echo "A review is running: wait until it ends (journalctl -fu airdanger-review)." >&2
  exit 1
fi
id adreview >/dev/null 2>&1 || useradd --create-home --shell /bin/bash adreview
install -d -m 700 "$ROOT" "$ROOT/inbox" "$ROOT/tmp" "$ROOT/runs"
install -d -m 755 "$LIB"

running=() src="" fresh=""
finish() {
  rm -rf ${src:+"$src"} ${fresh:+"$fresh"}
  [ ${#running[@]} -eq 0 ] || systemctl start "${running[@]}"
}
trap finish EXIT
src=$(mktemp -d)  # a ship that ends while this waits for it may rewrite the folder this runs from
cp -R . "$src"
cd "$src"
for unit in airdanger-review-marks.timer airdanger-review-daily.timer airdanger-review.path airdanger-review-bot.service; do
  if systemctl is-active -q "$unit"; then running+=("$unit"); fi
done
if [ ${#running[@]} -gt 0 ]; then
  flock "$ROOT/.ship.lock" systemctl stop "${running[@]}"  # not in the middle of a ship
fi

# What an older version or a session left in the agent's name.
pkill -KILL -u adreview || true
crontab -r -u adreview 2>/dev/null || true
grep -qx adreview /etc/cron.deny 2>/dev/null || echo adreview >> /etc/cron.deny
loginctl disable-linger adreview 2>/dev/null || true
chown -Rh adreview:adreview "$AGENT_HOME"
git config --global --unset-all safe.directory '^/home/adreview/airdanger-api$' || true

# The binary and the token are root's: a session must not be able to change what the next one runs.
fresh=$(mktemp -d -p /home)
chown adreview:adreview "$fresh"
if runuser -u adreview -- env HOME="$fresh" bash -o pipefail -c 'curl -fsSL https://claude.ai/install.sh | bash' >/dev/null \
    && install -m 755 "$(readlink -f "$fresh/.local/bin/claude")" "$LIB/claude.new"; then
  mv "$LIB/claude.new" "$LIB/claude"
elif [ -x "$LIB/claude" ]; then
  echo "!! Claude Code was not downloaded, the installed one stays" >&2
else
  echo "Claude Code was not downloaded: the worker stays as it was." >&2
  exit 1
fi
if [ ! -s "$ROOT/claude.env" ]; then
  token=$(runuser -u adreview -- cat "$AGENT_HOME/.config/claude-worker/env" 2>/dev/null \
    | grep -oEm1 'sk-ant-oat01-[A-Za-z0-9_-]{80,}' || true)
  if [ -n "$token" ]; then (umask 077; printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$token" > "$ROOT/claude.env"); fi
fi
if [ -s "$ROOT/claude.env" ]; then runuser -u adreview -- rm -rf "$AGENT_HOME/.config/claude-worker"; fi

install -m 755 review_ops.py run-request firewall "$LIB/"
install -m 644 CLAUDE.md "$LIB/CLAUDE.md"  # dispatch gives it to every session
install -m 755 airdanger-review /usr/local/bin/airdanger-review
install -m 755 login /usr/local/sbin/airdanger-review-login

echo 'adreview ALL=(root) NOPASSWD: /usr/local/bin/airdanger-review' > /etc/sudoers.d/airdanger-review.new
chmod 440 /etc/sudoers.d/airdanger-review.new
visudo -cf /etc/sudoers.d/airdanger-review.new
mv /etc/sudoers.d/airdanger-review.new /etc/sudoers.d/airdanger-review

if [ ! -f "$ROOT/deploy_key" ]; then
  ssh-keygen -q -t ed25519 -N "" -C "airdanger-review@minipc" -f "$ROOT/deploy_key"
fi
if [ ! -d "$ROOT/repo/.git" ]; then
  if GIT_SSH_COMMAND="ssh -i $ROOT/deploy_key -o IdentitiesOnly=yes" \
      git clone -q git@github.com:Comeodore/airdanger-api.git "$ROOT/repo"; then
    git -C "$ROOT/repo" config core.sshCommand "ssh -i $ROOT/deploy_key -o IdentitiesOnly=yes"
  else
    echo "!! add this deploy key (with write access) to Comeodore/airdanger-api, then re-run:"
    cat "$ROOT/deploy_key.pub"
  fi
fi

install -m 644 systemd/* /etc/systemd/system/
systemctl daemon-reload
systemctl enable airdanger-review-firewall.service
systemctl restart airdanger-review-firewall.service
for f in bot.env cloudflare.env claude.env; do
  [ -s "$ROOT/$f" ] || echo "!! $ROOT/$f is missing (see CLAUDE.md in the repository root)"
done
if [ ${#running[@]} -gt 0 ]; then
  echo "Installed. Starting again: ${running[*]}"
else
  echo "Installed. Not started. When the keys are in place and the API is deployed:"
  echo "  airdanger-review-login"
  echo "  systemctl enable --now airdanger-review-bot.service airdanger-review.path \\"
  echo "      airdanger-review-marks.timer airdanger-review-daily.timer"
fi
