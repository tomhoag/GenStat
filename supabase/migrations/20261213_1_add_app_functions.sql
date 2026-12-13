-- Issue #3, step 1 of 2: functions the app calls instead of writing tables.
--
-- Additive and safe to run any time: nothing that works today stops
-- working. Run this BEFORE installing an app build that uses these
-- functions, and before step 2.
--
-- Each function is SECURITY DEFINER (it runs with the owner's rights, so
-- it works after anon loses direct write access) and only does one narrow
-- thing. The device token acts as the caller's proof of identity for its
-- own device_tokens row.

-- Register (or re-activate) this device's APNs token.
CREATE OR REPLACE FUNCTION public.register_device_token(p_token text, p_platform text DEFAULT 'ios')
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    IF p_token IS NULL OR p_token !~ '^[0-9a-f]{64,200}$' THEN
        RAISE EXCEPTION 'invalid device token' USING ERRCODE = '22023';
    END IF;
    INSERT INTO device_tokens (token, platform, active)
    VALUES (p_token, coalesce(p_platform, 'ios'), true)
    ON CONFLICT (token) DO UPDATE
        SET active = true, platform = excluded.platform, updated_at = now();
END;
$$;

-- Save this device's notification switches (app Settings sheet).
CREATE OR REPLACE FUNCTION public.set_notification_preferences(
    p_token text,
    p_notify_state_changes boolean,
    p_notify_exercise_overdue boolean
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
    IF p_notify_state_changes IS NULL OR p_notify_exercise_overdue IS NULL THEN
        RAISE EXCEPTION 'preferences must not be null' USING ERRCODE = '22023';
    END IF;
    UPDATE device_tokens
       SET notify_state_changes = p_notify_state_changes,
           notify_exercise_overdue = p_notify_exercise_overdue,
           updated_at = now()
     WHERE token = p_token;
END;
$$;

-- "Dismiss Exercise Reminder" in the app.
CREATE OR REPLACE FUNCTION public.clear_exercise_schedule_check()
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = public
AS $$
    UPDATE generator_status SET exercise_schedule_check_needed = false WHERE id = 1;
$$;

-- "Mark Service Complete" in the app. The hours must be within the
-- generator's current runtime, so the function can't be used to push the
-- next service far into the future.
CREATE OR REPLACE FUNCTION public.log_service_completed(p_hours real)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_runtime real;
BEGIN
    SELECT coalesce(generator_runtime_hours, 0) INTO v_runtime FROM generator_status WHERE id = 1;
    IF p_hours IS NULL OR p_hours < 0 OR p_hours > v_runtime + 1 THEN
        RAISE EXCEPTION 'service hours out of range' USING ERRCODE = '22023';
    END IF;
    UPDATE generator_status
       SET last_service_hours = p_hours, service_check_needed = false
     WHERE id = 1;
END;
$$;

-- Only the API roles may call them.
REVOKE ALL ON FUNCTION public.register_device_token(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.set_notification_preferences(text, boolean, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.clear_exercise_schedule_check() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.log_service_completed(real) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.register_device_token(text, text) TO anon, authenticated;
GRANT EXECUTE ON FUNCTION public.set_notification_preferences(text, boolean, boolean) TO anon, authenticated;
GRANT EXECUTE ON FUNCTION public.clear_exercise_schedule_check() TO anon, authenticated;
GRANT EXECUTE ON FUNCTION public.log_service_completed(real) TO anon, authenticated;
