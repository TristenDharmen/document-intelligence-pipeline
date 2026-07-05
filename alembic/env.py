"""
Alembic environment — runs every time you call `alembic ...`.

We pull DATABASE_URL from .env so alembic uses the same DB as the app.
The include_object filter restricts Alembic to managing only the
'uploader' schema, protecting tables in 'public', 'complidata', etc.
"""
import os
import sys
import sqlalchemy as sa
from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from sqlalchemy import engine_from_config, pool
from alembic import context
from dotenv import load_dotenv

# Load .env so DATABASE_URL is available
load_dotenv()

# Make the project root importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db.session import Base
from db import models  # noqa: F401 — registers the models with Base

config = context.config

# Inject the DATABASE_URL from .env into Alembic's config
config.set_main_option("sqlalchemy.url", os.getenv("DATABASE_URL"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def include_object(object, name, type_, reflected, compare_to):
    """
    Filter that tells Alembic to only manage objects in the 'uploader' schema.

    - For tables: only manage tables in 'uploader' schema.
      But REFLECTED tables (those that already exist in DB) in 'uploader'
      must be visible so foreign keys can resolve to them.
    - For other objects: only those whose parent table is in 'uploader'.

    This protects existing tables in 'public', 'complidata', etc.
    """
    if type_ == "table":
        # If this is a reflected (existing) table in uploader schema,
        # let Alembic see it — needed for FK resolution.
        if reflected and object.schema == "uploader":
            return True
        # Tables we want to manage (from our Python models)
        return object.schema == "uploader"
    if type_ in ("index", "unique_constraint", "foreign_key_constraint", "column"):
        if hasattr(object, "table") and object.table is not None:
            return object.table.schema == "uploader"
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=os.getenv("DATABASE_URL"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema="uploader",
        include_schemas=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        # Set Postgres search_path so 'uploader' schema is resolved naturally.
        # This helps Alembic find tables when resolving foreign keys.
        connection.execute(sa.text("SET search_path TO uploader, public"))
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema="uploader",
            include_schemas=True,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()