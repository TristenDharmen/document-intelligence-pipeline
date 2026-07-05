"""add raw_import_data and processing_logs tables

Revision ID: 69537960f67a
Revises: be135748aeac
Create Date: 2026-05-29 08:52:31.914376

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = '69537960f67a'
down_revision: Union[str, None] = 'be135748aeac'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── raw_import_data table ──
    op.create_table(
        'raw_import_data',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('file_id', sa.UUID(), nullable=False),
        sa.Column('content_type', sa.String(length=32), nullable=False),
        sa.Column('row_index', sa.Integer(), nullable=False),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('extracted_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['file_id'], ['uploader.files.file_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='uploader',
    )
    op.create_index('ix_raw_import_file', 'raw_import_data', ['file_id'],
                    unique=False, schema='uploader')
    op.create_index('ix_raw_import_content_type', 'raw_import_data', ['content_type'],
                    unique=False, schema='uploader')

    # ── processing_logs table ──
    op.create_table(
        'processing_logs',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('file_id', sa.UUID(), nullable=False),
        sa.Column('stage', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('message', sa.Text(), nullable=True),
        sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['file_id'], ['uploader.files.file_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        schema='uploader',
    )
    op.create_index('ix_proc_logs_file_created', 'processing_logs',
                    ['file_id', 'created_at'], unique=False, schema='uploader')


def downgrade() -> None:
    op.drop_index('ix_proc_logs_file_created', table_name='processing_logs', schema='uploader')
    op.drop_table('processing_logs', schema='uploader')
    op.drop_index('ix_raw_import_content_type', table_name='raw_import_data', schema='uploader')
    op.drop_index('ix_raw_import_file', table_name='raw_import_data', schema='uploader')
    op.drop_table('raw_import_data', schema='uploader')
