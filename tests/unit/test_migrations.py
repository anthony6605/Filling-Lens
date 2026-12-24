import pytest

from filinglens.db.migrate import MigrationError, discover


def test_discover_finds_ordered_migrations():
    migs = discover()
    assert migs, "expected at least one migration"
    assert [m.version for m in migs] == sorted(m.version for m in migs)
    assert migs[0].name == "0001_init.sql"


def test_bad_file_name_rejected(tmp_path):
    (tmp_path / "init.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="Bad migration file name"):
        discover(tmp_path)


def test_duplicate_versions_rejected(tmp_path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "0001_b.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="Duplicate"):
        discover(tmp_path)


def test_init_creates_all_schemas():
    sql = discover()[0].sql
    for schema in ("bronze", "silver", "audit", "gold", "ref", "ops"):
        assert f"CREATE SCHEMA IF NOT EXISTS {schema};" in sql
