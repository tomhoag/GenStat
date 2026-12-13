"""
Shared fixtures for the monitoring test suite.

Adds the monitoring directory to sys.path so tests can import modules
the same way the production code does (flat imports).
"""
import sys
import os

# Add monitoring/ to the front of sys.path so flat imports work
_monitoring_dir = os.path.dirname(os.path.abspath(__file__))
if _monitoring_dir not in sys.path:
    sys.path.insert(0, _monitoring_dir)


import pytest


@pytest.fixture(autouse=True)
def _isolate_runtime_files(tmp_path, monkeypatch):
    """Keep files the monitor writes at runtime out of the repo during tests."""
    import persistence_supabase
    monkeypatch.setattr(persistence_supabase, "PENDING_HOURS_PATH",
                        str(tmp_path / "pending_runtime_hours.json"))
