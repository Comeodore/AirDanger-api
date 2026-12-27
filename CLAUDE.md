# Air Danger server

Reads three Telegram channels, decides whether a post means a ballistic threat to Kyiv and pushes it to the iOS app
(a separate repository). A wrong decision is a missed siren or a false alarm at night for real people: change detection
narrowly and prove every change on the golden set.

The review worker's sessions load this file too. If you are one (user `adreview`, a request JSON in the prompt), your
instructions are `~/.claude/CLAUDE.md`, installed from `ops/review-worker/CLAUDE.md`, and they win wherever the two
differ. "Detector rules" bind you. "Commands" and "How we work" do not: test only with `sudo airdanger-review test`,
work alone, never push or deploy.

## Architecture

- `airdanger-edge` (`edge/edge.js`, Cloudflare Worker with one Durable Object) polls the channels over MTProto and t.me/s,
  the first source to see a post wins, and sends the alert pushes to APNs itself.
- `airdanger-brain` (`edge/worker.py` over `app/brain.py`, Cloudflare Python Worker) decides. It is stateless: the edge
  keeps the context and cooldown state and passes it in with every post.
- The API (FastAPI, Postgres, Docker on the home host) keeps devices, the feed and "wrong" marks, and sends Live Activities
  and the test push. The edge pulls devices from it once a minute (a mute applies that late) and reports decisions back.
  It runs with `INGEST=false`: `ingest.py`, `mtproto.py` and `AppContext.handle_message` are a standby path, which
  `test_brain` holds to the brain's decisions.

The path of a post:

1. `DangerService.evaluate` reads it with its channel's profile: nothing, warning (silent push), siren (`inbound`), all clear.
2. `SkyContext` keeps for 20 minutes which weapons any channel named, so it knows whether a bare "ще ціль на Бориспіль" is
   ballistic. An all clear for Kyiv resets it, and is pushed once within 90 minutes of the last pushed threat.
3. `PushLedger` is one 120 s cooldown for all channels, started by a delivered push; only a higher rank (siren over
   warning, IRBM over both) breaks it. A suppressed decision still goes to the feed, with `pushed=false`.
4. A pushed siren starts a Live Activity episode in the API; an all clear or 15 quiet minutes end it. The episode is in
   memory: restarting the API during an attack drops it.

- Channels: `rocketskyiv` is about Kyiv, `war_monitor` marks posts with a leading emoji, `kpszsu` (the Air Force) covers the
  whole country. The list is repeated in `edge/edge.js`, `app/config.py`, `app/profiles.py` and the host's `.env`.
- Data: `devices` (`muted` and `reviewer`, Apple's review devices, get no alert pushes and no Live Activity), `pushes` (the
  feed, with the review's verdict), `feedback` (marks). `schema.sql` runs on every API start: idempotent statements only.
  Silent decisions are only in the edge, for 14 days: `GET /decisions?since=<ms>` with the `x-key` header.
- Golden set: `tests/data/history.jsonl.gz` has every tracked post in time order with the verdict it should have (`v`: n, w,
  s, c), `known_wrong.json` those the detector still gets wrong. `test_history` replays them all with the state carried over
  and fails on any other difference, also when a listed post becomes right: take it off the list in the same change.

## Commands

```bash
# Fixture-free tests with the history replay, in the API image
docker build -t airdanger-api:latest .
docker run --rm --network none -v "$PWD":/src:ro -w /src airdanger-api:latest python tools/run_tests.py [test_module ...]
# All Python tests, on 3.12 with requirements-dev.txt; test_db is skipped without the variable
docker compose -f docker-compose.test.yml up -d
TEST_DATABASE_URL=postgresql://test:test@localhost:55432/test python -m pytest
(cd edge && npm ci && npm test)
python3 ops/review-worker/test_review_ops.py
# Both Cloudflare workers as one JSON file, {"files": {"brain", "edge"}, "hashes"}; needs npm ci in edge/
python3 edge/bundle.py <out.json>
# The API: rsync of the working tree, image build, new container, health check
HOST=user@your-server ./deploy.sh
```

- `deploy.sh` changes no decision; the brain does: `edge/worker.py`, the `APP_MODULES` of `edge/bundle.py` and the vendored
  `danger/` package. Cloudflare must equal `main` in them byte for byte, or the review worker refuses to ship.
- The bot's button uploads the brain. For a detector change pushed straight to `main`, run on the host
  `sudo /usr/local/lib/airdanger-review/review_ops.py upload-brain`: it has the checks and the undo of a ship, updates
  the live copy and prints the previous version id.
- Nothing in the repo deploys `airdanger-edge`. Its bindings are set only in Cloudflare and must survive an upload.

## Detector rules

The owner's decisions, encoded in the tests. Ask him about an ambiguous case, and about verdicts that move on the history.

- Only ballistics and IRBMs push, never drones or cruise missiles. Tallies, aftermath and "я вас попереджав" are silent.
- `war_monitor` and `kpszsu` siren only when the post names Kyiv, its districts, suburbs or oblast. A far town of the
  oblast (`KYIV_OBLAST_FAR`) does not count, even next to a ballistic weapon.
- Without Kyiv, a `war_monitor` "☄ Вихід балістики <site>" is a warning for a northern site (`KYIV_AXIS_SITES`) and
  nothing for a southern one; its "🟣 Загроза балістики з <site>" is a warning for every site.
- A `kpszsu` "Загроза застосування балістичного озброєння" is a warning when it names the north, the northern or
  central oblasts, or no direction at all. For the south or the east alone, or for other oblasts by name, it is silent.
- A bare follow-up pushes only inside an open ballistic context and only when it points at Kyiv: the city, a district
  or suburb, "сюди", a northern site. One that names no Kyiv stays silent, even right after a launch.
- Every `rocketskyiv` intel early warning ("48 годин США", "72 години ГУР", "відмічена підготовка", "за інформацією
  розвідки … очікуємо") is a warning that opens no context for bare targets.
- An untyped `kpszsu` "ракета на Київ/Київщину" is a siren, unless a cruise missile was named in the last 20 minutes and no
  ballistic since. Kh-22/32 counts here only when `kpszsu` itself named it; a Kh-32-only strike on the city is then silent
  too. Do not propose a warning for it unless a real case shows harm.

## Review worker

`ops/review-worker/` is a headless Claude Code agent on the home host; its `CLAUDE.md` is its instructions, not docs.

1. A mark in the app or the daily timer (09:20 Kyiv) queues a request. `dispatch` runs a session for it as `adreview` on a
   fresh checkout of `main`, which replays the posts, records verdicts for the marks and commits to `review/<id>`. The
   agent never deploys, touches only detector files and tests (`SHIP_ALLOWED`) and has no access to the home network.
   It counts as hostile: root runs git only in its own mirror and touches the agent's home only through `as_agent()`.
2. `propose` re-runs the tests as root and sends the summary to the owner in Telegram. "Выложить" ships the brain, `main`
   and `/root/airdanger-api`, unless there was an alert within the hour or `main` or Cloudflare moved. "↩️ Откатить"
   under a shipped report returns the previous brain and adds a commit with the previous tree to `main`; it works until
   the next ship, after that revert the commit on `main` and run `upload-brain`. A ship or a rollback cut short is
   finished or undone by the 5-minute timer; if `main` or the brain was changed by hand meanwhile, a waiting rollback
   ends and the owner is told what is left to do.
3. A branch that only adds golden-set posts, with no marks and no doubts in the summary, ships by itself when the
   session ends.

So the worker pushes to `main` too: fetch before a push, and never force `main` without a lease. Changing a brain file
on `main` without uploading the brain blocks every ship, and the button refuses a proposal made on another `main`.

A ship does not update the worker itself: on the host, run `sudo ./install.sh` from a checkout of `main`; it refuses
while a review runs, restarts what was running and updates Claude Code. `/root/airdanger-review/` there has `bot.env`
(`TELEGRAM_BOT_TOKEN`), `cloudflare.env` (`CLOUDFLARE_API_TOKEN` with Workers Scripts: Edit, `CLOUDFLARE_ACCOUNT_ID`),
`claude.env` (written by `airdanger-review-login`), `deploy_key` (GitHub, write), `runs/` (transcripts) and
`inbox/failed/` (requests given up: move one back to `inbox/` to repeat it).

## Conventions

- Detection words live in `app/danger_service.py` and `app/geo.py`. Of the vendored package only the regex helpers,
  `SAFETY` and `IRBM_DANGER` are used: editing its other word lists changes nothing.
- Brain modules use the standard library only; a new one goes into `APP_MODULES`. The live timings are the constants in
  `app/brain.py`; their twins in `app/config.py` drive only the standby path.
- A detector change brings a focused test in `test_channels.py` and its posts in the golden set. Tests are plain functions
  without fixtures, to run in the API image; a new module goes into `tools/run_tests.py`.
- New API fields are optional: the edge and the installed apps do not update together with the API.
- The test push keys in `app/push.py` equal `TestPushText` in the app byte for byte.
- One reader per Telegram session: using `TG_SESSION` in a second place makes Telegram revoke it.
- Comments are rare: only what a reader must know and the code cannot say (a reason that is not obvious, a contract
  with the app, a workaround). None that retells the code, marks a section or tells history.

## How we work

- This file is the project's only documentation and says how things are. Nothing in it is final: any line can change
  after research into current best practice and the owner's agreement. Rewrite a changed decision in place as if it had
  always been so: no changelog, no dates, no "previously".
- Keep no other docs, plans, notes or memory files, and no project agents or skills. Durable knowledge goes here in few
  words; the rest is the code.
- Work through subagents with a clean context. The main session (the latest Fable, high effort) plans, briefs, reviews
  and integrates; subagents (the latest Opus, xhigh effort) research and implement. A brief stands on its own: the goal,
  the files, the limits, what done looks like.
- One commit per feature, holding all of it: code, tests, golden-set posts. Split it into two or three only when that
  makes the structure clearer. No fix-up or work-in-progress commits on `main`, none for review findings either: fold
  them into the feature's commit first. A review the worker ships is a commit of its own.
- When the owner agrees a feature is done: commit, push to `main`, deploy what changed (the API, the brain, the worker).
