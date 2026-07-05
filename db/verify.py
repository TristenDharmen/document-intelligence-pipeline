"""
Database verification — checks that we can connect to PostgreSQL
and that our 'uploader' schema tables are reachable.

Used at startup to confirm the DB is reachable before serving requests.
"""
import os
from sqlalchemy import text


def verify_db_connection(engine=None) -> dict:
    """
    Verify the database connection.

    Accepts an optional SQLAlchemy engine. If not provided, creates one
    from DATABASE_URL. Returns a dict with 'ok' (bool) and details.
    """
    try:
        if engine is None:
            # Build a fresh engine if not passed one
            from sqlalchemy import create_engine
            database_url = os.getenv("DATABASE_URL")
            if not database_url:
                return {"ok": False, "error": "DATABASE_URL not set"}
            engine = create_engine(database_url, pool_pre_ping=True)

        with engine.connect() as conn:
            # Pull current connection info
            host = conn.execute(text("SELECT inet_server_addr()::text")).scalar() or "local"
            port = conn.execute(text("SELECT inet_server_port()")).scalar()
            database = conn.execute(text("SELECT current_database()")).scalar()
            user = conn.execute(text("SELECT current_user")).scalar()

            # Try to count files (will fail gracefully if uploader.files doesn't exist yet)
            tables_msg = None
            try:
                count = conn.execute(text("SELECT COUNT(*) FROM uploader.files")).scalar()
                tables_msg = f"files ({count} rows)"
            except Exception:
                tables_msg = "⚠️  Migrations NOT applied yet (run: alembic upgrade head)"

            return {
                "ok": True,
                "host": f"{host}:{port}" if host != "local" else f"localhost:{port}",
                "database": database,
                "user": user,
                "tables_msg": tables_msg,
            }
    except Exception as e:
        return {"ok": False, "error": str(e)}