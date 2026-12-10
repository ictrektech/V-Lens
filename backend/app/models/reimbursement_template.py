"""SQLAlchemy models for reimbursement form templates and generated form exports."""

from datetime import datetime
from sqlalchemy import Boolean, Column, DateTime, Enum as SQLEnum, ForeignKey, Integer, JSON, LargeBinary, String
from sqlalchemy.orm import relationship

from app.database import Base


class ReimbursementTemplate(Base):
    __tablename__ = "reimbursement_templates"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False)
    version = Column(String(100), nullable=True)
    sheet_name = Column(String(200), nullable=False)
    file_data = Column(LargeBinary, nullable=False)
    file_sha256 = Column(String(64), nullable=False)
    file_size = Column(Integer, nullable=False)
    mapping_json = Column(JSON, nullable=True)  # None until confirmed (draft)
    subjects_json = Column(JSON, nullable=True)
    status = Column(SQLEnum("draft", "published", "disabled", name="template_status"), default="draft", nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    user_id = Column(String(100), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class ReimbursementFormExport(Base):
    __tablename__ = "reimbursement_form_exports"

    id = Column(Integer, primary_key=True, index=True)
    set_id = Column(
        Integer,
        ForeignKey("reimbursement_sets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    template_id = Column(Integer, ForeignKey("reimbursement_templates.id"), nullable=False)
    header_json = Column(JSON, nullable=False)
    rows_json = Column(JSON, nullable=False)
    issues_json = Column(JSON, nullable=False)
    file_data = Column(LargeBinary, nullable=False)
    file_sha256 = Column(String(64), nullable=False)
    file_size = Column(Integer, nullable=False)
    row_count = Column(Integer, nullable=False, default=0)
    status = Column(SQLEnum("generated", "deleted", name="form_export_status"), default="generated", nullable=False)
    user_id = Column(String(100), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    template = relationship("ReimbursementTemplate")
    reimbursement_set = relationship("ReimbursementSet")
