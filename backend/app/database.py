import os
import logging
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, create_engine, Session, text
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("runway.database")

RAW_DATABASE_URL = os.getenv("DATABASE_URL")
if not RAW_DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is not set. Refusing to start without the Supabase database.")


def normalize_database_url(url: str) -> str:
    # SQLAlchemy 2.1+ maps plain "postgresql://" to the psycopg (v3) driver, which is not installed.
    # Pin the driver explicitly to psycopg2 so the engine always uses psycopg2-binary.
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


DATABASE_URL = normalize_database_url(RAW_DATABASE_URL)

connect_args = {}
if "sqlite" in DATABASE_URL:
    connect_args["check_same_thread"] = False
else:
    # Fail fast instead of hanging when Supavisor/Postgres is unreachable.
    connect_args["connect_timeout"] = 5
    if "sslmode" not in DATABASE_URL and "localhost" not in DATABASE_URL and "127.0.0.1" not in DATABASE_URL:
        connect_args["sslmode"] = "require"

# Supabase transaction pooler (Supavisor, port 6543) already pools connections server-side.
# Holding a client-side QueuePool on top of it keeps idle connections open per worker and can
# exhaust the pooler, so open a fresh connection per checkout and close it on release.
# (pool_pre_ping is not used: with NullPool every checkout is already a brand-new connection.)
engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args=connect_args,
    poolclass=NullPool,
)
logger.warning("Database engine initialised: driver=%s host=%s port=%s pool=NullPool",
               engine.url.drivername, engine.url.host, engine.url.port)


def init_db():
    """Create tables and run one-off column migrations. Call once at startup only, never per request."""
    SQLModel.metadata.create_all(engine)

    if engine.url.drivername.startswith("postgresql"):
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                try:
                    conn.execute(text("ALTER TABLE job_applications ADD COLUMN IF NOT EXISTS user_id UUID;"))
                    conn.execute(text("ALTER TABLE job_applications ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;"))
                    conn.execute(text("ALTER TABLE job_applications ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;"))
                except Exception as col_e:
                    logger.warning("Column alter warning: %s", col_e)

                # Convert status columns from PostgreSQL Enum to VARCHAR for 100% dynamic status support
                try:
                    conn.execute(text("ALTER TABLE job_applications ALTER COLUMN status TYPE VARCHAR USING status::VARCHAR;"))
                except Exception as enum_e1:
                    logger.warning("job_applications status convert warning: %s", enum_e1)

                try:
                    conn.execute(text("ALTER TABLE activity_logs ALTER COLUMN status TYPE VARCHAR USING status::VARCHAR;"))
                except Exception as enum_e2:
                    logger.warning("activity_logs status convert warning: %s", enum_e2)
        except Exception as e:
            logger.warning("Migration warning: %s", e)


def get_session():
    """FastAPI dependency: one session per request, always closed (connection returned/closed) afterwards."""
    session = Session(engine)
    try:
        yield session
    finally:
        # close() also rolls back any uncommitted transaction and releases the connection.
        session.close()
