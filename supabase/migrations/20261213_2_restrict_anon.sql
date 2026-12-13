-- Issue #3, step 2 of 2: take direct write access away from the anon role.
--
-- Run this ONLY after:
--   1. step 1 (20261213_1_add_app_functions.sql) has been run,
--   2. the monitor on the Mini is running this release with
--      SUPABASE_SECRET_KEY set in monitoring/monitor_secrets.conf
--      (its log says "Supabase: using the secret key"), and
--   3. every phone has the app build that calls the step-1 functions.
-- Otherwise the monitor can't record state changes, and older app builds
-- can't register for pushes or save their notification switches.
--
-- After this, anon (the publishable key in the app, the widget and the
-- Scriptable script) can only read generator_status and generator_events.
-- The monitor uses the secret key, which bypasses RLS.

DROP POLICY IF EXISTS "Allow anonymous write"  ON generator_status;
DROP POLICY IF EXISTS "Allow anonymous insert" ON generator_events;
DROP POLICY IF EXISTS "Allow anonymous read"   ON device_tokens;
DROP POLICY IF EXISTS "Allow anonymous insert" ON device_tokens;
DROP POLICY IF EXISTS "Allow anonymous update" ON device_tokens;

-- Belt and braces: no table privileges beyond reading where anon needs it.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON generator_status, generator_events FROM anon;
REVOKE ALL ON device_tokens FROM anon;

-- Rollback (restores the old, open policies) if something was missed:
--   CREATE POLICY "Allow anonymous write"  ON generator_status FOR ALL    TO anon USING (true) WITH CHECK (true);
--   CREATE POLICY "Allow anonymous insert" ON generator_events FOR INSERT TO anon WITH CHECK (true);
--   CREATE POLICY "Allow anonymous read"   ON device_tokens    FOR SELECT TO anon USING (true);
--   CREATE POLICY "Allow anonymous insert" ON device_tokens    FOR INSERT TO anon WITH CHECK (true);
--   CREATE POLICY "Allow anonymous update" ON device_tokens    FOR UPDATE TO anon USING (true) WITH CHECK (true);
--   GRANT INSERT, UPDATE, DELETE ON generator_status, generator_events TO anon;
--   GRANT SELECT, INSERT, UPDATE ON device_tokens TO anon;
