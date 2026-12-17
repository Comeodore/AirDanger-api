#!/bin/bash
# Installs the AirDanger review worker on minipc (LXC 104, Ubuntu 22.04). Idempotent; run as root
# from this directory of a checkout of the airdanger-api main branch. See README.md.
set -euo pipefail
cd "$(dirname "$0")"
ROOT=/root/airdanger-review
LIB=/usr/local/lib/airdanger-review

id adreview >/dev/null 2>&1 || useradd --create-home --shell /bin/bash adreview
install -d -m 700 "$ROOT" "$ROOT/inbox" "$ROOT/tmp"
install -d -o adreview -g adreview -m 750 /home/adreview/.claude /home/adreview/out \
  /home/adreview/requests /home/adreview/runs

install -d -m 755 "$LIB"
install -m 755 review_ops.py run-request firewall "$LIB/"
install -m 755 airdanger-review /usr/local/bin/airdanger-review
install -m 755 login /usr/local/sbin/airdanger-review-login
install -o adreview -g adreview -m 644 CLAUDE.md /home/adreview/.claude/CLAUDE.md

echo 'adreview ALL=(root) NOPASSWD: /usr/local/bin/airdanger-review' > /etc/sudoers.d/airdanger-review.new
chmod 440 /etc/sudoers.d/airdanger-review.new
visudo -cf /etc/sudoers.d/airdanger-review.new
mv /etc/sudoers.d/airdanger-review.new /etc/sudoers.d/airdanger-review

# GitHub: root's own deploy key, used only by the mirror (publishes review branches, ships main).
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
git config --global --get-all safe.directory | grep -qx /home/adreview/airdanger-api \
  || git config --global --add safe.directory /home/adreview/airdanger-api

if [ ! -x /home/adreview/.local/bin/claude ]; then
  runuser -u adreview -- bash -c 'curl -fsSL https://claude.ai/install.sh | bash' >/dev/null
fi

install -m 644 systemd/* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now airdanger-review-firewall.service
for f in bot.env cloudflare.env; do
  [ -s "$ROOT/$f" ] || echo "!! $ROOT/$f is missing (see README.md)"
done
echo "Installed. Not started. When the keys are in place and the API is deployed:"
echo "  airdanger-review-login"
echo "  systemctl enable --now airdanger-review-bot.service airdanger-review.path \\"
echo "      airdanger-review-marks.timer airdanger-review-daily.timer"
