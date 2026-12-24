import psycopg
import pytest

from filinglens.db.migrate import MigrationError, discover, migrate

pytestmark = pytest.mark.integration


def test_migrate_applies_all_then_is_noop(pg_url):
    migrate(pg_url)  # other tests may already have migrated this session's database
    assert migrate(pg_url) == []

    with psycopg.connect(pg_url) as conn:
        recorded = {r[0] for r in conn.execute("SELECT name FROM ops.schema_migrations")}
        assert {m.name for m in discover()} <= recorded
        schemas = {
            r[0]
            for r in conn.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
        }
        assert {"bronze", "silver", "audit", "gold", "ref", "ops"} <= schemas
        ext = conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
        assert ext is not None


def test_manifest_rejects_bad_status(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at, status) "
            "VALUES ('x', '0000320193', '10-K', '2024-11-01', 'bogus')"
        )


def test_financial_facts_dedupe_key_covers_instant_facts(pg_url):
    migrate(pg_url)
    row = (
        "INSERT INTO silver.financial_facts (cik, concept, unit, value, period_start, period_end,"
        " is_instant, accession_no, filed_at) VALUES"
        " ('0000320193', 'us-gaap:Assets', 'USD', 1, NULL, '2024-09-28', true, 'a', '2024-11-01')"
    )
    with psycopg.connect(pg_url) as conn:
        conn.execute(row)
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(row)


def test_vector_column_accepts_384_dims(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url) as conn:
        conn.execute(
            "INSERT INTO bronze.filing_manifest (accession_no, cik, form, filed_at) "
            "VALUES ('acc-1', '0000320193', '10-K', '2024-11-01')"
        )
        sid = conn.execute(
            "INSERT INTO silver.filing_sections (accession_no, cik, form, item, text, char_count,"
            " text_hash) VALUES ('acc-1', '0000320193', '10-K', '1A', 't', 1, repeat('0', 64))"
            " RETURNING section_id"
        ).fetchone()[0]
        vec = "[" + ",".join(["0.1"] * 384) + "]"
        conn.execute(
            "INSERT INTO silver.chunks (section_id, ordinal, text, token_count, char_start,"
            " char_end, embedding, accession_no, cik, form, item)"
            " VALUES (%s, 0, 't', 1, 0, 1, %s::vector, 'acc-1', '0000320193', '10-K', '1A')",
            (sid, vec),
        )


def test_changed_migration_is_refused(pg_url, tmp_path):
    (tmp_path / "9001_a.sql").write_text("CREATE TABLE ops.tmp_a (id int);")
    migrate(pg_url, tmp_path)
    (tmp_path / "9001_a.sql").write_text("CREATE TABLE ops.tmp_a (id bigint);")
    with pytest.raises(MigrationError, match="changed after it was applied"):
        migrate(pg_url, tmp_path)
