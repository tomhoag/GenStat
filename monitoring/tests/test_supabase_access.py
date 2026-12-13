"""Tests for the monitor's Supabase key handling (#3)."""

import os

import config_secrets
from config_secrets import load_secrets
from supabase_client import choose_api_key


class TestChooseApiKey:

    def test_prefers_secret_key(self):
        assert choose_api_key("sb_secret_abc", "sb_publishable_xyz") == ("sb_secret_abc", True)

    def test_falls_back_to_publishable_key(self):
        assert choose_api_key(None, "sb_publishable_xyz") == ("sb_publishable_xyz", False)


class TestMonitorSecretsFile:

    def test_monitor_secrets_added_on_top(self, tmp_path):
        path = tmp_path / "monitor_secrets.conf"
        path.write_text("# comment\nSUPABASE_SECRET_KEY = sb_secret_123\n")
        secrets = load_secrets(str(path))
        assert secrets["SUPABASE_SECRET_KEY"] == "sb_secret_123"
        assert "SUPABASE_URL" in secrets  # Secrets.xcconfig still loaded

    def test_missing_monitor_secrets_file_is_fine(self, tmp_path):
        secrets = load_secrets(str(tmp_path / "nope.conf"))
        assert "SUPABASE_SECRET_KEY" not in secrets

    def test_placeholder_secret_is_treated_as_missing(self, monkeypatch):
        monkeypatch.setitem(config_secrets._secrets, "SUPABASE_SECRET_KEY", "YOUR_SUPABASE_SECRET_KEY")
        assert config_secrets.optional_secret("SUPABASE_SECRET_KEY") is None
        monkeypatch.setitem(config_secrets._secrets, "SUPABASE_SECRET_KEY", "sb_secret_real")
        assert config_secrets.optional_secret("SUPABASE_SECRET_KEY") == "sb_secret_real"

    def test_template_is_a_placeholder(self):
        import os
        template = os.path.join(os.path.dirname(config_secrets.__file__), "monitor_secrets.conf.template")
        values = config_secrets._parse_assignments(template)
        assert values["SUPABASE_SECRET_KEY"].startswith("YOUR_")


class TestSchemaAccessModel:
    """The SQL must not give anon write access back (#3)."""

    def _read(self, *parts):
        import os
        root = os.path.join(os.path.dirname(config_secrets.__file__), "..")
        with open(os.path.join(root, *parts)) as f:
            return f.read()

    def _active_sql(self, text):
        return "\n".join(l for l in text.splitlines() if not l.strip().startswith("--"))

    def test_schema_has_no_anon_write_policies(self):
        sql = self._active_sql(self._read("supabase", "schema.sql"))
        assert 'CREATE POLICY "Allow anonymous write"' not in sql
        assert 'CREATE POLICY "Allow anonymous insert"' not in sql
        assert 'CREATE POLICY "Allow anonymous update"' not in sql
        assert "ON device_tokens FOR SELECT TO anon" not in sql

    def test_step_two_drops_every_anon_write(self):
        sql = self._active_sql(self._read("supabase", "migrations", "20261213_2_restrict_anon.sql"))
        for policy, table in [("write", "generator_status"), ("insert", "generator_events"),
                              ("read", "device_tokens"), ("insert", "device_tokens"),
                              ("update", "device_tokens")]:
            assert f'DROP POLICY IF EXISTS "Allow anonymous {policy}"' in sql
            assert table in sql

    def test_functions_are_security_definer_with_fixed_search_path(self):
        sql = self._active_sql(self._read("supabase", "migrations", "20261213_1_add_app_functions.sql"))
        assert sql.count("SECURITY DEFINER") == 4
        assert sql.count("SET search_path = public") == 4
        assert sql.count("FROM PUBLIC;") == 4


class TestExplicitGrants:
    """Supabase stopped auto-granting new public tables on 2026-10-30, so
    a fresh schema.sql run must grant every role what it needs."""

    def _schema(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, "supabase", "schema.sql")) as f:
            return "\n".join(l for l in f.read().splitlines() if not l.lstrip().startswith("--"))

    def test_anon_reads_status_and_events(self):
        assert "GRANT SELECT ON generator_status, generator_events TO anon;" in self._schema()

    def test_anon_gets_nothing_on_device_tokens(self):
        sql = self._schema()
        for line in sql.splitlines():
            if line.startswith("GRANT") and "TO anon" in line:
                assert "device_tokens" not in line

    def test_service_role_can_write_every_table(self):
        sql = self._schema()
        assert ("GRANT SELECT, INSERT, UPDATE, DELETE ON generator_status, "
                "generator_events, device_tokens TO service_role;") in sql
        assert ("GRANT USAGE, SELECT ON SEQUENCE generator_events_id_seq, "
                "device_tokens_id_seq TO service_role;") in sql

    def test_grants_come_after_tables(self):
        sql = self._schema()
        assert sql.index("CREATE TABLE IF NOT EXISTS device_tokens") < sql.index("TO service_role;")

    def test_every_function_is_executable_by_anon(self):
        sql = self._schema()
        for fn in ("register_device_token(text, text)",
                   "set_notification_preferences(text, boolean, boolean)",
                   "clear_exercise_schedule_check()",
                   "log_service_completed(real)"):
            assert f"GRANT EXECUTE ON FUNCTION public.{fn} TO anon, authenticated;" in sql
