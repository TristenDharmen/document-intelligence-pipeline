"""
Database models — Stages 1 through 5.

All tables live in the `uploader` schema (set via MetaData in session.py).

Stage 1+2: File
Stage 3:   RawImportData, ProcessingLog
Stage 4:   Regulation, RegulationParagraph, RegulationTable
Stage 5:   Document, DocumentSection, DocumentTable (universal — any PDF)
"""
import uuid
from datetime import datetime
from sqlalchemy import (
    Column, String, BigInteger, Integer, Text, DateTime, Date, Index,
    UniqueConstraint, ForeignKey,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB

from db.session import Base


# ───────────────────────────────────────────────────────────────────────────
# Stage 1 + 2: File (raw uploads)
# ───────────────────────────────────────────────────────────────────────────
class File(Base):
    __tablename__ = "files"

    file_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    filename = Column(String(512), nullable=False)
    file_type = Column(String(16), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    checksum_sha256 = Column(String(64), nullable=False)
    s3_bucket = Column(String(255), nullable=False)
    s3_key = Column(String(1024), nullable=False)
    status = Column(String(32), nullable=False, default="uploaded")
    pdf_subtype = Column(String(16), nullable=True)
    page_count = Column(BigInteger, nullable=True)
    source_url = Column(Text, nullable=True)
    uploaded_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    processed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_files_status", "status"),
        Index("ix_files_uploaded_at", "uploaded_at"),
        UniqueConstraint("checksum_sha256", name="uq_files_checksum"),
    )

    def to_dict(self) -> dict:
        return {
            "file_id": str(self.file_id),
            "filename": self.filename,
            "file_type": self.file_type,
            "size_bytes": self.size_bytes,
            "checksum_sha256": self.checksum_sha256,
            "s3_bucket": self.s3_bucket,
            "s3_key": self.s3_key,
            "s3_uri": f"s3://{self.s3_bucket}/{self.s3_key}",
            "status": self.status,
            "pdf_subtype": self.pdf_subtype,
            "page_count": self.page_count,
            "source_url": self.source_url,
            "uploaded_at": self.uploaded_at.isoformat() if self.uploaded_at else None,
            "processed_at": self.processed_at.isoformat() if self.processed_at else None,
            "error_message": self.error_message,
        }


# ───────────────────────────────────────────────────────────────────────────
# Stage 3: raw extraction output
# ───────────────────────────────────────────────────────────────────────────
class RawImportData(Base):
    __tablename__ = "raw_import_data"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    content_type = Column(String(32), nullable=False)
    row_index = Column(Integer, nullable=False)
    payload = Column(JSONB, nullable=False)
    extracted_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_raw_import_file", "file_id"),
        Index("ix_raw_import_content_type", "content_type"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "file_id": str(self.file_id),
            "content_type": self.content_type,
            "row_index": self.row_index,
            "payload": self.payload,
            "extracted_at": self.extracted_at.isoformat() if self.extracted_at else None,
        }


class ProcessingLog(Base):
    __tablename__ = "processing_logs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    stage = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False)
    message = Column(Text, nullable=True)
    details = Column(JSONB, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_proc_logs_file_created", "file_id", "created_at"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "file_id": str(self.file_id),
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "details": self.details,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ───────────────────────────────────────────────────────────────────────────
# Stage 4: CFR-specific regulatory tables
# ───────────────────────────────────────────────────────────────────────────
class Regulation(Base):
    __tablename__ = "regulations"

    regulation_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    cfr_title = Column(String(16), nullable=True)
    cfr_part = Column(String(16), nullable=True)
    section_number = Column(String(64), nullable=True)
    section_title = Column(Text, nullable=True)
    agency = Column(String(255), nullable=True)
    chapter = Column(Text, nullable=True)
    subtitle = Column(Text, nullable=True)
    effective_date = Column(Date, nullable=True)
    source_url = Column(Text, nullable=True)
    total_pages = Column(Integer, nullable=True)
    total_paragraphs = Column(Integer, default=0)
    total_tables = Column(Integer, default=0)
    mapping_confidence = Column(String(16), nullable=True)
    mapping_notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("file_id", name="uq_regulations_file"),
        Index("ix_regulations_file_id", "file_id"),
        Index("ix_regulations_section", "section_number"),
        Index("ix_regulations_agency", "agency"),
    )

    def to_dict(self) -> dict:
        return {
            "regulation_id": str(self.regulation_id),
            "file_id": str(self.file_id),
            "cfr_title": self.cfr_title,
            "cfr_part": self.cfr_part,
            "section_number": self.section_number,
            "section_title": self.section_title,
            "agency": self.agency,
            "chapter": self.chapter,
            "subtitle": self.subtitle,
            "effective_date": self.effective_date.isoformat() if self.effective_date else None,
            "source_url": self.source_url,
            "total_pages": self.total_pages,
            "total_paragraphs": self.total_paragraphs,
            "total_tables": self.total_tables,
            "mapping_confidence": self.mapping_confidence,
            "mapping_notes": self.mapping_notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class RegulationParagraph(Base):
    __tablename__ = "regulation_paragraphs"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    regulation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.regulations.regulation_id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    paragraph_id = Column(String(128), nullable=False)
    text = Column(Text, nullable=False)
    page = Column(Integer, nullable=True)
    char_count = Column(Integer, nullable=True)
    depth = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_paragraphs_regulation", "regulation_id"),
        Index("ix_paragraphs_file", "file_id"),
        Index("ix_paragraphs_paragraph", "paragraph_id"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "regulation_id": str(self.regulation_id),
            "file_id": str(self.file_id),
            "paragraph_id": self.paragraph_id,
            "text": self.text,
            "page": self.page,
            "char_count": self.char_count,
            "depth": self.depth,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class RegulationTable(Base):
    __tablename__ = "regulation_tables"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    regulation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.regulations.regulation_id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    table_index = Column(Integer, nullable=False)
    headers = Column(JSONB, nullable=False)
    rows = Column(JSONB, nullable=False)
    page = Column(Integer, nullable=True)
    row_count = Column(Integer, nullable=True)
    table_label = Column(Text, nullable=True)
    caption = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_reg_tables_regulation", "regulation_id"),
        Index("ix_reg_tables_file", "file_id"),
        Index("ix_reg_tables_page", "page"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "regulation_id": str(self.regulation_id),
            "file_id": str(self.file_id),
            "table_index": self.table_index,
            "headers": self.headers,
            "rows": self.rows,
            "page": self.page,
            "row_count": self.row_count,
            "table_label": self.table_label,
            "caption": self.caption,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


# ───────────────────────────────────────────────────────────────────────────
# Stage 5: Universal documents (ANY PDF — regulation, invoice, paper, etc.)
# ───────────────────────────────────────────────────────────────────────────
class Document(Base):
    __tablename__ = "documents"

    document_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )

    doc_type = Column(String(32), nullable=False)
    doc_type_reasons = Column(JSONB, nullable=True)

    title = Column(Text, nullable=True)
    document_date = Column(Date, nullable=True)
    main_entity = Column(Text, nullable=True)
    language = Column(String(8), default="en")

    total_pages = Column(Integer, nullable=True)
    total_sections = Column(Integer, default=0)
    total_tables = Column(Integer, default=0)

    confidence = Column(String(16), nullable=True)
    notes = Column(JSONB, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("file_id", name="uq_documents_file"),
        Index("ix_documents_file_id", "file_id"),
        Index("ix_documents_doc_type", "doc_type"),
        Index("ix_documents_date", "document_date"),
        Index("ix_documents_main_ent", "main_entity"),
    )

    def to_dict(self) -> dict:
        return {
            "document_id": str(self.document_id),
            "file_id": str(self.file_id),
            "doc_type": self.doc_type,
            "doc_type_reasons": self.doc_type_reasons,
            "title": self.title,
            "document_date": self.document_date.isoformat() if self.document_date else None,
            "main_entity": self.main_entity,
            "language": self.language,
            "total_pages": self.total_pages,
            "total_sections": self.total_sections,
            "total_tables": self.total_tables,
            "confidence": self.confidence,
            "notes": self.notes,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class DocumentSection(Base):
    __tablename__ = "document_sections"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    document_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    section_id = Column(String(255), nullable=False)
    text = Column(Text, nullable=False)
    page = Column(Integer, nullable=True)
    char_count = Column(Integer, nullable=True)
    depth = Column(Integer, default=1)
    section_type = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_doc_sections_document", "document_id"),
        Index("ix_doc_sections_file", "file_id"),
        Index("ix_doc_sections_section", "section_id"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "document_id": str(self.document_id),
            "file_id": str(self.file_id),
            "section_id": self.section_id,
            "text": self.text,
            "page": self.page,
            "char_count": self.char_count,
            "depth": self.depth,
            "section_type": self.section_type,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class DocumentTable(Base):
    __tablename__ = "document_tables"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    document_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.documents.document_id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id = Column(
        UUID(as_uuid=True),
        ForeignKey("uploader.files.file_id", ondelete="CASCADE"),
        nullable=False,
    )
    table_index = Column(Integer, nullable=False)
    headers = Column(JSONB, nullable=False)
    rows = Column(JSONB, nullable=False)
    page = Column(Integer, nullable=True)
    row_count = Column(Integer, nullable=True)
    table_label = Column(Text, nullable=True)
    caption = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("ix_doc_tables_document", "document_id"),
        Index("ix_doc_tables_file", "file_id"),
        Index("ix_doc_tables_page", "page"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "document_id": str(self.document_id),
            "file_id": str(self.file_id),
            "table_index": self.table_index,
            "headers": self.headers,
            "rows": self.rows,
            "page": self.page,
            "row_count": self.row_count,
            "table_label": self.table_label,
            "caption": self.caption,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
