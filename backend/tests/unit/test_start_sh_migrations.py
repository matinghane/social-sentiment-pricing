"""
Static assertions for backend/start.sh (AP-041 / E3).

Ensures migrations fail-fast and env dumps do not leak connection strings.
Run: pytest backend/tests/unit/test_start_sh_migrations.py -v
"""

from pathlib import Path

START_SH = Path(__file__).resolve().parents[2] / "start.sh"


def test_start_sh_fails_fast_on_migration_and_avoids_env_dump():
    source = START_SH.read_text()

    assert '|| echo "WARNING: Migration failed' not in source
    for line in source.splitlines():
        if "env | grep" in line:
            assert "DATABASE" not in line
