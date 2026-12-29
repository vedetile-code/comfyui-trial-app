"""Stateful circuit breaker for upstream providers (Ollama, OpenRouter, ComfyUI)."""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import Enum

from backend.observability import circuit_state


class CircuitState(str, Enum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


_STATE_TO_NUM = {
    CircuitState.CLOSED: 0,
    CircuitState.HALF_OPEN: 1,
    CircuitState.OPEN: 2,
}


class CircuitOpenError(Exception):
    """Raised when an upstream circuit breaker is open and fast-failing."""

    def __init__(self, upstream: str, retry_after_s: float = 0.0) -> None:
        self.upstream = upstream
        self.retry_after_s = max(0.0, retry_after_s)
        super().__init__(f"Circuit breaker open for {upstream}")


class CircuitBreaker:
    """Three-state circuit breaker: closed -> open -> half_open -> closed."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 3,
        recovery_timeout_s: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_s = max(0.01, float(recovery_timeout_s))
        self._clock = clock or time.monotonic
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at: float | None = None
        self._half_open_in_flight = False
        self._publish_metric()

    def _publish_metric(self) -> None:
        circuit_state.labels(upstream=self.name).set(_STATE_TO_NUM[self._state])

    @property
    def failure_count(self) -> int:
        return self._failure_count

    @property
    def state(self) -> CircuitState:
        if (
            self._state == CircuitState.OPEN
            and self._opened_at is not None
            and (self._clock() - self._opened_at) >= self.recovery_timeout_s
        ):
                self._state = CircuitState.HALF_OPEN
                self._half_open_in_flight = False
                self._publish_metric()
        return self._state

    @property
    def is_open(self) -> bool:
        return self.state == CircuitState.OPEN

    def retry_after_s(self) -> float:
        if self._state != CircuitState.OPEN or self._opened_at is None:
            return 0.0
        rem = self.recovery_timeout_s - (self._clock() - self._opened_at)
        return max(0.0, rem)

    def allow_request(self) -> bool:
        st = self.state
        if st == CircuitState.CLOSED:
            return True
        if st == CircuitState.HALF_OPEN:
            if self._half_open_in_flight:
                return False
            self._half_open_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self._failure_count = 0
        self._opened_at = None
        self._half_open_in_flight = False
        self._state = CircuitState.CLOSED
        self._publish_metric()

    def record_failure(self, *, trip_immediately: bool = False) -> None:
        st = self.state
        self._failure_count += 1
        if trip_immediately or st == CircuitState.HALF_OPEN or self._failure_count >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = self._clock()
            self._half_open_in_flight = False
        self._publish_metric()

    def reset(self) -> None:
        self._failure_count = 0
        self._opened_at = None
        self._half_open_in_flight = False
        self._state = CircuitState.CLOSED
        self._publish_metric()
