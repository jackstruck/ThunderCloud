-- Keep durable scan totals without storing text-only messages or captions.
ALTER TABLE telegram_channel_state
    ADD COLUMN scanned_message_count bigint NOT NULL DEFAULT 0,
    ADD COLUMN excluded_message_count bigint NOT NULL DEFAULT 0,
    ADD CONSTRAINT telegram_scan_counts_valid CHECK (
        scanned_message_count >= 0
        AND excluded_message_count >= 0
        AND excluded_message_count <= scanned_message_count
    );
