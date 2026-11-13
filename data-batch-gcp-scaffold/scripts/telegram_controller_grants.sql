-- The controller observes only historical handoff status before retiring its schedule.
DO $$
DECLARE
    principal text := current_setting('thundercloud.app_user');
BEGIN
    IF principal = '' THEN RAISE EXCEPTION 'Controller principal is required'; END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), principal);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', principal);
    EXECUTE format('GRANT SELECT ON telegram_channel_state, telegram_media_item TO %I', principal);
END $$;
