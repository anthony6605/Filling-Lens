"""FilingLens HTTP API. Endpoints are added phase by phase (see README)."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from filinglens import __version__
from filinglens.db.connection import connect

app = FastAPI(title="FilingLens", version=__version__)


@app.get("/health")
def health() -> JSONResponse:
    """Liveness plus a database check. Returns 503 if Postgres is unreachable."""
    try:
        with connect() as conn:
            row = conn.execute("SELECT count(*) AS n FROM ops.schema_migrations").fetchone()
        db = {"ok": True, "migrations": row["n"] if row else 0}
    except Exception as e:  # report, don't crash, on any DB error
        db = {"ok": False, "error": type(e).__name__}
    status = 200 if db["ok"] else 503
    return JSONResponse(
        {"status": "ok" if db["ok"] else "degraded", "version": __version__, "db": db},
        status_code=status,
    )
