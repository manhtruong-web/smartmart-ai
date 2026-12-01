from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.app.database import (
    SQLiteCompatSession,
    SessionLocal,
    _DATABASE_HEALTH,
    _DATABASE_HEALTH_LOCK,
    _get_engine,
    _load_fallback_catalog,
    _normalize_sqlite_statement,
    engine,
)


class DatabaseStartupPolicyTests(unittest.TestCase):
    def test_production_database_failure_does_not_fall_back_or_expose_credentials(self) -> None:
        original_health = dict(_DATABASE_HEALTH)
        unavailable_engine = Mock()
        unavailable_engine.connect.side_effect = OSError(
            "SQLSTATE 08001; UID=smartmart-user; PWD=never-log-this; TCP refused"
        )
        try:
            with (
                patch("backend.app.database.settings.database_url", "mssql+pyodbc://smartmart-user:never-log-this@sql-host/SmartMartAI?driver=ODBC+Driver+17+for+SQL+Server"),
                patch("backend.app.database.settings.debug", False),
                patch("backend.app.database.settings.database_allow_sqlite_fallback", True),
                patch("backend.app.database.create_engine", return_value=unavailable_engine) as create_engine_mock,
            ):
                with self.assertRaisesRegex(RuntimeError, "SQLSTATE 08001") as error:
                    _get_engine()

            self.assertEqual(create_engine_mock.call_count, 1)
            self.assertTrue(unavailable_engine.dispose.called)
            self.assertNotIn("never-log-this", str(error.exception))
            self.assertNotIn("smartmart-user", str(error.exception))
        finally:
            with _DATABASE_HEALTH_LOCK:
                _DATABASE_HEALTH.clear()
                _DATABASE_HEALTH.update(original_health)

    def test_production_without_database_url_fails_instead_of_starting_sqlite(self) -> None:
        original_health = dict(_DATABASE_HEALTH)
        try:
            with (
                patch("backend.app.database.settings.database_url", ""),
                patch("backend.app.database.settings.debug", False),
                patch("backend.app.database.settings.database_allow_sqlite_fallback", True),
                patch("backend.app.database.create_engine") as create_engine_mock,
            ):
                with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is not configured"):
                    _get_engine()

            create_engine_mock.assert_not_called()
        finally:
            with _DATABASE_HEALTH_LOCK:
                _DATABASE_HEALTH.clear()
                _DATABASE_HEALTH.update(original_health)


class SQLiteCompatibilityTests(unittest.TestCase):
    def test_fallback_catalog_refresh_keeps_saved_conversations(self) -> None:
        fallback = create_engine("sqlite:///:memory:")
        _load_fallback_catalog(fallback)
        with fallback.begin() as connection:
            connection.execute(
                text("""
                    INSERT INTO AI_Conversation
                        (ConversationId, SessionKey, Title)
                    VALUES ('chat-1', 'browser-1', 'Saved chat')
                """)
            )
            connection.execute(
                text("""
                    INSERT INTO AI_ChatMessage
                        (ConversationId, Role, Content, ToolResultJson)
                    VALUES ('chat-1', 'assistant', 'Long answer', '{"recipes":[1]}')
                """)
            )

        _load_fallback_catalog(fallback)

        with fallback.connect() as connection:
            conversation = connection.execute(
                text("SELECT SessionKey, Title FROM AI_Conversation WHERE ConversationId='chat-1'")
            ).one()
            message = connection.execute(
                text("SELECT Content, ToolResultJson FROM AI_ChatMessage WHERE ConversationId='chat-1'")
            ).one()
        self.assertEqual(tuple(conversation), ("browser-1", "Saved chat"))
        self.assertEqual(tuple(message), ("Long answer", '{"recipes":[1]}'))
        fallback.dispose()

    def test_only_rewrites_sql_for_sqlite_sessions(self) -> None:
        class DialectSession(SQLiteCompatSession):
            def __init__(self, dialect_name: str) -> None:
                super().__init__()
                self.dialect_name = dialect_name

            def get_bind(self, *args, **kwargs):
                return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect_name))

        statement = "SELECT TOP 5 MaSP FROM dbo.SanPham"
        expected = {
            "sqlite": "SELECT MaSP FROM SanPham LIMIT 5",
            "mssql": statement,
        }

        for dialect_name, expected_statement in expected.items():
            with self.subTest(dialect=dialect_name):
                session = DialectSession(dialect_name)
                with patch.object(Session, "execute", autospec=True) as execute:
                    session.execute(statement)

                passed_statement = execute.call_args.args[1]
                self.assertEqual(str(passed_statement), expected_statement)

    def test_rewrites_top_and_unicode_literals(self) -> None:
        statement = """
            SELECT TOP (:limit) Role
            FROM dbo.AI_ChatMessage
            WHERE Role IN (N'user', N'assistant')
            ORDER BY CreatedAt DESC
        """

        rewritten = _normalize_sqlite_statement(statement)

        self.assertIn("SELECT Role", rewritten)
        self.assertIn("FROM AI_ChatMessage", rewritten)
        self.assertIn("Role IN ('user', 'assistant')", rewritten)
        self.assertTrue(rewritten.endswith("LIMIT :limit"))

    def test_rewrites_sql_server_timestamp_and_escaped_unicode_literal(self) -> None:
        rewritten = _normalize_sqlite_statement(
            "UPDATE dbo.AI_Conversation SET LastMessageAt = SYSDATETIME() "
            "WHERE Title = N'Bob''s list'"
        )

        self.assertIn("UPDATE AI_Conversation", rewritten)
        self.assertIn("LastMessageAt = CURRENT_TIMESTAMP", rewritten)
        self.assertIn("Title = 'Bob''s list'", rewritten)

    def test_sqlite_fallback_supports_concurrent_sessions(self) -> None:
        if engine.url.get_backend_name() != "sqlite":
            self.skipTest("This concurrency regression applies to the SQLite fallback.")

        from sqlalchemy.orm import sessionmaker
        from backend.app.database import SQLiteCompatSession, _load_fallback_catalog

        # Use a file-based SQLite DB (not :memory:) so it can be shared across threads.
        import tempfile, os as _os
        db_file = tempfile.mktemp(suffix=".db")
        try:
            shared_engine = create_engine(
                f"sqlite:///{db_file}",
                connect_args={"check_same_thread": False},
            )
            _load_fallback_catalog(shared_engine)
            RealSession = sessionmaker(bind=shared_engine, class_=SQLiteCompatSession)

            def count_products(_: int) -> int:
                with RealSession() as db:
                    return int(db.execute(text("SELECT COUNT(*) FROM SanPham")).scalar_one())

            with ThreadPoolExecutor(max_workers=8) as executor:
                counts = list(executor.map(count_products, range(32)))

            self.assertEqual(counts, [200] * 32)
        finally:
            shared_engine.dispose()
            if _os.path.exists(db_file):
                _os.remove(db_file)


if __name__ == "__main__":
    unittest.main()
