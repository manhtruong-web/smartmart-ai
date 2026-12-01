"""Kết nối SQL Server bằng SQLAlchemy với fallback SQLite khi môi trường không có DB."""

from __future__ import annotations

import csv
import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Generator
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from .config import settings
from .performance import performance_metrics

logger = logging.getLogger(__name__)

_DATABASE_HEALTH_LOCK = threading.Lock()
_DATABASE_HEALTH = {
    "status": "unknown",
    "using_fallback": False,
    "last_error": None,
}


def _normalize_vietnamese(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    without_marks = "".join(
        character
        for character in decomposed
        if unicodedata.category(character) != "Mn"
    )
    return without_marks.replace("đ", "d")


def _sqlite_like(pattern: str | None, value: str | None) -> int:
    if pattern is None or value is None:
        return 0

    normalized_pattern = _normalize_vietnamese(pattern)
    normalized_value = _normalize_vietnamese(value)
    regex_parts = []
    for character in normalized_pattern:
        if character == "%":
            regex_parts.append(".*")
        elif character == "_":
            regex_parts.append(".")
        else:
            regex_parts.append(re.escape(character))
    return int(re.fullmatch("".join(regex_parts), normalized_value, re.DOTALL) is not None)


def _normalize_sqlite_statement(statement: str) -> str:
    """Chuyển SQL Server syntax thành SQLite-compatible khi chạy offline."""
    normalized = statement.strip()
    normalized = re.sub(r"(?is)\bdbo\.\b", "", normalized)
    normalized = re.sub(r"(?is)\s+WITH\s*\(\s*(?:UPDLOCK|ROWLOCK|NOLOCK)(?:\s*,\s*(?:UPDLOCK|ROWLOCK|NOLOCK))*\s*\)", "", normalized)
    normalized = re.sub(r"(?is)\bTOP\s+\(\s*(\d+)\s*\)", r"TOP \1", normalized)
    normalized = re.sub(r"(?is)\bCOLLATE\s+Vietnamese_CI_AI\b", "", normalized)
    normalized = re.sub(r"(?is)\bSYSDATETIME\s*\(\s*\)", "CURRENT_TIMESTAMP", normalized)
    normalized = re.sub(r"(?is)\bN\s*'((?:''|[^'])*)'", r"'\1'", normalized)

    top_match = re.search(
        r"(?is)\bSELECT\s+(DISTINCT\s+)?TOP\s*(?:\(\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)|\s*(\d+))(?=\s|,|$)",
        normalized,
    )
    if top_match:
        distinct = top_match.group(1) or ""
        limit_value = top_match.group(2) or top_match.group(3)
        if limit_value:
            normalized = re.sub(
                r"(?is)\bSELECT\s+(DISTINCT\s+)?TOP\s*(?:\(\s*:\s*[A-Za-z_][A-Za-z0-9_]*\s*\)|\s*\d+)(?=\s|,|$)",
                "SELECT" + (" " + distinct.strip() if distinct else ""),
                normalized,
                count=1,
            )
            limit_sql = limit_value if limit_value.startswith(":") else (":" + limit_value if limit_value.isidentifier() else limit_value)
            normalized = f"{normalized} LIMIT {limit_sql}"

    return normalized


class SQLiteCompatSession(Session):
    def execute(self, statement: Any, params: Any = None, *args: Any, **kwargs: Any):
        if isinstance(statement, str):
            statement = text(statement)
        if hasattr(statement, "text") and self.get_bind().dialect.name == "sqlite":
            sql_text = str(statement)
            rewritten = _normalize_sqlite_statement(sql_text)
            if rewritten != sql_text:
                statement = text(rewritten)
        return super().execute(statement, params, *args, **kwargs)


def _load_fallback_catalog(engine: Any) -> None:
    csv_path = Path(__file__).resolve().parents[1] / "knowledge" / "products_knowledge.csv"
    if not csv_path.exists():
        return

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)

    category_names: list[str] = []
    category_map: dict[str, int] = {}
    for row in rows:
        category_name = (row.get("danh_muc") or "").strip()
        if category_name and category_name not in category_map:
            category_map[category_name] = len(category_map) + 1
            category_names.append(category_name)

    with engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS SanPhamAnh"))
        connection.execute(text("DROP TABLE IF EXISTS SanPham"))
        connection.execute(text("DROP TABLE IF EXISTS DanhMuc"))
        connection.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS AI_Conversation (
                    ConversationId TEXT PRIMARY KEY,
                    SessionKey TEXT,
                    Title TEXT,
                    Status TEXT NOT NULL DEFAULT 'active',
                    MetadataJson TEXT NOT NULL DEFAULT '{}',
                    StartedAt TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    LastMessageAt TEXT
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS AI_ChatMessage (
                    MessageId INTEGER PRIMARY KEY AUTOINCREMENT,
                    ConversationId TEXT NOT NULL,
                    Role TEXT NOT NULL,
                    Content TEXT,
                    ToolResultJson TEXT,
                    ModelName TEXT,
                    CreatedAt TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )

        conversation_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(AI_Conversation)"
            ).all()
        }
        if "SessionKey" not in conversation_columns:
            connection.exec_driver_sql(
                "ALTER TABLE AI_Conversation ADD COLUMN SessionKey TEXT"
            )
        if "StartedAt" not in conversation_columns:
            connection.exec_driver_sql(
                "ALTER TABLE AI_Conversation ADD COLUMN StartedAt TEXT"
            )
            if "CreatedAt" in conversation_columns:
                connection.exec_driver_sql(
                    "UPDATE AI_Conversation SET StartedAt = CreatedAt "
                    "WHERE StartedAt IS NULL"
                )
            else:
                connection.exec_driver_sql(
                    "UPDATE AI_Conversation SET StartedAt = CURRENT_TIMESTAMP "
                    "WHERE StartedAt IS NULL"
                )
        connection.exec_driver_sql("""
            CREATE INDEX IF NOT EXISTS IX_AI_ChatMessage_Conversation_Created
            ON AI_ChatMessage(ConversationId, CreatedAt, MessageId)
        """)
        connection.execute(
            text(
                """
                CREATE TABLE DanhMuc (
                    MaDM INTEGER PRIMARY KEY,
                    TenDM TEXT NOT NULL,
                    MoTa TEXT,
                    TrangThai INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE SanPham (
                    MaSP INTEGER PRIMARY KEY,
                    MaDM INTEGER NOT NULL,
                    TenSP TEXT NOT NULL,
                    MoTa TEXT,
                    ThuongHieu TEXT,
                    Anh TEXT,
                    DonViTinh TEXT,
                    GiaBan REAL,
                    SoLuongTon INTEGER,
                    HanSuDung TEXT,
                    TrangThai INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE SanPhamAnh (
                    MaSP INTEGER NOT NULL,
                    DuongDanAnhDataset TEXT,
                    NhanDataset TEXT,
                    LaAnhDaiDien INTEGER DEFAULT 0,
                    TapDuLieu TEXT,
                    PRIMARY KEY (MaSP, DuongDanAnhDataset)
                )
                """
            )
        )
        if category_names:
            connection.execute(
                text(
                    "INSERT INTO DanhMuc (MaDM, TenDM, MoTa, TrangThai) VALUES (:MaDM, :TenDM, :MoTa, 1)"
                ),
                [
                    {"MaDM": category_map[name], "TenDM": name, "MoTa": name}
                    for name in category_names
                ],
            )

        product_rows = []
        for row in rows:
            product_id = int(row["ma_san_pham"])
            category_name = (row.get("danh_muc") or "").strip()
            if not category_name:
                continue
            product_rows.append(
                {
                    "MaSP": product_id,
                    "MaDM": category_map[category_name],
                    "TenSP": row.get("ten_san_pham") or "",
                    "MoTa": row.get("mo_ta") or "",
                    "ThuongHieu": row.get("thuong_hieu") or "",
                    "Anh": row.get("hinh_anh") or "",
                    "DonViTinh": row.get("don_vi_tinh") or "",
                    "GiaBan": float(row.get("gia_ban") or 0),
                    "SoLuongTon": int(row.get("so_luong_ton_kho") or 0),
                    "HanSuDung": row.get("han_su_dung") or "",
                    "TrangThai": 1,
                }
            )

        if product_rows:
            connection.execute(
                text(
                    """
                    INSERT INTO SanPham (
                        MaSP, MaDM, TenSP, MoTa, ThuongHieu, Anh,
                        DonViTinh, GiaBan, SoLuongTon, HanSuDung, TrangThai
                    ) VALUES (
                        :MaSP, :MaDM, :TenSP, :MoTa, :ThuongHieu, :Anh,
                        :DonViTinh, :GiaBan, :SoLuongTon, :HanSuDung, :TrangThai
                    )
                    """
                ),
                product_rows,
            )

        image_rows = []
        for row in rows:
            product_id = int(row["ma_san_pham"])
            image_path = (row.get("hinh_anh") or "").strip()
            if image_path:
                image_rows.append(
                    {
                        "MaSP": product_id,
                        "DuongDanAnhDataset": image_path,
                        "NhanDataset": row.get("ten_san_pham") or "",
                        "LaAnhDaiDien": 1,
                        "TapDuLieu": "dataset",
                    }
                )
        if image_rows:
            connection.execute(
                text(
                    """
                    INSERT INTO SanPhamAnh (
                        MaSP, DuongDanAnhDataset, NhanDataset, LaAnhDaiDien, TapDuLieu
                    ) VALUES (
                        :MaSP, :DuongDanAnhDataset, :NhanDataset, :LaAnhDaiDien, :TapDuLieu
                    )
                    """
                ),
                image_rows,
            )


def _database_error_detail(exc: Exception) -> str:
    original = getattr(exc, "orig", exc)
    args = getattr(original, "args", ())
    sqlstate = str(args[0]) if args and re.fullmatch(r"[0-9A-Z]{5}", str(args[0])) else None
    detail = " ".join(str(original).split())
    try:
        configured = make_url(settings.database_url)
        if configured.password:
            detail = detail.replace(configured.password, "***")
        if configured.username:
            detail = re.sub(
                rf"(?i)(login failed for user\s+['\"]?){re.escape(configured.username)}(['\"]?)",
                r"\1***\2",
                detail,
            )
    except Exception:
        pass
    detail = re.sub(r"(?i)\b(UID|USER ID)\s*=\s*[^;\s]+", r"\1=***", detail)
    detail = re.sub(r"(?i)\b(PWD|PASSWORD)\s*=\s*[^;\s]+", r"\1=***", detail)
    detail = re.sub(r"(?i)(://[^:/\s]+:)[^@\s/]+@", r"\1***@", detail)
    prefix = f"SQLSTATE {sqlstate}; " if sqlstate else ""
    return f"{type(exc).__name__}; {prefix}{detail[:800]}"


def _get_engine() -> Any:
    configured_url = settings.database_url.strip() if settings.database_url else ""
    fallback_allowed = settings.debug and settings.database_allow_sqlite_fallback
    if configured_url:
        engine = None
        try:
            engine_options: dict[str, Any] = {
                "pool_pre_ping": True,
                "pool_size": settings.database_pool_size,
                "max_overflow": settings.database_max_overflow,
                "pool_timeout": settings.database_pool_timeout_seconds,
                "pool_recycle": settings.database_pool_recycle_seconds,
            }
            if make_url(configured_url).drivername == "mssql+pyodbc":
                engine_options["connect_args"] = {
                    "timeout": settings.database_connect_timeout_seconds,
                }
            engine = create_engine(configured_url, **engine_options)
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            with _DATABASE_HEALTH_LOCK:
                _DATABASE_HEALTH.update(
                    status="connected",
                    using_fallback=False,
                    last_error=None,
                )
            return engine
        except Exception as exc:  # pragma: no cover - fallback path exercised when SQL Server is absent.
            if engine is not None:
                engine.dispose()
            error_detail = _database_error_detail(exc)
            with _DATABASE_HEALTH_LOCK:
                _DATABASE_HEALTH.update(
                    status="disconnected",
                    using_fallback=fallback_allowed,
                    last_error=error_detail,
                )
            if not fallback_allowed:
                logger.error("Configured SQL database connection failed: %s", error_detail)
                raise RuntimeError(
                    "Configured SQL database connection failed: "
                    f"{error_detail}. SQLite fallback is disabled; enable it only for "
                    "explicit local development with DEBUG=true and "
                    "DATABASE_ALLOW_SQLITE_FALLBACK=true."
                ) from exc
            logger.warning(
                "Configured database connection failed (%s); explicit development SQLite fallback is enabled.",
                error_detail,
            )
    else:
        with _DATABASE_HEALTH_LOCK:
            _DATABASE_HEALTH.update(
                status="not_configured",
                using_fallback=fallback_allowed,
                last_error="DATABASE_URL is not configured.",
            )
        if not fallback_allowed:
            raise RuntimeError(
                "DATABASE_URL is not configured; refusing to start with SQLite. "
                "Configure SQL Server or explicitly enable SQLite for local "
                "development with DEBUG=true and "
                "DATABASE_ALLOW_SQLITE_FALLBACK=true."
            )

    fallback_db_path = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "smartmart-fallback.sqlite3"
    )
    fallback_db_path.parent.mkdir(parents=True, exist_ok=True)
    fallback_engine = create_engine(
        f"sqlite:///{fallback_db_path}",
        connect_args={"check_same_thread": False},
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout=settings.database_pool_timeout_seconds,
        pool_recycle=settings.database_pool_recycle_seconds,
    )
    @event.listens_for(fallback_engine, "connect")
    def register_vietnamese_like(dbapi_connection: Any, _: Any) -> None:
        dbapi_connection.execute("PRAGMA journal_mode=WAL")
        dbapi_connection.execute("PRAGMA busy_timeout=5000")
        dbapi_connection.create_function("like", 2, _sqlite_like)

    _load_fallback_catalog(fallback_engine)
    return fallback_engine


if os.getenv("SMARTMART_TEST") == "1":
    # In‑memory SQLite for tests/dev
    engine = create_engine("sqlite:///:memory:", future=True)
else:
    engine = _get_engine()


def database_health_snapshot() -> dict[str, Any]:
    with _DATABASE_HEALTH_LOCK:
        snapshot = dict(_DATABASE_HEALTH)
    snapshot["backend"] = engine.url.get_backend_name()
    return snapshot


@event.listens_for(engine, "before_cursor_execute")
def start_query_timer(
    connection: Any,
    *_: Any,
) -> None:
    starts = connection.info.setdefault("_smartmart_query_starts", [])
    starts.append(time.perf_counter())


@event.listens_for(engine, "after_cursor_execute")
def finish_query_timer(
    connection: Any,
    *_: Any,
) -> None:
    starts = connection.info.get("_smartmart_query_starts")
    if starts:
        performance_metrics.record(
            "database.query",
            (time.perf_counter() - starts.pop()) * 1000,
        )
        if not _DATABASE_HEALTH["using_fallback"]:
            with _DATABASE_HEALTH_LOCK:
                _DATABASE_HEALTH["status"] = "connected"
                _DATABASE_HEALTH["last_error"] = None


if engine.url.get_backend_name() != "sqlite":
    @event.listens_for(engine, "handle_error")
    def mark_database_disconnected(exception_context: Any) -> None:
        original_exception = exception_context.original_exception
        with _DATABASE_HEALTH_LOCK:
            _DATABASE_HEALTH["status"] = "disconnected"
            _DATABASE_HEALTH["last_error"] = type(original_exception).__name__


if engine is not None and engine.url.get_backend_name() != "sqlite":
    @event.listens_for(engine, "before_cursor_execute")
    def set_query_timeout(*event_args: Any) -> None:
        cursor = event_args[1]
        if hasattr(cursor, "timeout"):
            cursor.timeout = settings.database_query_timeout_seconds


SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    class_=SQLiteCompatSession,
)


def get_db() -> Generator[Session, None, None]:
    """Cấp một phiên DB cho request và đóng phiên sau khi hoàn tất."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
