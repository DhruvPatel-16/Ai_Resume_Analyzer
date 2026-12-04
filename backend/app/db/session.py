import os
from threading import Lock

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

from backend.app.core.config import settings


on_vercel = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))
connection_string = settings.DATABASE_URL.strip()
if connection_string.startswith("postgres://"):
    connection_string = connection_string.replace("postgres://", "postgresql://", 1)
url = make_url(connection_string)
if on_vercel and url.get_backend_name() != "postgresql":
    raise RuntimeError("Set DATABASE_URL to the pooled PostgreSQL connection string in Vercel.")

engine_options = {"hide_parameters": True}
if url.get_backend_name() == "postgresql":
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg2")
    # Prisma-specific pooler options in Marketplace URLs are not libpq parameters.
    url = url.difference_update_query(["pgbouncer", "connection_limit"])
    if on_vercel and "sslmode" not in url.query:
        url = url.update_query_dict({"sslmode": "require"})
    engine_options.update(connect_args={"connect_timeout": 10}, pool_pre_ping=True)
    if on_vercel:
        engine_options["poolclass"] = NullPool
elif url.get_backend_name() == "sqlite":
    engine_options["connect_args"] = {"check_same_thread": False}

engine = create_engine(url, **engine_options)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()
_initialized = False
_init_lock = Lock()


def ensure_db_initialized():
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:
            return
        from backend.app.db import models  # Register all tables before creating the schema.

        with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                # Coordinate schema creation across concurrent function cold starts.
                conn.execute(text("SELECT pg_advisory_xact_lock(824359024)"))
            Base.metadata.create_all(conn)
            columns = inspect(conn).get_columns("resumes")
            if not any(column["name"] == "file_data" for column in columns):
                conn.execute(text("ALTER TABLE resumes ADD COLUMN file_data TEXT"))
            if conn.dialect.name == "postgresql" and conn.scalar(text(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon')"
            )):
                # Supabase's Data API must not expose these backend-owned tables.
                for table in Base.metadata.sorted_tables:
                    enabled = conn.scalar(text(
                        "SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass(:name)"
                    ), {"name": table.name})
                    if not enabled:
                        conn.execute(text(f'ALTER TABLE "{table.name}" ENABLE ROW LEVEL SECURITY'))
        _initialized = True


def get_db():
    ensure_db_initialized()
    with SessionLocal() as db:
        yield db
