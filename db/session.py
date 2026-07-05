"""
SQLAlchemy engine and session setup.

We use connect_args to set search_path AT CONNECT TIME, AND set the
default schema on the MetaData so all models share 'uploader'.
This eliminates schema-resolution problems with foreign keys.
"""
import os
from sqlalchemy import create_engine, MetaData
from sqlalchemy.orm import sessionmaker, declarative_base

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set. Check your .env file.")

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    connect_args={"options": "-c search_path=uploader,public"},
)

# Default schema for ALL models — no per-model schema setting needed.
metadata = MetaData(schema="uploader")
Base = declarative_base(metadata=metadata)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()