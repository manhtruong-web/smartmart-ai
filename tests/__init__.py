import os
os.environ["SMARTMART_TEST"] = "1"
os.environ["FAISS_DISABLE"] = "1"  # Prevent native FAISS DLL from being loaded during tests
from unittest.mock import MagicMock, patch
import atexit
from backend.app import config

# Enable SQLite fallback for test environment only (does not affect production settings file)
config.settings.database_allow_sqlite_fallback = True

# Mock only SessionLocal globally for all test runs (prevents SQL Server connections).
# _get_engine is NOT mocked here: test_database.py tests call _get_engine() directly
# and need the real function to be patchable in their own context.
mock_session = MagicMock(name='mock_session')
# Default execute returns empty results.
mock_session.execute.return_value = MagicMock(fetchall=lambda: [], first=lambda: None)

_patch_session = patch('backend.app.database.SessionLocal', return_value=mock_session)
_patch_session.start()

atexit.register(_patch_session.stop)
