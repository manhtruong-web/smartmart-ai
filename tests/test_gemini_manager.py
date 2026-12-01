from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from google.genai.errors import ClientError, ServerError

from backend.app.gemini_client_manager import (
    GeminiApiManager,
    GeminiManagerError,
    _read_key_configuration,
    _read_key_quota_groups,
)
from backend.app.main import app
from backend.app.config import settings


class GeminiApiManagerTests(unittest.TestCase):
    def test_default_client_ignores_environment_proxy_unless_enabled(self) -> None:
        with (
            patch("backend.app.gemini_client_manager.genai.Client") as client_factory,
            patch("backend.app.gemini_client_manager.settings.gemini_use_environment_proxy", False),
        ):
            GeminiApiManager._default_client_factory("fixture-secret", 1234)

        options = client_factory.call_args.kwargs["http_options"]
        self.assertEqual(options.api_version, "v1")
        self.assertFalse(options.client_args["trust_env"])

    def test_default_client_can_explicitly_use_environment_proxy(self) -> None:
        with (
            patch("backend.app.gemini_client_manager.genai.Client") as client_factory,
            patch("backend.app.gemini_client_manager.settings.gemini_use_environment_proxy", True),
        ):
            GeminiApiManager._default_client_factory("fixture-secret", 1234)

        options = client_factory.call_args.kwargs["http_options"]
        self.assertTrue(options.client_args["trust_env"])

    def test_streams_text_and_records_first_text_latency(self) -> None:
        chunks = [
            SimpleNamespace(text="Xin "),
            SimpleNamespace(text="chào."),
        ]
        client = SimpleNamespace(
            models=SimpleNamespace(
                generate_content_stream=Mock(return_value=iter(chunks))
            )
        )
        manager = GeminiApiManager(
            [("GEMINI_API_KEY", "fixture-stream-key")],
            "GEMINI_API_KEY",
            client_factory=lambda _api_key, _timeout: client,
        )

        result = list(
            manager.generate_content_stream(timeout_ms=1000, model="test")
        )

        self.assertEqual([chunk.text for chunk in result], ["Xin ", "chào."])
        client.models.generate_content_stream.assert_called_once()
        self.assertTrue(manager.status()["last_request_succeeded"])

    def test_stream_retries_server_errors_before_emitting_any_chunk(self) -> None:
        for status_code, status_name, error_kind in (
            (503, "UNAVAILABLE", "server_error"),
            (504, "DEADLINE_EXCEEDED", "deadline_exceeded"),
        ):
            with self.subTest(status_code=status_code):
                delays: list[float] = []
                client = SimpleNamespace(
                    models=SimpleNamespace(
                        generate_content_stream=Mock(
                            side_effect=ServerError(
                                status_code,
                                {
                                    "error": {
                                        "code": status_code,
                                        "status": status_name,
                                    }
                                },
                            )
                        )
                    )
                )
                manager = GeminiApiManager(
                    [("GEMINI_API_KEY", "fixture-stream-key")],
                    "GEMINI_API_KEY",
                    client_factory=lambda _api_key, _timeout: client,
                    max_retries=2,
                    retry_base_seconds=0.25,
                    sleep=delays.append,
                    random_uniform=lambda low, high: high,
                )

                with self.assertRaises(GeminiManagerError) as error:
                    list(manager.generate_content_stream(timeout_ms=1000, model="test"))

                self.assertEqual(error.exception.kind, error_kind)
                self.assertEqual(client.models.generate_content_stream.call_count, 3)
                self.assertEqual(delays, [0.25, 0.5])

    def test_stream_quota_failure_cools_all_unmapped_keys_without_retry(self) -> None:
        calls = 0

        def fail_with_quota(**kwargs):
            nonlocal calls
            calls += 1
            raise ClientError(
                429,
                {
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Daily quota exceeded",
                    }
                },
            )

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-primary"),
                ("GEMINI_API_KEY_2", "fixture-secondary"),
            ],
            "GEMINI_API_KEY_1",
            client_factory=lambda _api_key, _timeout: SimpleNamespace(
                models=SimpleNamespace(
                    generate_content_stream=fail_with_quota,
                )
            ),
            max_retries=2,
            sleep=lambda _: None,
        )

        with self.assertRaises(GeminiManagerError) as raised:
            list(manager.generate_content_stream(timeout_ms=1000, model="test"))

        self.assertEqual(raised.exception.kind, "quota_exhausted")
        self.assertEqual(calls, 1)
        self.assertTrue(
            all(item["status"] == "quota_limited" for item in manager.status()["keys"])
        )

    def test_reads_comma_separated_keys_and_selects_primary(self) -> None:
        entries, primary, warning = _read_key_configuration(
            env_file=Path("missing.env"),
            environ={
                "GEMINI_API_KEYS": "fixture-key-one, fixture-key-two",
                "GEMINI_PRIMARY_KEY": "GEMINI_API_KEYS_2",
            },
        )

        self.assertEqual(
            [name for name, _ in entries],
            ["GEMINI_API_KEYS_1", "GEMINI_API_KEYS_2"],
        )
        self.assertEqual(primary, "GEMINI_API_KEYS_2")
        self.assertIsNone(warning)

    def test_reads_numbered_keys_and_selects_primary_without_exposing_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "\n".join(
                    (
                        "GEMINI_API_KEY=",
                        "GEMINI_API_KEY_1=fixture-key-one",
                        "GEMINI_API_KEY_2=fixture-key-two",
                        "GEMINI_PRIMARY_KEY=GEMINI_API_KEY_2",
                    )
                ),
                encoding="utf-8",
            )
            entries, primary, warning = _read_key_configuration(env_file, environ={})

        self.assertEqual([name for name, _ in entries], ["GEMINI_API_KEY_1", "GEMINI_API_KEY_2"])
        self.assertEqual(primary, "GEMINI_API_KEY_2")
        self.assertIsNone(warning)
        manager = GeminiApiManager(entries, primary)
        status = json.dumps(manager.status())
        self.assertIn("GEMINI_API_KEY_2", status)
        self.assertNotIn("fixture-key", status)

    def test_project_mapping_requires_every_configured_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "GEMINI_API_KEY_PROJECTS="
                "GEMINI_API_KEY_1=project-a,GEMINI_API_KEY_2=project-b\n",
                encoding="utf-8",
            )
            key_ids = ["GEMINI_API_KEY_1", "GEMINI_API_KEY_2"]

            self.assertEqual(
                _read_key_quota_groups(key_ids, env_file, environ={}),
                {
                    "GEMINI_API_KEY_1": "project-a",
                    "GEMINI_API_KEY_2": "project-b",
                },
            )
            self.assertEqual(
                _read_key_quota_groups(key_ids, env_file, environ={
                    "GEMINI_API_KEY_PROJECTS": "GEMINI_API_KEY_1=project-a",
                }),
                {},
            )

    def test_legacy_key_is_primary_and_duplicate_keys_are_deduplicated(self) -> None:
        entries, primary, warning = _read_key_configuration(
            env_file=Path("missing.env"),
            environ={
                "GEMINI_API_KEY": "fixture-key",
                "GEMINI_API_KEY_1": "fixture-key",
                "GEMINI_API_KEY_2": "fixture-key-two",
            },
        )
        self.assertEqual([name for name, _ in entries], ["GEMINI_API_KEY", "GEMINI_API_KEY_2"])
        self.assertEqual(primary, "GEMINI_API_KEY")
        self.assertIsNone(warning)

    def test_authentication_error_fails_over_to_next_key(self) -> None:
        calls: list[str] = []

        class FakeModels:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key

            def generate_content(self, **kwargs):
                calls.append(self.api_key)
                if self.api_key == "fixture-invalid":
                    raise ClientError(
                        401,
                        {"error": {"code": 401, "status": "UNAUTHENTICATED"}},
                    )
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-invalid"),
                ("GEMINI_API_KEY_2", "fixture-valid"),
            ],
            "GEMINI_API_KEY_1",
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels(api_key)
            ),
            sleep=lambda _: None,
        )

        response = manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(response.text, "OK")
        self.assertEqual(calls, ["fixture-invalid", "fixture-valid"])
        statuses = {item["key_id"]: item for item in manager.status()["keys"]}
        self.assertEqual(statuses["GEMINI_API_KEY_1"]["status"], "auth_error")
        self.assertEqual(statuses["GEMINI_API_KEY_2"]["success_count"], 1)

    def test_healthy_primary_key_does_not_switch(self) -> None:
        calls: list[str] = []

        class FakeModels:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key

            def generate_content(self, **kwargs):
                calls.append(self.api_key)
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-primary"),
                ("GEMINI_API_KEY_2", "fixture-secondary"),
            ],
            "GEMINI_API_KEY_1",
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels(api_key)
            ),
        )

        self.assertEqual(
            manager.generate_content(timeout_ms=1000, model="test").text,
            "OK",
        )
        self.assertEqual(calls, ["fixture-primary"])
        self.assertEqual(
            manager.status()["quota_scope_mode"],
            "shared_unverified_project",
        )

    def test_quota_error_fails_over_and_does_not_log_key_values(self) -> None:
        calls: list[str] = []

        class FakeModels:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key

            def generate_content(self, **kwargs):
                calls.append(self.api_key)
                if self.api_key == "fixture-primary":
                    raise ClientError(
                        429,
                        {
                            "error": {
                                "code": 429,
                                "status": "RESOURCE_EXHAUSTED",
                                "details": [{"retryDelay": "12s"}],
                            }
                        },
                    )
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-primary"),
                ("GEMINI_API_KEY_2", "fixture-secondary"),
            ],
            "GEMINI_API_KEY_1",
            key_quota_groups={
                "GEMINI_API_KEY_1": "project-a",
                "GEMINI_API_KEY_2": "project-b",
            },
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels(api_key)
            ),
            max_retries=3,
            sleep=lambda _: None,
        )

        with self.assertLogs("backend.app.gemini_client_manager", level="WARNING") as logs:
            response = manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(response.text, "OK")
        self.assertEqual(calls, ["fixture-primary", "fixture-secondary"])
        self.assertEqual(
            manager.status()["quota_scope_mode"],
            "configured_project_mapping",
        )
        self.assertNotIn("fixture-primary", "\n".join(logs.output))
        self.assertNotIn("fixture-secondary", "\n".join(logs.output))
        statuses = {item["key_id"]: item for item in manager.status()["keys"]}
        self.assertEqual(statuses["GEMINI_API_KEY_1"]["status"], "quota_limited")
        self.assertEqual(statuses["GEMINI_API_KEY_2"]["success_count"], 1)

    def test_daily_429_is_not_retried_and_stays_cooled_for_retry_after(self) -> None:
        calls = 0
        delays: list[float] = []

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                raise ClientError(
                    429,
                    {
                        "error": {
                            "code": 429,
                            "status": "RESOURCE_EXHAUSTED",
                            "message": "Quota exceeded for generate_requests_per_day",
                            "details": [{"retryDelay": "1s"}],
                        }
                    },
                )

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda _api_key, _timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=1,
            retry_max_seconds=2,
            sleep=delays.append,
        )

        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(raised.exception.kind, "quota_exhausted")
        self.assertEqual(raised.exception.retry_after_seconds, 86400)
        self.assertEqual(calls, 1)
        self.assertEqual(delays, [])
        self.assertEqual(
            manager.status()["quota_scope_mode"],
            "shared_unverified_project",
        )

    def test_429_without_retry_metadata_uses_daily_quota_cooldown(self) -> None:
        client = SimpleNamespace(
            models=SimpleNamespace(
                generate_content=Mock(
                    side_effect=ClientError(
                        429,
                        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
                    )
                )
            )
        )
        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda _api_key, _timeout: client,
            max_retries=2,
            quota_cooldown_seconds=60,
            sleep=Mock(),
        )

        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(raised.exception.kind, "quota_exhausted")
        self.assertEqual(raised.exception.retry_after_seconds, 86400)
        client.models.generate_content.assert_called_once()

    def test_all_quota_limited_keys_fail_with_controlled_cooldown(self) -> None:
        calls: list[str] = []

        class FakeModels:
            def __init__(self, api_key: str) -> None:
                self.api_key = api_key

            def generate_content(self, **kwargs):
                calls.append(self.api_key)
                raise ClientError(
                    429,
                    {
                        "error": {
                            "code": 429,
                            "status": "RESOURCE_EXHAUSTED",
                            "details": [{"retryDelay": "12s"}],
                        }
                    },
                )

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-primary"),
                ("GEMINI_API_KEY_2", "fixture-secondary"),
            ],
            "GEMINI_API_KEY_1",
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels(api_key)
            ),
            max_retries=3,
            sleep=lambda _: None,
        )

        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(timeout_ms=1000, model="test")
        self.assertEqual(raised.exception.kind, "quota_exhausted")
        self.assertLessEqual(raised.exception.retry_after_seconds, 12)
        self.assertGreater(raised.exception.retry_after_seconds, 11)
        with self.assertRaises(GeminiManagerError) as cooldown:
            manager.generate_content(timeout_ms=1000, model="test")
        self.assertEqual(cooldown.exception.kind, "quota_cooldown")
        self.assertEqual(calls, ["fixture-primary"])
        statuses = {item["key_id"]: item for item in manager.status()["keys"]}
        self.assertEqual(statuses["GEMINI_API_KEY_1"]["status"], "quota_limited")
        self.assertEqual(statuses["GEMINI_API_KEY_2"]["status"], "quota_limited")

    def test_server_errors_retry_with_exponential_backoff(self) -> None:
        calls = 0
        delays: list[float] = []

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                if calls < 3:
                    raise ServerError(
                        503,
                        {"error": {"code": 503, "status": "UNAVAILABLE"}},
                    )
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=2,
            retry_base_seconds=0.25,
            retry_max_seconds=2,
            sleep=delays.append,
            random_uniform=lambda low, high: high,
        )

        response = manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(response.text, "OK")
        self.assertEqual(calls, 3)
        self.assertEqual(delays, [0.25, 0.5])
        self.assertEqual(manager.status()["keys"][0]["request_count"], 3)

    def test_timeout_and_connection_errors_are_classified_separately(self) -> None:
        class ResourceExhausted(Exception):
            pass

        class DeadlineExceeded(Exception):
            pass

        class ServiceUnavailable(Exception):
            pass

        self.assertEqual(
            GeminiApiManager._error_kind(TimeoutError("timed out")),
            "deadline_exceeded",
        )
        self.assertEqual(
            GeminiApiManager._error_kind(ConnectionError("connection failed")),
            "network_outcome_unknown",
        )
        self.assertEqual(
            GeminiApiManager._error_kind(ResourceExhausted("quota")),
            "quota_exhausted",
        )
        self.assertEqual(
            GeminiApiManager._error_kind(DeadlineExceeded("timed out")),
            "deadline_exceeded",
        )
        self.assertEqual(
            GeminiApiManager._error_kind(ServiceUnavailable("overloaded")),
            "server_error",
        )

    def test_deadline_exceeded_is_retried_and_health_records_success(self) -> None:
        calls = 0
        delays: list[float] = []

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ServerError(
                        504,
                        {"error": {"code": 504, "status": "DEADLINE_EXCEEDED"}},
                    )
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=1,
            retry_base_seconds=0.5,
            sleep=delays.append,
            random_uniform=lambda low, high: high,
        )

        response = manager.generate_content(
            timeout_ms=1000,
            total_timeout_ms=5000,
            model="test",
        )

        self.assertEqual(response.text, "OK")
        self.assertEqual(calls, 2)
        self.assertEqual(delays, [0.5])
        self.assertEqual(manager.health_snapshot()["status"], "available")

    def test_retry_after_header_is_honored(self) -> None:
        calls = 0
        delays: list[float] = []

        class RetryAfterError(Exception):
            code = 503
            status = "UNAVAILABLE"
            response = SimpleNamespace(headers={"Retry-After": "2"})

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RetryAfterError()
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=1,
            retry_max_seconds=4,
            sleep=delays.append,
        )

        response = manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(response.text, "OK")
        self.assertEqual(calls, 2)
        self.assertEqual(delays, [2.0])

    def test_request_deadline_prevents_retry_that_cannot_finish_in_budget(self) -> None:
        calls = 0
        now = [0.0]

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                raise ServerError(
                    504,
                    {"error": {"code": 504, "status": "DEADLINE_EXCEEDED"}},
                )

        def advance(seconds: float) -> None:
            now[0] += seconds

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=1,
            retry_base_seconds=0.5,
            sleep=advance,
            monotonic=lambda: now[0],
            random_uniform=lambda low, high: high,
        )

        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(
                timeout_ms=1000,
                total_timeout_ms=400,
                model="test",
            )

        self.assertEqual(raised.exception.kind, "deadline_exceeded")
        self.assertEqual(calls, 1)

    def test_concurrent_requests_are_bounded(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        first_result: list[object] = []

        class FakeModels:
            def generate_content(self, **kwargs):
                entered.set()
                release.wait(timeout=2)
                return SimpleNamespace(text="OK")

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=0,
            max_concurrent_requests=1,
            queue_timeout_seconds=0.01,
        )
        first_request = threading.Thread(
            target=lambda: first_result.append(
                manager.generate_content(timeout_ms=1000, model="test")
            )
        )
        first_request.start()
        self.assertTrue(entered.wait(timeout=1))
        try:
            with self.assertRaises(GeminiManagerError) as raised:
                manager.generate_content(timeout_ms=1000, model="test")
            self.assertEqual(raised.exception.kind, "concurrency_limit")
        finally:
            release.set()
            first_request.join(timeout=2)

        self.assertFalse(first_request.is_alive())
        self.assertEqual(first_result[0].text, "OK")

    def test_timeout_retries_once_with_backoff(self) -> None:
        calls = 0
        delays: list[float] = []

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                raise TimeoutError()

        manager = GeminiApiManager(
            [
                ("GEMINI_API_KEY_1", "fixture-primary"),
                ("GEMINI_API_KEY_2", "fixture-secondary"),
            ],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=1,
            retry_base_seconds=0.25,
            sleep=delays.append,
            random_uniform=lambda low, high: high,
        )

        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(timeout_ms=1000, model="test")
        self.assertEqual(raised.exception.kind, "deadline_exceeded")
        self.assertFalse(raised.exception.outcome_unknown)
        self.assertEqual(calls, 2)
        self.assertEqual(delays, [0.25])

    def test_circuit_breaker_opens_after_repeated_server_failures(self) -> None:
        calls = 0

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal calls
                calls += 1
                raise ServerError(
                    500,
                    {"error": {"code": 500, "status": "INTERNAL"}},
                )

        manager = GeminiApiManager(
            [("GEMINI_API_KEY_1", "fixture-key")],
            client_factory=lambda api_key, timeout: SimpleNamespace(
                models=FakeModels()
            ),
            max_retries=0,
            circuit_threshold=2,
            circuit_cooldown_seconds=30,
            sleep=lambda _: None,
        )

        for _ in range(2):
            with self.assertRaises(GeminiManagerError) as raised:
                manager.generate_content(timeout_ms=1000, model="test")
            self.assertEqual(raised.exception.kind, "server_error")
        with self.assertRaises(GeminiManagerError) as circuit:
            manager.generate_content(timeout_ms=1000, model="test")

        self.assertEqual(circuit.exception.kind, "circuit_open")
        self.assertEqual(calls, 2)

    def test_unconfigured_manager_fails_without_creating_a_client(self) -> None:
        client_factory = Mock()
        manager = GeminiApiManager([], client_factory=client_factory)
        self.assertFalse(manager.is_configured())
        with self.assertRaises(GeminiManagerError) as raised:
            manager.generate_content(timeout_ms=1000, model="test")
        self.assertEqual(raised.exception.kind, "not_configured")
        client_factory.assert_not_called()


class GeminiStatusApiTests(unittest.TestCase):
    def test_status_endpoint_requires_admin_and_never_returns_key_values(self) -> None:
        client = TestClient(app)
        with (
            patch.object(settings, "admin_api_token", "fixture-admin-token"),
            patch(
                "backend.app.main.gemini_api_manager.status",
                return_value={
                    "configured": True,
                    "key_count": 1,
                    "primary_key_id": "GEMINI_API_KEY_1",
                    "keys": [],
                },
            ),
            patch(
                "backend.app.main.gemini_api_manager.health_snapshot",
                return_value={
                    "status": "unknown",
                    "latency_ms": None,
                    "last_error": None,
                    "last_http_status": None,
                    "last_checked_at": None,
                },
            ),
        ):
            unauthorized = client.get("/api/admin/gemini/status")
            authorized = client.get(
                "/api/admin/gemini/status",
                headers={"X-Admin-Token": "fixture-admin-token"},
            )

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(authorized.status_code, 200)
        self.assertNotIn("fixture-key", authorized.text)
        self.assertNotIn("fixture-admin-token", authorized.text)


if __name__ == "__main__":
    unittest.main()
