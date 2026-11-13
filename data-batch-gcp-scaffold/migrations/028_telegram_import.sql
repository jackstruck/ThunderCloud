-- Channel scans and per-attachment archive/queue receipts are independent.
CREATE TABLE telegram_channel_state (
    channel_id bigint PRIMARY KEY,
    backfill_snapshot_max_id bigint,
    backfill_cursor bigint NOT NULL DEFAULT 0,
    backfill_complete boolean NOT NULL DEFAULT false,
    last_scanned_message_id bigint NOT NULL DEFAULT 0,
    last_scan_started_at timestamptz,
    last_scan_succeeded_at timestamptz,
    CHECK (channel_id > 0),
    CHECK (backfill_cursor >= 0),
    CHECK (last_scanned_message_id >= 0)
);

CREATE TABLE telegram_media_item (
    channel_id bigint NOT NULL REFERENCES telegram_channel_state(channel_id),
    message_id bigint NOT NULL,
    attachment_index smallint NOT NULL DEFAULT 0,
    grouped_id bigint,
    posted_at timestamptz NOT NULL,
    media_id bigint,
    mime_type text,
    filename text,
    reported_bytes bigint,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','leased','archived','queued','needs_review')),
    original_object_name text,
    original_generation bigint,
    original_sha256 char(64),
    original_bytes bigint,
    expected_output_count integer,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_owner uuid,
    lease_expires_at timestamptz,
    last_error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id,message_id,attachment_index),
    CHECK (message_id > 0 AND attachment_index >= 0),
    CHECK (reported_bytes IS NULL OR reported_bytes >= 0),
    CHECK (original_bytes IS NULL OR original_bytes > 0),
    CHECK (expected_output_count IS NULL OR expected_output_count > 0),
    CHECK ((original_object_name IS NULL) = (original_generation IS NULL)),
    CHECK ((original_object_name IS NULL) = (original_sha256 IS NULL)),
    CHECK ((original_object_name IS NULL) = (original_bytes IS NULL))
);
CREATE INDEX telegram_media_pending_idx ON telegram_media_item
    (next_attempt_at,channel_id,message_id) WHERE state IN ('pending','leased','archived');

CREATE TABLE telegram_media_output (
    channel_id bigint NOT NULL,
    message_id bigint NOT NULL,
    attachment_index smallint NOT NULL,
    converter_version integer NOT NULL,
    segment_index integer NOT NULL,
    start_ms bigint,
    end_ms bigint,
    object_name text NOT NULL,
    object_generation bigint NOT NULL,
    sha256 char(64) NOT NULL,
    object_bytes bigint NOT NULL,
    content_type text NOT NULL CHECK (content_type IN ('image/jpeg','image/png','video/mp4')),
    idempotency_key text NOT NULL UNIQUE,
    queue_id uuid REFERENCES import_queue(queue_id),
    run_id uuid REFERENCES media_run(run_id),
    state text NOT NULL DEFAULT 'archived' CHECK (state IN ('archived','queued','submitted')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id,message_id,attachment_index,converter_version,segment_index),
    FOREIGN KEY (channel_id,message_id,attachment_index)
        REFERENCES telegram_media_item(channel_id,message_id,attachment_index),
    CHECK (converter_version > 0 AND segment_index >= 0 AND object_generation > 0 AND object_bytes > 0),
    CHECK ((start_ms IS NULL) = (end_ms IS NULL)),
    CHECK (start_ms IS NULL OR (start_ms >= 0 AND end_ms > start_ms))
);
CREATE INDEX telegram_media_output_queue_idx ON telegram_media_output(queue_id) WHERE queue_id IS NOT NULL;
