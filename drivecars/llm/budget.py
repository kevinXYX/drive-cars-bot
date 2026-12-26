"""Per-run limits: the call, run-cost and day-cost caps (``BudgetExceeded``) and the circuit breaker.

Both are shared by the parallel bot calls of a run, so every method takes a lock.

Before each call, ``begin_call(estimate)`` checks the money already spent, plus the estimates of calls still in
flight, plus this call's own conservative estimate (see ``cost.estimate_cost``) against each cap, so a run stops
before a cap is passed, not after. The call cap is exact: the slot is reserved before the request goes out. After
the call, ``settle`` swaps the estimate for the real cost.

The day cap (``limits.max_cost_usd_per_day``) counts the day's earlier runs too: the pipeline passes ``day_spent`` from the
llm_calls table when it builds the budget. ``None`` means no day cap.
"""

from __future__ import annotations

import threading

from drivecars.config import Limits

ALERT_BUDGET_EXCEEDED = "budget_exceeded"
ALERT_CIRCUIT_OPEN = "backend_circuit_open"


class BudgetExceeded(Exception):
    """A call was refused because it would pass a cap. ``kind`` is "calls", "run" (cost of this run) or "day"."""

    alert_code = ALERT_BUDGET_EXCEEDED

    def __init__(self, kind: str, limit: float, used: float, estimate: float = 0.0) -> None:
        self.kind = kind
        self.limit = limit
        self.used = used
        self.estimate = estimate
        if kind == "calls":
            message = f"budget exceeded: {int(used)} bot calls made, the cap is {int(limit)} (limits.max_bot_calls_per_run)"
        else:
            scope, setting = ("this run", "max_cost_usd_per_run") if kind == "run" else ("today", "max_cost_usd_per_day")
            message = (
                f"budget exceeded: the next call may cost up to ${estimate:.4f} on top of ${used:.4f} spent {scope}, "
                f"which would pass the ${limit:.2f} {kind} cap (limits.{setting})"
            )
        super().__init__(message)


class Budget:
    """Counts the bot calls and the dollars of one run (and of the day it belongs to)."""

    def __init__(
        self,
        max_calls: int,
        max_cost_usd: float,
        max_cost_usd_per_day: float | None = None,
        day_spent: float = 0.0,
    ) -> None:
        self.max_calls = max_calls
        self.max_cost_usd = max_cost_usd
        self.max_cost_usd_per_day = max_cost_usd_per_day
        self.day_spent = day_spent  # spent earlier today, by runs other than this one
        self._calls = 0
        self._spent = 0.0
        self._reserved = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_limits(cls, limits: Limits, day_spent: float = 0.0) -> Budget:
        return cls(limits.max_bot_calls_per_run, limits.max_cost_usd_per_run, limits.max_cost_usd_per_day, day_spent)

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    @property
    def spent(self) -> float:
        with self._lock:
            return self._spent

    @property
    def reserved(self) -> float:
        """The estimated cost of the calls in flight (reserved, not yet settled)."""
        with self._lock:
            return self._reserved

    def remaining_cost(self, excluding: float = 0.0) -> float:
        """What a call may still spend: the tighter of the run cap and the day cap, never below zero.

        The money already spent and the reservations of the other calls in flight are taken off. ``excluding`` is the
        caller's own reservation, which is not "another call".
        """
        with self._lock:
            held = max(self._reserved - excluding, 0.0)
            left = self.max_cost_usd - self._spent - held
            if self.max_cost_usd_per_day is not None:
                left = min(left, self.max_cost_usd_per_day - self.day_spent - self._spent - held)
            return max(left, 0.0)

    def begin_call(self, estimate: float = 0.0) -> float:
        """Reserve one call and its estimated cost, or raise BudgetExceeded. Returns the reservation for ``settle``."""
        with self._lock:
            if self._calls >= self.max_calls:
                raise BudgetExceeded("calls", self.max_calls, self._calls)
            committed = self._spent + self._reserved
            if committed + estimate > self.max_cost_usd:
                raise BudgetExceeded("run", self.max_cost_usd, committed, estimate)
            day = self.max_cost_usd_per_day
            if day is not None and self.day_spent + committed + estimate > day:
                raise BudgetExceeded("day", day, self.day_spent + committed, estimate)
            self._calls += 1
            self._reserved += estimate
            return estimate

    def settle(self, reserved: float, actual: float) -> None:
        """Replace a reservation by what the call really cost."""
        with self._lock:
            self._reserved = max(self._reserved - reserved, 0.0)
            self._spent += actual

    def add_cost(self, amount: float) -> None:
        with self._lock:
            self._spent += amount


class CircuitBreaker:
    """Opens a backend after ``threshold`` backend faults in a row. Any answer from the backend resets the count.

    An open circuit stays open for the rest of the run. The caller then skips the backend and uses its fallbacks.
    ``trip=True`` opens it at once (a usage limit will not clear by retrying).

    It also keeps, per backend, the cause of its opening: the text the caller gives with the fault that opens it. The
    cause is stored under the same lock and in the same step as the opening, so a call that sees a circuit open
    always sees its cause (the caller cleans the text for people before it passes it; see ``backend_error_text``).
    """

    def __init__(self, threshold: int) -> None:
        self.threshold = threshold
        self._failures: dict[str, int] = {}
        self._open: list[str] = []
        self._causes: dict[str, str] = {}
        self._lock = threading.Lock()

    def is_open(self, backend: str) -> bool:
        with self._lock:
            return backend in self._open

    def open_backends(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._open)

    def cause(self, backend: str) -> str | None:
        """What the backend said when it opened the circuit, or None (it is not open, or no text was given)."""
        with self._lock:
            return self._causes.get(backend)

    def causes(self) -> dict[str, str]:
        """The cause of each open circuit that has one, in the order the circuits opened."""
        with self._lock:
            return {backend: self._causes[backend] for backend in self._open if backend in self._causes}

    def record(self, backend: str, ok: bool, *, trip: bool = False, cause: str | None = None) -> bool:
        """Note one request's outcome (``ok`` False = a backend fault). True only for the fault that opens the circuit.

        ``cause`` is the text for people about this fault; it is kept only when this fault opens the circuit."""
        with self._lock:
            if ok:
                self._failures[backend] = 0
                return False
            if backend in self._open:
                return False
            self._failures[backend] = self._failures.get(backend, 0) + 1
            if trip or self._failures[backend] >= self.threshold:
                if cause:
                    self._causes[backend] = cause
                self._open.append(backend)
                return True
            return False
