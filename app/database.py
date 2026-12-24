from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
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
    if "users" in inspector.get_table_names():
        ucols = {col["name"] for col in inspector.get_columns("users")}
        if "token_version" not in ucols:
            with eng.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"))
    if "links" in inspector.get_table_names():
        lcols = {col["name"] for col in inspector.get_columns("links")}
        link_alters = {
            "rate_limit_per_link": "ALTER TABLE links ADD COLUMN rate_limit_per_link INTEGER",
            "rate_limit_per_ip_per_link": "ALTER TABLE links ADD COLUMN rate_limit_per_ip_per_link INTEGER",
            "delete_version": "ALTER TABLE links ADD COLUMN delete_version INTEGER NOT NULL DEFAULT 0",
        }
        missing_link_cols = [sql for col, sql in link_alters.items() if col not in lcols]
        if missing_link_cols:
            with eng.begin() as conn:
                for sql in missing_link_cols:
                    conn.execute(text(sql))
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
    if "email_deliveries" in inspector.get_table_names():
        ecols = {col["name"] for col in inspector.get_columns("email_deliveries")}
        alters = {
            "tenant_id": "ALTER TABLE email_deliveries ADD COLUMN tenant_id INTEGER",
            "template": "ALTER TABLE email_deliveries ADD COLUMN template VARCHAR(40) NOT NULL DEFAULT 'email'",
            "priority": "ALTER TABLE email_deliveries ADD COLUMN priority INTEGER NOT NULL DEFAULT 5",
            "attempts": "ALTER TABLE email_deliveries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
            "max_attempts": "ALTER TABLE email_deliveries ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 4",
            "last_smtp_response": "ALTER TABLE email_deliveries ADD COLUMN last_smtp_response VARCHAR(500)",
            "next_retry_at": (
                "ALTER TABLE email_deliveries ADD COLUMN next_retry_at TIMESTAMPTZ"
                if eng.dialect.name == "postgresql"
                else "ALTER TABLE email_deliveries ADD COLUMN next_retry_at TIMESTAMP"
            ),
            "payload_json": "ALTER TABLE email_deliveries ADD COLUMN payload_json TEXT",
        }
        missing = [sql for col, sql in alters.items() if col not in ecols]
        if missing:
            with eng.begin() as conn:
                for sql in missing:
                    conn.execute(text(sql))
        if eng.dialect.name == "postgresql" and "payload_json" in ecols:
            pj_col = next((c for c in inspector.get_columns("email_deliveries") if c["name"] == "payload_json"), None)
            if pj_col is not None and getattr(pj_col.get("type"), "length", None) is not None:
                with eng.begin() as conn:
                    conn.execute(text("ALTER TABLE email_deliveries ALTER COLUMN payload_json TYPE TEXT"))
    if "idempotency_records" in inspector.get_table_names():
        icols = {col["name"]: col for col in inspector.get_columns("idempotency_records")}
        with eng.begin() as conn:
            if "report_id" not in icols:
                if eng.dialect.name == "postgresql":
                    conn.execute(
                        text(
                            "ALTER TABLE idempotency_records "
                            "ADD COLUMN report_id INTEGER REFERENCES reports(id) ON DELETE CASCADE"
                        )
                    )
                else:
                    conn.execute(text("ALTER TABLE idempotency_records ADD COLUMN report_id INTEGER"))
            if eng.dialect.name == "postgresql" and "link_id" in icols and not icols["link_id"].get("nullable", True):
                conn.execute(text("ALTER TABLE idempotency_records ALTER COLUMN link_id DROP NOT NULL"))
    if eng.dialect.name == "postgresql":
        from .rls import ensure_links_rls

        ensure_links_rls(eng)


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


def insert_ignore_stmt(dialect_name: str, model, values, index_elements: list[str]):
    """Build a PostgreSQL or SQLite INSERT ... ON CONFLICT DO NOTHING statement."""
    if dialect_name == "postgresql":
        return pg_insert(model).values(values).on_conflict_do_nothing(index_elements=index_elements)
    if dialect_name == "sqlite":
        return sqlite_insert(model).values(values).on_conflict_do_nothing(index_elements=index_elements)
    raise ValueError(f"Unsupported SQL dialect for idempotent insert: {dialect_name}")
