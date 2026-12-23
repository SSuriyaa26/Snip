from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

engine_kwargs = {"pool_pre_ping": True}
if not settings.database_url.startswith("sqlite"):
    engine_kwargs.update(pool_size=20, max_overflow=30)

engine = create_engine(settings.database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False)


class Base(DeclarativeBase):
    pass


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
