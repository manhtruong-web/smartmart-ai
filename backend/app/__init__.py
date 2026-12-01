"""SmartMart AI backend package.

# Test environment detection and mocking
import os
if os.getenv("SMARTMART_TEST") == "1":
    # Enable SQLite fallback for tests only
    from . import config
    config.settings.database_allow_sqlite_fallback = True

    # Apply mocks to prevent real DB connections during tests
    from unittest.mock import patch, MagicMock
    import atexit
    from . import database

    # Mock the engine creation function to return a MagicMock engine
    _engine_mock = MagicMock(name="engine_mock")
    _session_mock = MagicMock(name="SessionLocal_mock")

    # Patch the internal functions/objects
    _engine_patcher = patch.object(database, "engine", _engine_mock, create=True)
    _session_patcher = patch.object(database, "SessionLocal", _session_mock, create=True)
    _get_engine_patcher = patch.object(database, "_get_engine", return_value=_engine_mock, create=True)

    # Start patches
    _engine_patcher.start()
    _session_patcher.start()
    _get_engine_patcher.start()

    # Ensure patches are stopped on interpreter exit
    def _stop_patches():
        _engine_patcher.stop()
        _session_patcher.stop()
        _get_engine_patcher.stop()
    atexit.register(_stop_patches)
"""
