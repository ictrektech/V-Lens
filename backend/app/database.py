from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

settings = get_settings()

engine = create_async_engine(settings.database_url, echo=settings.debug)

async_session_maker = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


_INVOICE_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("reimbursable_amount", "NUMERIC(12, 2)", "NUMERIC(12, 2)"),
    ("reimbursement_note", "TEXT", "TEXT"),
    ("field_bboxes", "JSON", "JSON"),
    ("demo_fixture_id", "VARCHAR(64)", "VARCHAR(64)"),
    ("user_id", "VARCHAR(100)", "VARCHAR(100)"),
)

_REIMBURSEMENT_SET_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("user_id", "VARCHAR(100)", "VARCHAR(100)"),
)

_OCR_RESULT_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("model_id", "VARCHAR(128)", "VARCHAR(128)"),
    ("routing", "JSON", "JSON"),
)

_INVOICE_HISTORY_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("reverted", "INTEGER NOT NULL DEFAULT 0", "INTEGER DEFAULT 0"),
    ("deleted", "INTEGER NOT NULL DEFAULT 0", "INTEGER DEFAULT 0"),
)

# Rows created before VOS identity existed belong to the standalone tenant.
_LEGACY_TENANT = "local"


def _ensure_invoice_columns_sync(sync_conn) -> None:
    """Idempotently add backward-compatible nullable columns and indexes to existing invoices tables."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        for col_name, pg_type, _sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(f"ALTER TABLE invoices ADD COLUMN IF NOT EXISTS {col_name} {pg_type}")
            )
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoices_demo_fixture_id "
                "ON invoices (demo_fixture_id)"
            )
        )
        sync_conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_invoices_user_id ON invoices (user_id)")
        )
        sync_conn.execute(
            text(f"UPDATE invoices SET user_id = '{_LEGACY_TENANT}' WHERE user_id IS NULL")
        )
    elif dialect == "sqlite":
        rows = sync_conn.execute(text("PRAGMA table_info(invoices)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _INVOICE_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(f"ALTER TABLE invoices ADD COLUMN {col_name} {sqlite_type}")
                )
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_invoices_demo_fixture_id "
                "ON invoices (demo_fixture_id)"
            )
        )
        sync_conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_invoices_user_id ON invoices (user_id)")
        )
        sync_conn.execute(
            text(f"UPDATE invoices SET user_id = '{_LEGACY_TENANT}' WHERE user_id IS NULL")
        )


def _ensure_reimbursement_set_columns_sync(sync_conn) -> None:
    """Idempotently add the tenant column to existing reimbursement_sets tables."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        for col_name, pg_type, _sqlite_type in _REIMBURSEMENT_SET_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(
                    f"ALTER TABLE reimbursement_sets ADD COLUMN IF NOT EXISTS "
                    f"{col_name} {pg_type}"
                )
            )
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_reimbursement_sets_user_id "
                "ON reimbursement_sets (user_id)"
            )
        )
        sync_conn.execute(
            text(
                f"UPDATE reimbursement_sets SET user_id = '{_LEGACY_TENANT}' "
                "WHERE user_id IS NULL"
            )
        )
    elif dialect == "sqlite":
        rows = sync_conn.execute(text("PRAGMA table_info(reimbursement_sets)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _REIMBURSEMENT_SET_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(f"ALTER TABLE reimbursement_sets ADD COLUMN {col_name} {sqlite_type}")
                )
        sync_conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_reimbursement_sets_user_id "
                "ON reimbursement_sets (user_id)"
            )
        )
        sync_conn.execute(
            text(
                f"UPDATE reimbursement_sets SET user_id = '{_LEGACY_TENANT}' "
                "WHERE user_id IS NULL"
            )
        )


def _ensure_ocr_result_columns_sync(sync_conn) -> None:
    """Idempotently add backward-compatible nullable columns to ocr_results."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        for col_name, pg_type, _sqlite_type in _OCR_RESULT_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(f"ALTER TABLE ocr_results ADD COLUMN IF NOT EXISTS {col_name} {pg_type}")
            )
    elif dialect == "sqlite":
        rows = sync_conn.execute(text("PRAGMA table_info(ocr_results)")).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _OCR_RESULT_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(f"ALTER TABLE ocr_results ADD COLUMN {col_name} {sqlite_type}")
                )


def _ensure_invoice_history_columns_sync(sync_conn) -> None:
    """Idempotently add backward-compatible columns to invoice_field_histories."""
    dialect = getattr(getattr(sync_conn, "dialect", None), "name", "")
    if dialect == "postgresql":
        for col_name, pg_type, _sqlite_type in _INVOICE_HISTORY_MIGRATION_COLUMNS:
            sync_conn.execute(
                text(
                    f"ALTER TABLE invoice_field_histories "
                    f"ADD COLUMN IF NOT EXISTS {col_name} {pg_type}"
                )
            )
    elif dialect == "sqlite":
        rows = sync_conn.execute(
            text("PRAGMA table_info(invoice_field_histories)")
        ).fetchall()
        existing = {row[1] for row in rows}
        for col_name, _pg_type, sqlite_type in _INVOICE_HISTORY_MIGRATION_COLUMNS:
            if col_name not in existing:
                sync_conn.execute(
                    text(
                        f"ALTER TABLE invoice_field_histories "
                        f"ADD COLUMN {col_name} {sqlite_type}"
                    )
                )


async def init_db(target_engine=None) -> None:
    """Create missing tables and idempotently migrate new nullable columns."""
    from app.models import invoice as _invoice  # noqa: F401
    from app.models import reimbursement_set as _reimbursement_set  # noqa: F401
    from app.models import reimbursement_template as _reimbursement_template  # noqa: F401

    eng = target_engine or engine
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_invoice_columns_sync)
        await conn.run_sync(_ensure_reimbursement_set_columns_sync)
        await conn.run_sync(_ensure_ocr_result_columns_sync)
        await conn.run_sync(_ensure_invoice_history_columns_sync)


async def get_db():
    async with async_session_maker() as session:
        try:
            yield session
        finally:
            await session.close()
