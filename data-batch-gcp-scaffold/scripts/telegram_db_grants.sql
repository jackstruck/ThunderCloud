-- The Telegram VM inventories and enqueues, but cannot edit ordinary runs.
DO $$
DECLARE
    principal text := current_setting('thundercloud.app_user');
BEGIN
    IF principal = '' THEN RAISE EXCEPTION 'Application principal is required'; END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), principal);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', principal);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON telegram_channel_state, telegram_media_item, telegram_media_output TO %I', principal);
    EXECUTE format('GRANT SELECT, INSERT ON import_queue TO %I', principal);
    EXECUTE format('GRANT SELECT ON media_run TO %I', principal);
END $$;
