from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

engine_kwargs = {"pool_pre_ping": True}
if settings.database_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
else:
    engine_kwargs.update(pool_size=20, max_overflow=30)

engine = create_engine(settings.database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False)


class Base(DeclarativeBase):
    pass


def init_db(target_engine=None) -> None:
    """Create missing tables and ensure incremental click idempotency schema."""
    eng = target_engine or engine
    Base.metadata.create_all(bind=eng)
    inspector = inspect(eng)
    if "clicks" in inspector.get_table_names():
        cols = {col["name"] for col in inspector.get_columns("clicks")}
        if "event_id" not in cols:
            with eng.begin() as conn:
                conn.execute(text("ALTER TABLE clicks ADD COLUMN event_id VARCHAR(64)"))
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_clicks_event_id ON clicks (event_id)"))
        else:
            unique_cols = {
                tuple(uc["column_names"])
                for uc in inspector.get_unique_constraints("clicks")
            }
            unique_idx_cols = {
                tuple(idx["column_names"])
                for idx in inspector.get_indexes("clicks")
                if idx.get("unique")
            }
            if ("event_id",) not in unique_cols and ("event_id",) not in unique_idx_cols:
                with eng.begin() as conn:
                    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_clicks_event_id ON clicks (event_id)"))
    if "reports" in inspector.get_table_names():
        rcols = {col["name"] for col in inspector.get_columns("reports")}
        if "attempts" not in rcols:
            with eng.begin() as conn:
                conn.execute(text("ALTER TABLE reports ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def paginate(query, page: int, page_size: int) -> tuple[list, int, int]:
    total = query.order_by(None).count()
    pages = (total + page_size - 1) // page_size
    if total == 0 or (page - 1) * page_size >= total:
        return [], total, pages
    items = query.offset((page - 1) * page_size).limit(page_size).all()
    return items, total, pages
