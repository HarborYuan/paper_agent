from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlmodel import SQLModel, create_engine, Session
from src.config import settings

SQLITE_BUSY_TIMEOUT = 30   # seconds a connection waits for another writer before "database is locked"


def make_engine(url: str):
    """
    SQLite runs in WAL mode, so a long read (a full-table scan by an endpoint) cannot block a write, and
    writers wait SQLITE_BUSY_TIMEOUT for each other instead of the driver's 5 s.
    """
    if make_url(url).get_backend_name() != "sqlite":
        return create_engine(url)
    eng = create_engine(url, connect_args={"timeout": SQLITE_BUSY_TIMEOUT})
    event.listen(eng, "connect", _enable_wal)
    return eng


def _enable_wal(dbapi_connection, _record) -> None:
    """WAL is stored in the database file: this switches it once and is a no-op afterwards."""
    cur = dbapi_connection.cursor()
    try:
        cur.execute("PRAGMA journal_mode=WAL")
    except dbapi_connection.OperationalError as e:   # file in use or no WAL support: the old mode still works
        print(f"SQLite WAL mode not enabled: {e}")
    finally:
        cur.close()


engine = make_engine(settings.DATABASE_URL)

def get_session():
    with Session(engine) as session:
        yield session

def init_db():
    # Helper to check if DB needs migration
    # Import models to register them with SQLModel.metadata
    import src.models 
    SQLModel.metadata.create_all(engine)
    # Run migrations; delay import to avoid circular import
    from src.migrations import check_and_migrate
    check_and_migrate(dev_commit=settings.DEV_COMMIT)
