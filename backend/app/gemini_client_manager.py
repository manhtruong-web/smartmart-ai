"""Centralized Gemini key selection, retry, circuit-breaker, and metrics."""

from __future__ import annotations

import logging
import os
import random
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from dotenv import dotenv_values
from google import genai
from google.genai import types

from .config import BACKEND_DIR, settings
from .performance import performance_metrics, track_latency

logger = logging.getLogger(__name__)

_KEY_NAME = re.compile(r"^GEMINI_API_KEY(?:_(\d+))?$")
_PLACEHOLDERS = {
    "",
    "your_gemini_api_key",
    "your_key_here",
    "changeme",
}
_UNKNOWN_QUOTA_GROUP = "__unverified_project__"
_MAX_RETRY_AFTER_SECONDS = 7 * 24 * 60 * 60
_DAILY_QUOTA_COOLDOWN_SECONDS = 24 * 60 * 60


class GeminiManagerError(RuntimeError):
    def __init__(
        self,
        kind: str,
        retry_after_seconds: float | None = None,
        outcome_unknown: bool = False,
        http_status: int | None = None,
        provider_message: str | None = None,
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.retry_after_seconds = retry_after_seconds
        self.outcome_unknown = outcome_unknown
        self.http_status = http_status
        self.provider_message = provider_message


def _key_sort(name: str) -> tuple[int, int]:
    match = _KEY_NAME.fullmatch(name)
    suffix = match.group(1) if match else None
    return (0, 0) if suffix is None else (1, int(suffix))


def _read_key_configuration(
    env_file: Path = BACKEND_DIR / ".env",
    environ: Mapping[str, str] | None = None,
) -> tuple[list[tuple[str, str]], str | None, str | None]:
    process_env = os.environ if environ is None else environ
    file_values = dotenv_values(env_file)
    names = {
        name
        for name in set(file_values) | set(process_env)
        if _KEY_NAME.fullmatch(name)
    }

    raw_entries: list[tuple[str, str]] = []
    for name in sorted(names, key=_key_sort):
        raw_value = process_env.get(name, file_values.get(name))
        if not isinstance(raw_value, str):
            continue
        value = raw_value.strip()
        if value.casefold() in _PLACEHOLDERS:
            continue
        raw_entries.append((name, value))

    combined_values = process_env.get(
        "GEMINI_API_KEYS",
        file_values.get("GEMINI_API_KEYS"),
    )
    if isinstance(combined_values, str):
        for index, raw_value in enumerate(combined_values.split(","), start=1):
            value = raw_value.strip()
            if value and value.casefold() not in _PLACEHOLDERS:
                raw_entries.append((f"GEMINI_API_KEYS_{index}", value))

    primary_value = process_env.get(
        "GEMINI_PRIMARY_KEY",
        file_values.get("GEMINI_PRIMARY_KEY"),
    )
    selector = primary_value.strip().upper() if isinstance(primary_value, str) else ""
    if selector.isdigit() and int(selector) > 0:
        selector = f"GEMINI_API_KEY_{int(selector)}"
        if selector not in {name for name, _ in raw_entries}:
            selector = f"GEMINI_API_KEYS_{int(primary_value)}"

    entries: list[tuple[str, str]] = []
    canonical_by_value: dict[str, str] = {}
    name_to_canonical: dict[str, str] = {}
    for name, value in raw_entries:
        canonical = canonical_by_value.get(value)
        if canonical is None:
            canonical = name
            canonical_by_value[value] = canonical
            entries.append((canonical, value))
        name_to_canonical[name] = canonical

    if not entries:
        return [], None, None
    if selector:
        primary = name_to_canonical.get(selector)
        if primary is None:
            return entries, entries[0][0], "primary_key_not_configured"
        return entries, primary, None

    legacy_primary = name_to_canonical.get("GEMINI_API_KEY")
    return entries, legacy_primary or entries[0][0], None


def _read_key_quota_groups(
    key_ids: list[str],
    env_file: Path = BACKEND_DIR / ".env",
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    process_env = os.environ if environ is None else environ
    file_values = dotenv_values(env_file)
    raw_mapping = process_env.get(
        "GEMINI_API_KEY_PROJECTS",
        file_values.get("GEMINI_API_KEY_PROJECTS"),
    )
    if not isinstance(raw_mapping, str) or not raw_mapping.strip():
        return {}

    groups: dict[str, str] = {}
    for entry in raw_mapping.split(","):
        key_id, separator, project_id = entry.partition("=")
        key_id = key_id.strip()
        project_id = project_id.strip().casefold()
        if separator and key_id in key_ids and project_id:
            groups[key_id] = project_id
    if set(groups) != set(key_ids):
        return {}
    return groups


@dataclass
class _KeyState:
    key_id: str
    api_key: str = field(repr=False)
    quota_group: str = field(default=_UNKNOWN_QUOTA_GROUP, repr=False)
    status: str = "ready"
    cooldown_until: float = 0.0
    request_count: int = 0
    success_count: int = 0
    error_count: int = 0
    total_latency_ms: float = 0.0
    last_error: str | None = None
    clients: dict[int, Any] = field(default_factory=dict, repr=False)


class GeminiApiManager:
    def __init__(
        self,
        key_entries: list[tuple[str, str]] | None = None,
        primary_key: str | None = None,
        *,
        key_quota_groups: Mapping[str, str] | None = None,
        client_factory: Callable[[str, int], Any] | None = None,
        max_retries: int | None = None,
        retry_base_seconds: float | None = None,
        retry_max_seconds: float | None = None,
        circuit_threshold: int | None = None,
        circuit_cooldown_seconds: int | None = None,
        quota_cooldown_seconds: int | None = None,
        max_concurrent_requests: int | None = None,
        queue_timeout_seconds: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        random_uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        config_error = None
        if key_entries is None:
            key_entries, primary_key, config_error = _read_key_configuration()
            if key_quota_groups is None:
                key_quota_groups = _read_key_quota_groups(
                    [key_id for key_id, _ in key_entries]
                )

        canonical_entries: list[tuple[str, str]] = []
        seen_values: set[str] = set()
        for key_id, value in key_entries:
            normalized = value.strip()
            if not normalized or normalized.casefold() in _PLACEHOLDERS:
                continue
            if normalized in seen_values:
                continue
            seen_values.add(normalized)
            canonical_entries.append((key_id, normalized))

        requested_primary = primary_key
        if requested_primary and requested_primary.isdigit():
            requested_primary = f"GEMINI_API_KEY_{int(requested_primary)}"
        configured_names = {key_id for key_id, _ in canonical_entries}
        if requested_primary and requested_primary not in configured_names:
            config_error = "primary_key_not_configured"
            requested_primary = None
        configured_key_ids = {key_id for key_id, _ in canonical_entries}
        complete_quota_mapping = bool(configured_key_ids) and (
            key_quota_groups is not None
            and all(
                isinstance(key_quota_groups.get(key_id), str)
                and key_quota_groups[key_id].strip()
                for key_id in configured_key_ids
            )
        )
        self._quota_scope_mode = (
            "configured_project_mapping"
            if complete_quota_mapping
            else "shared_unverified_project"
        )
        self._states = {
            key_id: _KeyState(
                key_id=key_id,
                api_key=value,
                quota_group=(
                    key_quota_groups[key_id].strip().casefold()
                    if complete_quota_mapping and key_quota_groups
                    else _UNKNOWN_QUOTA_GROUP
                ),
            )
            for key_id, value in canonical_entries
        }
        self._primary_key_id = requested_primary or (
            canonical_entries[0][0] if canonical_entries else None
        )
        self._configuration_error = config_error
        self._client_factory = client_factory or self._default_client_factory
        self._max_retries = (
            settings.gemini_max_retries if max_retries is None else max_retries
        )
        self._retry_base_seconds = (
            settings.gemini_retry_base_seconds
            if retry_base_seconds is None
            else retry_base_seconds
        )
        self._retry_max_seconds = (
            settings.gemini_retry_max_seconds
            if retry_max_seconds is None
            else retry_max_seconds
        )
        self._circuit_threshold = (
            settings.gemini_circuit_breaker_threshold
            if circuit_threshold is None
            else circuit_threshold
        )
        self._circuit_cooldown_seconds = (
            settings.gemini_circuit_breaker_cooldown_seconds
            if circuit_cooldown_seconds is None
            else circuit_cooldown_seconds
        )
        self._quota_cooldown_seconds = (
            settings.gemini_quota_cooldown_seconds
            if quota_cooldown_seconds is None
            else quota_cooldown_seconds
        )
        self._max_concurrent_requests = (
            settings.gemini_max_concurrent_requests
            if max_concurrent_requests is None
            else max_concurrent_requests
        )
        self._queue_timeout_seconds = (
            settings.gemini_queue_timeout_seconds
            if queue_timeout_seconds is None
            else queue_timeout_seconds
        )
        self._sleep = sleep
        self._monotonic = monotonic
        self._random_uniform = random_uniform
        self._lock = threading.RLock()
        self._request_slots = threading.BoundedSemaphore(
            self._max_concurrent_requests
        )
        self._in_flight = 0
        self._last_request_succeeded: bool | None = None
        self._last_request_latency_ms: float | None = None
        self._last_error_kind: str | None = None
        self._last_http_status: int | None = None
        self._last_request_at: str | None = None
        self._last_successful_key_id: str | None = None
        self._quota_cooldown_until = 0.0
        self._circuit_open_until = 0.0
        self._consecutive_server_errors = 0

    @staticmethod
    def _default_client_factory(api_key: str, timeout_ms: int) -> Any:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=timeout_ms,
                api_version="v1",
                client_args={
                    # google-genai/httpx trusts environment proxies by default.
                    # Keep direct requests predictable unless a working proxy is explicitly enabled.
                    "trust_env": settings.gemini_use_environment_proxy,
                },
            ),
        )

    def is_configured(self) -> bool:
        return bool(self._states)

    def _ordered_states(self) -> list[_KeyState]:
        if self._primary_key_id is None:
            return []
        ordered_ids = [self._primary_key_id]
        ordered_ids.extend(
            key_id for key_id in self._states if key_id != self._primary_key_id
        )
        now = self._monotonic()
        with self._lock:
            candidates = []
            for key_id in ordered_ids:
                state = self._states[key_id]
                if state.status == "auth_error" or state.cooldown_until > now:
                    continue
                if state.status == "quota_limited":
                    state.status = "ready"
                candidates.append(state)
            return candidates

    def _mark_quota_limited(self, state: _KeyState, cooldown_seconds: float) -> None:
        cooldown_until = self._monotonic() + max(1.0, cooldown_seconds)
        with self._lock:
            for candidate in self._states.values():
                if (
                    candidate.quota_group == state.quota_group
                    and candidate.status != "auth_error"
                ):
                    candidate.cooldown_until = max(
                        candidate.cooldown_until,
                        cooldown_until,
                    )
                    candidate.status = "quota_limited"

    def _state_is_available(self, state: _KeyState) -> bool:
        with self._lock:
            return (
                state.status != "auth_error"
                and state.cooldown_until <= self._monotonic()
            )

    def _client_for(self, state: _KeyState, timeout_ms: int) -> Any:
        with self._lock:
            client = state.clients.get(timeout_ms)
            if client is None:
                client = self._client_factory(state.api_key, timeout_ms)
                state.clients[timeout_ms] = client
            return client

    @staticmethod
    def _error_kind(error: Exception) -> str:
        code = GeminiApiManager._http_status(error)
        status = str(getattr(error, "status", "") or "").upper()
        class_names = {cls.__name__.casefold() for cls in type(error).__mro__}
        if (
            code == 429
            or status == "RESOURCE_EXHAUSTED"
            or any(
                marker in name
                for name in class_names
                for marker in ("resourceexhausted", "toomanyrequests")
            )
        ):
            return "quota_exhausted"
        if code in {401, 403} or status in {"UNAUTHENTICATED", "PERMISSION_DENIED"}:
            return "authentication_error"
        if code == 404 or status == "NOT_FOUND":
            return "model_not_found"
        if code in {408, 504} or status in {
            "DEADLINE_EXCEEDED",
            "GATEWAY_TIMEOUT",
        } or any("deadline" in name for name in class_names):
            return "deadline_exceeded"
        if (
            isinstance(code, int)
            and 500 <= code <= 599
            or status in {"UNAVAILABLE", "INTERNAL"}
            or any(
                marker in name
                for name in class_names
                for marker in ("servererror", "serviceunavailable", "internalservererror")
            )
        ):
            return "server_error"
        if any("timeout" in name and "connect" not in name for name in class_names):
            return "deadline_exceeded"
        if any(
            marker in name
            for name in class_names
            for marker in ("connect", "connection", "network", "dns")
        ):
            return "network_outcome_unknown"
        if code == 400 or status == "INVALID_ARGUMENT":
            return "invalid_request"
        return "provider_error"

    @staticmethod
    def _http_status(error: Exception) -> int | None:
        code = getattr(error, "code", None)
        if isinstance(code, int):
            return code
        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)
        return status_code if isinstance(status_code, int) else None

    @staticmethod
    def _provider_message(error: Exception) -> str | None:
        message = getattr(error, "message", None)
        if not isinstance(message, str) or not message.strip():
            message = str(error)
        message = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "[redacted]", message)
        message = re.sub(
            r"(?i)(api[_-]?key\s*[=:]\s*)[^\s,;]+",
            r"\1[redacted]",
            message,
        )
        message = re.sub(r"\s+", " ", message).strip()
        return message[:500] or None

    @staticmethod
    def _retry_after_seconds(error: Exception) -> float | None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None)
        if headers:
            for name, value in headers.items():
                if str(name).casefold() == "retry-after":
                    try:
                        return max(
                            0.0,
                            min(float(value), _MAX_RETRY_AFTER_SECONDS),
                        )
                    except (TypeError, ValueError):
                        try:
                            retry_at = parsedate_to_datetime(str(value))
                            if retry_at.tzinfo is None:
                                retry_at = retry_at.replace(tzinfo=timezone.utc)
                            return max(
                                0.0,
                                min(
                                    (retry_at - datetime.now(timezone.utc)).total_seconds(),
                                    _MAX_RETRY_AFTER_SECONDS,
                                ),
                            )
                        except (TypeError, ValueError, OverflowError):
                            pass

        details = getattr(error, "details", None)
        pending = [details]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                for name, value in item.items():
                    if name in {"retryDelay", "retry_delay"} and isinstance(value, str):
                        match = re.fullmatch(
                            r"\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)\s*",
                            value,
                        )
                        if match:
                            seconds = float(match.group(1))
                            unit = match.group(2)
                            if unit == "ms":
                                seconds /= 1000
                            elif unit == "m":
                                seconds *= 60
                            elif unit == "h":
                                seconds *= 3600
                            return max(
                                0.0,
                                min(seconds, _MAX_RETRY_AFTER_SECONDS),
                            )
                    elif isinstance(value, (dict, list)):
                        pending.append(value)
            elif isinstance(item, list):
                pending.extend(item)
        return None

    def _quota_cooldown_seconds_for(self, error: Exception) -> float:
        retry_after = self._retry_after_seconds(error)
        default_cooldown = float(self._quota_cooldown_seconds)
        details = getattr(error, "details", None)
        diagnostic = f"{self._provider_message(error) or ''} {details or ''}"
        normalized = re.sub(r"[^a-z0-9]+", "_", diagnostic.casefold())
        is_daily_quota = any(
            marker in normalized
            for marker in ("per_day", "requests_day", "daily_quota", "daily_limit")
        )
        if is_daily_quota:
            return max(
                retry_after or 0.0,
                float(self._quota_cooldown_seconds),
                float(_DAILY_QUOTA_COOLDOWN_SECONDS),
            )
        if retry_after is None:
            return max(
                default_cooldown,
                float(_DAILY_QUOTA_COOLDOWN_SECONDS),
            )
        return retry_after

    def _record_failure(
        self,
        state: _KeyState,
        kind: str,
        latency_ms: float,
        http_status: int | None = None,
    ) -> None:
        with self._lock:
            state.error_count += 1
            state.total_latency_ms += latency_ms
            state.last_error = kind
            state.status = "auth_error" if kind == "authentication_error" else "degraded"
            self._last_request_succeeded = False
            self._last_request_latency_ms = round(latency_ms, 2)
            self._last_error_kind = kind
            self._last_http_status = http_status
            self._last_request_at = datetime.now(timezone.utc).isoformat()

    def _record_success(self, state: _KeyState, latency_ms: float) -> None:
        with self._lock:
            state.success_count += 1
            state.total_latency_ms += latency_ms
            state.last_error = None
            state.status = "healthy"
            state.cooldown_until = 0.0
            self._last_request_succeeded = True
            self._last_request_latency_ms = round(latency_ms, 2)
            self._last_error_kind = None
            self._last_http_status = 200
            self._last_request_at = datetime.now(timezone.utc).isoformat()
            self._last_successful_key_id = state.key_id
            self._consecutive_server_errors = 0
            self._circuit_open_until = 0.0
            self._quota_cooldown_until = 0.0

    def _raise_if_unavailable(self) -> None:
        now = self._monotonic()
        with self._lock:
            if self._quota_cooldown_until > now:
                raise GeminiManagerError(
                    "quota_cooldown",
                    retry_after_seconds=self._quota_cooldown_until - now,
                )
            if self._circuit_open_until > now:
                raise GeminiManagerError(
                    "circuit_open",
                    retry_after_seconds=self._circuit_open_until - now,
                )

    @track_latency("llm.request")
    def generate_content(
        self,
        *,
        timeout_ms: int,
        total_timeout_ms: int | None = None,
        operation: str = "chat",
        api_method: str = "generate_content",
        **request: Any,
    ) -> Any:
        if not self._states:
            raise GeminiManagerError("not_configured")
        queued_at = self._monotonic()
        deadline = (
            queued_at + total_timeout_ms / 1000
            if total_timeout_ms is not None
            else None
        )
        queue_timeout = self._queue_timeout_seconds
        if deadline is not None:
            queue_timeout = min(queue_timeout, max(0.0, deadline - queued_at))
        if not self._request_slots.acquire(timeout=queue_timeout):
            queue_latency_ms = max(0.0, (self._monotonic() - queued_at) * 1000)
            error_kind = (
                "deadline_exceeded"
                if deadline is not None and self._monotonic() >= deadline
                else "concurrency_limit"
            )
            with self._lock:
                self._last_request_succeeded = False
                self._last_request_latency_ms = round(queue_latency_ms, 2)
                self._last_error_kind = error_kind
                self._last_http_status = None
                self._last_request_at = datetime.now(timezone.utc).isoformat()
            logger.warning(
                "Gemini request rejected operation=%s model=%s category=%s "
                "queue_wait_ms=%.2f",
                operation,
                request.get("model", "unknown"),
                error_kind,
                queue_latency_ms,
            )
            raise GeminiManagerError(error_kind)

        with self._lock:
            self._in_flight += 1
        try:
            return self._generate_content(
                timeout_ms=timeout_ms,
                operation=operation,
                api_method=api_method,
                request=request,
                deadline=deadline,
            )
        finally:
            with self._lock:
                self._in_flight -= 1
            self._request_slots.release()

    def generate_content_stream(
        self,
        *,
        timeout_ms: int,
        total_timeout_ms: int | None = None,
        operation: str = "chat",
        **request: Any,
    ) -> Iterator[Any]:
        return self._generate_content_stream(
            timeout_ms=timeout_ms,
            total_timeout_ms=total_timeout_ms,
            operation=operation,
            request=request,
        )

    def _generate_content_stream(
        self,
        *,
        timeout_ms: int,
        total_timeout_ms: int | None,
        operation: str,
        request: dict[str, Any],
    ) -> Iterator[Any]:
        started = self._monotonic()
        deadline = (
            started + total_timeout_ms / 1000
            if total_timeout_ms is not None
            else None
        )
        if not self._states:
            raise GeminiManagerError("not_configured")

        queue_timeout = self._queue_timeout_seconds
        if deadline is not None:
            queue_timeout = min(queue_timeout, max(0.0, deadline - self._monotonic()))
        if not self._request_slots.acquire(timeout=queue_timeout):
            raise GeminiManagerError("concurrency_limit")

        with self._lock:
            self._in_flight += 1
        try:
            self._raise_if_unavailable()
            candidates = self._ordered_states()
            if not candidates:
                now = self._monotonic()
                with self._lock:
                    cooldowns = [
                        state.cooldown_until - now
                        for state in self._states.values()
                        if state.status != "auth_error" and state.cooldown_until > now
                    ]
                if cooldowns:
                    raise GeminiManagerError(
                        "quota_cooldown",
                        retry_after_seconds=min(cooldowns),
                    )
                raise GeminiManagerError("authentication_failed")

            authentication_errors = 0
            quota_errors = 0
            model = request.get("model", "unknown")
            for state in candidates:
                for attempt in range(self._max_retries + 1):
                    if not self._state_is_available(state):
                        break
                    remaining_ms = (
                        int((deadline - self._monotonic()) * 1000)
                        if deadline is not None
                        else timeout_ms
                    )
                    if remaining_ms <= 0:
                        raise GeminiManagerError("deadline_exceeded")
                    attempt_timeout_ms = min(timeout_ms, remaining_ms)
                    try:
                        client = self._client_for(state, attempt_timeout_ms)
                    except Exception:
                        self._record_failure(state, "client_initialization_error", 0.0)
                        raise GeminiManagerError("client_initialization_error") from None

                    with self._lock:
                        state.request_count += 1
                    request_started = self._monotonic()
                    yielded_chunk = False
                    first_text_recorded = False
                    try:
                        stream = client.models.generate_content_stream(**request)
                        for chunk in stream:
                            yielded_chunk = True
                            chunk_text = getattr(chunk, "text", None)
                            if (
                                isinstance(chunk_text, str)
                                and chunk_text
                                and not first_text_recorded
                            ):
                                performance_metrics.record(
                                    "llm.first_text",
                                    (self._monotonic() - request_started) * 1000,
                                )
                                first_text_recorded = True
                            yield chunk
                    except Exception as exc:
                        latency_ms = max(
                            0.0,
                            (self._monotonic() - request_started) * 1000,
                        )
                        kind = self._error_kind(exc)
                        http_status = self._http_status(exc)
                        self._record_failure(state, kind, latency_ms, http_status)
                        logger.warning(
                            "Gemini stream failed operation=%s model=%s key_id=%s "
                            "category=%s http_status=%s attempt=%s latency_ms=%.2f",
                            operation,
                            model,
                            state.key_id,
                            kind,
                            http_status,
                            attempt + 1,
                            latency_ms,
                        )
                        if kind == "quota_exhausted":
                            quota_errors += 1
                            cooldown = self._quota_cooldown_seconds_for(exc)
                            self._mark_quota_limited(state, cooldown)
                        if yielded_chunk:
                            raise GeminiManagerError(
                                kind,
                                retry_after_seconds=(
                                    cooldown
                                    if kind == "quota_exhausted"
                                    else None
                                ),
                                outcome_unknown=kind == "network_outcome_unknown",
                            ) from None
                        if kind == "authentication_error":
                            authentication_errors += 1
                            break
                        if kind == "quota_exhausted":
                            break
                        if kind in {"server_error", "deadline_exceeded"}:
                            with self._lock:
                                self._consecutive_server_errors += 1
                                if (
                                    self._consecutive_server_errors
                                    >= self._circuit_threshold
                                ):
                                    self._circuit_open_until = (
                                        self._monotonic()
                                        + self._circuit_cooldown_seconds
                                    )
                            if attempt < self._max_retries:
                                retry_after = self._retry_after_seconds(exc)
                                max_delay = min(
                                    self._retry_base_seconds * (2**attempt),
                                    self._retry_max_seconds,
                                )
                                if retry_after is not None:
                                    if retry_after > self._retry_max_seconds:
                                        with self._lock:
                                            self._circuit_open_until = max(
                                                self._circuit_open_until,
                                                self._monotonic() + retry_after,
                                            )
                                        raise GeminiManagerError(
                                            kind,
                                            retry_after_seconds=retry_after,
                                            http_status=http_status,
                                        ) from None
                                    delay = retry_after
                                else:
                                    delay = self._random_uniform(0.0, max_delay)
                                if (
                                    deadline is not None
                                    and deadline - (self._monotonic() + delay)
                                    < min(timeout_ms / 1000, 10.0)
                                ):
                                    raise GeminiManagerError(
                                        "deadline_exceeded",
                                        http_status=http_status,
                                    ) from None
                                logger.info(
                                    "Retrying Gemini stream operation=%s model=%s "
                                    "category=%s delay_seconds=%.2f attempt=%s",
                                    operation,
                                    model,
                                    kind,
                                    delay,
                                    attempt + 2,
                                )
                                self._sleep(delay)
                                continue
                            raise GeminiManagerError(
                                kind,
                                http_status=http_status,
                            ) from None
                        raise GeminiManagerError(
                            kind,
                            outcome_unknown=kind == "network_outcome_unknown",
                            http_status=http_status,
                        ) from None

                    latency_ms = max(
                        0.0,
                        (self._monotonic() - request_started) * 1000,
                    )
                    self._record_success(state, latency_ms)
                    logger.info(
                        "Gemini stream completed operation=%s model=%s http_status=200 "
                        "key_id=%s latency_ms=%.2f",
                        operation,
                        model,
                        state.key_id,
                        latency_ms,
                    )
                    return

            if quota_errors:
                now = self._monotonic()
                with self._lock:
                    cooldowns = [
                        state.cooldown_until - now
                        for state in self._states.values()
                        if state.status != "auth_error" and state.cooldown_until > now
                    ]
                    retry_after = (
                        min(cooldowns)
                        if cooldowns
                        else float(self._quota_cooldown_seconds)
                    )
                    self._quota_cooldown_until = now + retry_after
                raise GeminiManagerError(
                    "quota_exhausted",
                    retry_after_seconds=retry_after,
                )
            if authentication_errors:
                raise GeminiManagerError("authentication_failed")
            raise GeminiManagerError("provider_error")
        finally:
            with self._lock:
                self._in_flight -= 1
            self._request_slots.release()
            performance_metrics.record(
                "llm.request",
                (self._monotonic() - started) * 1000,
            )

    def _generate_content(
        self,
        *,
        timeout_ms: int,
        operation: str,
        api_method: str,
        request: dict[str, Any],
        deadline: float | None,
    ) -> Any:
        self._raise_if_unavailable()
        candidates = self._ordered_states()
        if not candidates:
            now = self._monotonic()
            with self._lock:
                cooldowns = [
                    state.cooldown_until - now
                    for state in self._states.values()
                    if state.status != "auth_error" and state.cooldown_until > now
                ]
                if cooldowns:
                    retry_after = min(cooldowns)
                    self._quota_cooldown_until = now + retry_after
                else:
                    raise GeminiManagerError("authentication_failed")
            raise GeminiManagerError(
                "quota_cooldown",
                retry_after_seconds=retry_after,
            )

        model = request.get("model", "unknown")
        authentication_errors = 0
        quota_errors = 0
        last_http_status: int | None = None
        last_provider_message: str | None = None
        for candidate_index, state in enumerate(candidates):
            if not self._state_is_available(state):
                continue
            for attempt in range(self._max_retries + 1):
                attempt_timeout_ms = timeout_ms
                if deadline is not None:
                    remaining_ms = int((deadline - self._monotonic()) * 1000)
                    if remaining_ms <= 0:
                        self._record_failure(
                            state,
                            "deadline_exceeded",
                            0.0,
                        )
                        raise GeminiManagerError(
                            "deadline_exceeded",
                            http_status=last_http_status,
                            provider_message=last_provider_message,
                        )
                    attempt_timeout_ms = min(timeout_ms, remaining_ms)
                try:
                    client = self._client_for(state, attempt_timeout_ms)
                except Exception:
                    self._record_failure(
                        state,
                        "client_initialization_error",
                        0.0,
                    )
                    logger.warning(
                        "Gemini client initialization failed operation=%s model=%s key_id=%s",
                        operation,
                        model,
                        state.key_id,
                    )
                    raise GeminiManagerError("client_initialization_error") from None

                started = self._monotonic()
                with self._lock:
                    state.request_count += 1
                try:
                    if api_method == "interactions.create":
                        response = client.interactions.create(**request)
                    elif api_method == "interactions.get":
                        response = client.interactions.get(**request)
                    else:
                        response = client.models.generate_content(**request)
                except Exception as exc:
                    latency_ms = max(0.0, (self._monotonic() - started) * 1000)
                    kind = self._error_kind(exc)
                    http_status = self._http_status(exc)
                    provider_message = self._provider_message(exc)
                    last_http_status = http_status
                    last_provider_message = provider_message
                    self._record_failure(
                        state,
                        kind,
                        latency_ms,
                        http_status,
                    )
                    logger.warning(
                        "Gemini request failed operation=%s model=%s key_id=%s "
                        "category=%s http_status=%s attempt=%s latency_ms=%.2f "
                        "provider_message=%s",
                        operation,
                        model,
                        state.key_id,
                        kind,
                        http_status,
                        attempt + 1,
                        latency_ms,
                        provider_message,
                    )

                    if kind == "authentication_error":
                        authentication_errors += 1
                        if candidate_index + 1 < len(candidates):
                            logger.warning(
                                "Gemini key failover operation=%s model=%s "
                                "from_key_id=%s to_key_id=%s reason=%s",
                                operation,
                                model,
                                state.key_id,
                                candidates[candidate_index + 1].key_id,
                                kind,
                            )
                        break
                    if kind == "quota_exhausted":
                        quota_errors += 1
                        cooldown = self._quota_cooldown_seconds_for(exc)
                        self._mark_quota_limited(state, cooldown)
                        next_project_candidate = next(
                            (
                                candidate
                                for candidate in candidates[candidate_index + 1 :]
                                if candidate.quota_group != state.quota_group
                                and self._state_is_available(candidate)
                            ),
                            None,
                        )
                        if next_project_candidate is not None:
                            logger.warning(
                                "Gemini key failover operation=%s model=%s "
                                "from_key_id=%s to_key_id=%s reason=quota_exhausted "
                                "cooldown_seconds=%.2f",
                                operation,
                                model,
                                state.key_id,
                                next_project_candidate.key_id,
                                cooldown,
                            )
                        break
                    if kind in {"server_error", "deadline_exceeded"}:
                        with self._lock:
                            self._consecutive_server_errors += 1
                            if self._consecutive_server_errors >= self._circuit_threshold:
                                self._circuit_open_until = (
                                    self._monotonic()
                                    + self._circuit_cooldown_seconds
                                )
                        if attempt < self._max_retries:
                            retry_after = self._retry_after_seconds(exc)
                            max_delay = min(
                                self._retry_base_seconds * (2**attempt),
                                self._retry_max_seconds,
                            )
                            if retry_after is not None:
                                if retry_after > self._retry_max_seconds:
                                    with self._lock:
                                        self._circuit_open_until = max(
                                            self._circuit_open_until,
                                            self._monotonic() + retry_after,
                                        )
                                    raise GeminiManagerError(
                                        kind,
                                        retry_after_seconds=retry_after,
                                        http_status=http_status,
                                        provider_message=provider_message,
                                    ) from None
                                delay = retry_after
                            else:
                                delay = self._random_uniform(0.0, max_delay)
                            minimum_retry_window = min(timeout_ms / 1000, 10.0)
                            if (
                                deadline is not None
                                and deadline - (self._monotonic() + delay) < minimum_retry_window
                            ):
                                raise GeminiManagerError(
                                    "deadline_exceeded",
                                    http_status=http_status,
                                    provider_message=provider_message,
                                ) from None
                            logger.info(
                                "Retrying Gemini operation=%s model=%s category=%s "
                                "delay_seconds=%.2f attempt=%s",
                                operation,
                                model,
                                kind,
                                delay,
                                attempt + 2,
                            )
                            self._sleep(delay)
                            continue
                        raise GeminiManagerError(
                            kind,
                            http_status=http_status,
                            provider_message=provider_message,
                        ) from None
                    if kind == "network_outcome_unknown":
                        if attempt < self._max_retries:
                            max_delay = min(
                                self._retry_base_seconds * (2**attempt),
                                self._retry_max_seconds,
                            )
                            delay = self._random_uniform(0.0, max_delay)
                            if (
                                deadline is not None
                                and self._monotonic() + delay >= deadline
                            ):
                                raise GeminiManagerError(
                                    kind,
                                    outcome_unknown=True,
                                    http_status=http_status,
                                    provider_message=provider_message,
                                ) from None
                            logger.info(
                                "Retrying Gemini operation=%s model=%s category=%s "
                                "delay_seconds=%.2f attempt=%s",
                                operation,
                                model,
                                kind,
                                delay,
                                attempt + 2,
                            )
                            self._sleep(delay)
                            continue
                        raise GeminiManagerError(
                            kind,
                            outcome_unknown=True,
                            http_status=http_status,
                            provider_message=provider_message,
                        ) from None
                    raise GeminiManagerError(
                        kind,
                        http_status=http_status,
                        provider_message=provider_message,
                    ) from None

                latency_ms = max(0.0, (self._monotonic() - started) * 1000)
                self._record_success(state, latency_ms)
                logger.info(
                    "Gemini request completed operation=%s model=%s http_status=200 "
                    "key_id=%s attempt=%s latency_ms=%.2f",
                    operation,
                    model,
                    state.key_id,
                    attempt + 1,
                    latency_ms,
                )
                return response

        if quota_errors:
            now = self._monotonic()
            with self._lock:
                cooldowns = [
                    state.cooldown_until - now
                    for state in self._states.values()
                    if state.status != "auth_error" and state.cooldown_until > now
                ]
                retry_after = min(cooldowns) if cooldowns else float(self._quota_cooldown_seconds)
                self._quota_cooldown_until = now + retry_after
            raise GeminiManagerError(
                "quota_exhausted",
                retry_after_seconds=retry_after,
                http_status=last_http_status,
                provider_message=last_provider_message,
            )
        if authentication_errors:
            raise GeminiManagerError(
                "authentication_failed",
                http_status=last_http_status,
                provider_message=last_provider_message,
            )
        raise GeminiManagerError(
            "provider_error",
            http_status=last_http_status,
            provider_message=last_provider_message,
        )

    def status(self) -> dict[str, Any]:
        now = self._monotonic()
        with self._lock:
            key_statuses = []
            for state in self._states.values():
                key_statuses.append(
                    {
                        "key_id": state.key_id,
                        "status": state.status,
                        "cooldown_seconds": round(
                            max(0.0, state.cooldown_until - now),
                            1,
                        ),
                        "request_count": state.request_count,
                        "success_count": state.success_count,
                        "error_count": state.error_count,
                        "average_latency_ms": (
                            round(state.total_latency_ms / state.request_count, 2)
                            if state.request_count
                            else None
                        ),
                        "last_error": state.last_error,
                    }
                )
            quota_remaining = max(0.0, self._quota_cooldown_until - now)
            circuit_remaining = max(0.0, self._circuit_open_until - now)
            return {
                "configured": bool(self._states),
                "key_count": len(self._states),
                "quota_scope_mode": self._quota_scope_mode,
                "primary_key_id": self._primary_key_id,
                "last_successful_key_id": self._last_successful_key_id,
                "configuration_warning": self._configuration_error,
                "keys": key_statuses,
                "in_flight": self._in_flight,
                "last_request_succeeded": self._last_request_succeeded,
                "last_request_latency_ms": self._last_request_latency_ms,
                "last_error": self._last_error_kind,
                "last_http_status": self._last_http_status,
                "last_request_at": self._last_request_at,
                "shared_quota_cooldown_seconds": round(quota_remaining, 1),
                "circuit_breaker": {
                    "state": "open" if circuit_remaining else "closed",
                    "cooldown_seconds": round(circuit_remaining, 1),
                },
            }

    def health_snapshot(self) -> dict[str, Any]:
        status = self.status()
        if not status["configured"]:
            availability = "not_configured"
        elif status["last_request_succeeded"] is None:
            availability = "unknown"
        elif status["last_request_succeeded"]:
            availability = "available"
        else:
            availability = "unavailable"
        return {
            "status": availability,
            "latency_ms": status["last_request_latency_ms"],
            "last_error": status["last_error"],
            "last_http_status": status["last_http_status"],
            "last_checked_at": status["last_request_at"],
        }


gemini_api_manager = GeminiApiManager()
