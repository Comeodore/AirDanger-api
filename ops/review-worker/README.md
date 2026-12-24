# AirDanger review worker

A Claude Code agent on minipc checks the detector's decisions and prepares fixes; the owner decides in Telegram. Built like the ContentDownloaderBot "Send to Claude" worker.

## Flow

1. **Marks.** A long press on a feed row in the app → "Неверно" → what it should have been. `POST /feedback` stores the mark in `feedback` (one per device and row). Any device can mark (closed beta).
2. **Requests.** Every 5 min `enqueue-marks` turns marks that have been quiet for 10 min into one request per night (window = marks ±3 h), at most 6 a day. At 09:20 Kyiv `enqueue-daily` queues everything since the last daily review (`daily_until` in `state.json`; normally 24 h) and marks over the cap. If the API or its database is not up yet, as right after a power cut, it retries for about 10 min and then tells the owner in Telegram. A request is a JSON file in `/root/airdanger-review/inbox/`.
3. **Review.** `airdanger-review.path` starts `review_ops.py dispatch`: a fresh checkout of `main` for the user `adreview`, then one headless Claude Code session per request (`run-request`, instructions in `CLAUDE.md`). The agent fetches the window's posts from t.me/s, replays them through the detector, records its verdict for marked rows in the DB (`db set` → the feed shows "corrected"), and if the detector is wrong commits a fix + test + golden-set update on `review/<id>`.
4. **Telegram.** `propose` re-runs the tests as root, checks that only detector files and tests changed, pushes the branch to GitHub and sends the summary to the owner (bot `@comeodore_airdanger_bot`) with **✅ Выложить / ✍️ Замечание / ✖️ Закрыть**. A review with nothing to change comes as a plain summary (with ✍️ Замечание).
5. **Выложить** (`ship`, root, only from the owner's chat): refuses during an attack (a detector alert in the last hour) or if `main` moved; runs all tests again; checks Cloudflare runs exactly `main` (no hand-made drift); uploads the brain, re-downloads and compares byte for byte (restores the previous version on mismatch); pushes `main` and updates `/root/airdanger-api`. The message gets **↩️ Откатить**: previous brain version + a commit on `main` restoring the old tree.
6. **Замечание**: the bot asks for a reply; the reply becomes a `remark` request on the same branch.
7. **Auto-ship** (owner, 2026-12-21): `propose` skips the buttons and runs `review_ops.py autoship <id>` in its own transient unit when the branch only adds posts to `tests/data/history.jsonl.gz`, the request has no marks and the summary starts with ✅ (no line starting with ❓). Same `ship` checks; paused by an attack, it is retried by the 5-minute marks timer. The message gets ↩️ Откатить as usual. Detector code always waits for the button. A successful ship closes open proposals it already contains.

The agent never holds GitHub, Cloudflare or database credentials, has no LAN access (iptables by uid) and reaches root only through `sudo airdanger-review` (see `review_ops.py agent`).

## Files on minipc

| Path | What |
|---|---|
| `/root/airdanger-review/bot.env` | `TELEGRAM_BOT_TOKEN` of the review bot (chat id comes from `/opt/monitoring/.env`) |
| `/root/airdanger-review/cloudflare.env` | `CLOUDFLARE_API_TOKEN` (Workers Scripts: Edit) and `CLOUDFLARE_ACCOUNT_ID` |
| `/root/airdanger-review/deploy_key` | GitHub deploy key with write access, used by `repo/` only |
| `/root/airdanger-review/state.json` | proposals, Telegram message ids, bot offset |
| `/home/adreview/runs/<id>.jsonl` | session transcripts |

## Install

```bash
cd ops/review-worker && sudo ./install.sh   # prints the deploy key to add on GitHub
airdanger-review-login                      # reuses the contentdl worker's Claude token
systemctl enable --now airdanger-review-bot.service airdanger-review.path \
    airdanger-review-marks.timer airdanger-review-daily.timer
```

Needs the API with `/feedback` and `app/review.py` deployed first (the queue lives in its DB and is read through `docker exec airdanger-api python -m app.review`).

Tests: `python3 ops/review-worker/test_review_ops.py` (stdlib, offline).
