"""Bounded in-process latency samples for backend diagnostics."""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from functools import wraps
from statistics import median
from typing import Callable, ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")
_MAX_SAMPLES_PER_METRIC = 2048


class PerformanceMetrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._samples: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=_MAX_SAMPLES_PER_METRIC)
        )

    def record(self, name: str, duration_ms: float) -> None:
        with self._lock:
            self._samples[name].append(max(0.0, duration_ms))

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        with self._lock:
            samples = {name: list(values) for name, values in self._samples.items()}

        result: dict[str, dict[str, float | int]] = {}
        for name, values in samples.items():
            ordered = sorted(values)
            if not ordered:
                continue
            p95_index = max(0, math.ceil(len(ordered) * 0.95) - 1)
            result[name] = {
                "sample_count": len(ordered),
                "average_ms": round(sum(ordered) / len(ordered), 3),
                "p50_ms": round(median(ordered), 3),
                "p95_ms": round(ordered[p95_index], 3),
            }
        return result


performance_metrics = PerformanceMetrics()


def track_latency(name: str) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    def decorate(function: Callable[_P, _T]) -> Callable[_P, _T]:
        @wraps(function)
        def measured(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            started = time.perf_counter()
            try:
                return function(*args, **kwargs)
            finally:
                performance_metrics.record(
                    name,
                    (time.perf_counter() - started) * 1000,
                )

        return measured

    return decorate
