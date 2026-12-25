CREATE TABLE IF NOT EXISTS devices (
    token       TEXT PRIMARY KEY,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE devices ADD COLUMN IF NOT EXISTS warnings BOOLEAN NOT NULL DEFAULT true;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS sound TEXT NOT NULL DEFAULT 'alert.caf';

ALTER TABLE devices ADD COLUMN IF NOT EXISTS la_start_token TEXT;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS la_update_token TEXT;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS critical BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS critical_volume DOUBLE PRECISION NOT NULL DEFAULT 1;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS model TEXT;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS ios_version TEXT;

-- Registered from Apple's networks: App Review / TestFlight review devices. Kept so
-- their prefs calls work, but they get no pushes and can't mark the feed. Set by the
-- latest registration, so a real device that once came through Apple recovers.
ALTER TABLE devices ADD COLUMN IF NOT EXISTS reviewer BOOLEAN NOT NULL DEFAULT false;

-- The app's master switch: a muted device stays registered (so one PATCH brings it
-- back) but is left out of every send: pushes, critical alerts, all clear, Live Activity.
ALTER TABLE devices ADD COLUMN IF NOT EXISTS muted BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS pushes (
    id        BIGSERIAL PRIMARY KEY,
    channel   TEXT NOT NULL,
    type      TEXT NOT NULL,
    severity  TEXT NOT NULL,
    text      TEXT NOT NULL,
    pushed    BOOLEAN NOT NULL DEFAULT true,
    ts        TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE pushes ADD COLUMN IF NOT EXISTS pushed BOOLEAN NOT NULL DEFAULT true;

CREATE INDEX IF NOT EXISTS idx_pushes_ts ON pushes (ts DESC);

CREATE INDEX IF NOT EXISTS idx_pushes_ts_id ON pushes (ts DESC, id DESC);

ALTER TABLE pushes ADD COLUMN IF NOT EXISTS msg_id BIGINT;

-- What a review settled this decision should have been (nothing / warning / siren /
-- clear) when it differs from what went out; written by the review worker, never by
-- the detector. NULL = not reviewed, or reviewed and found right.
ALTER TABLE pushes ADD COLUMN IF NOT EXISTS review_verdict TEXT;

ALTER TABLE pushes ADD COLUMN IF NOT EXISTS review_note TEXT;

ALTER TABLE pushes ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

-- "Wrong" marks from the feed, one per device and decision. token is not a foreign
-- key: device rows go away on APNs Unregistered, the mark should stay. request is the
-- review request that took the mark (NULL = waiting).
CREATE TABLE IF NOT EXISTS feedback (
    id          BIGSERIAL PRIMARY KEY,
    push_id     BIGINT NOT NULL REFERENCES pushes(id) ON DELETE CASCADE,
    token       TEXT NOT NULL,
    expected    TEXT NOT NULL,
    model       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    request     TEXT,
    UNIQUE (push_id, token)
);

CREATE INDEX IF NOT EXISTS idx_feedback_waiting ON feedback (created_at) WHERE request IS NULL;
