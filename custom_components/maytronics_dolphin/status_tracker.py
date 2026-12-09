"""Stabilize ``working_status`` so brief BLE read gaps do not flap to ``unknown``."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config_params import PSState
from .const import (
    WORKING_STATUS_AT_WORK_HOLD_SEC,
    WORKING_STATUS_CYCLE_GRACE_SEC,
    WORKING_STATUS_DEFAULT_CYCLE_MIN,
    WORKING_STATUS_FINISHED_HOLD_SEC,
)
from .status_params import WorkingStatus


@dataclass
class WorkingStatusTracker:
    """Hold last confirmed working status through BLE gaps, but not past the cycle."""

    stable: WorkingStatus | None = None
    last_confirmed_monotonic: float = 0.0
    at_work_since_monotonic: float = 0.0
    miss_streak: int = 0

    def _at_work_limit_sec(self, cycle_minutes: int | None) -> float:
        minutes = cycle_minutes if cycle_minutes and cycle_minutes > 0 else WORKING_STATUS_DEFAULT_CYCLE_MIN
        return float(minutes * 60 + WORKING_STATUS_CYCLE_GRACE_SEC)

    def update(
        self,
        raw: WorkingStatus | None,
        ps: PSState | None,
        *,
        cycle_minutes: int | None = None,
        now: float | None = None,
    ) -> WorkingStatus | None:
        """Return stable working status for entities/automations."""
        ts = time.monotonic() if now is None else now

        if ps == PSState.OFF:
            self.stable = None
            self.last_confirmed_monotonic = 0.0
            self.at_work_since_monotonic = 0.0
            self.miss_streak = 0
            return None

        if ps == PSState.HOLD:
            self.stable = WorkingStatus.FINISHED
            self.last_confirmed_monotonic = ts
            self.at_work_since_monotonic = 0.0
            self.miss_streak = 0
            return WorkingStatus.FINISHED

        if raw is not None and raw != WorkingStatus.UNKNOWN:
            if raw == WorkingStatus.AT_WORK:
                if self.stable != WorkingStatus.AT_WORK or not self.at_work_since_monotonic:
                    self.at_work_since_monotonic = ts
                limit = self._at_work_limit_sec(cycle_minutes)
                started = self.at_work_since_monotonic or ts
                if ts - started > limit:
                    self.stable = WorkingStatus.FINISHED
                    self.last_confirmed_monotonic = ts
                    self.at_work_since_monotonic = 0.0
                    self.miss_streak = 0
                    return WorkingStatus.FINISHED
            else:
                self.at_work_since_monotonic = 0.0
            self.stable = raw
            self.last_confirmed_monotonic = ts
            self.miss_streak = 0
            return raw

        self.miss_streak += 1

        if self.stable == WorkingStatus.AT_WORK:
            started = self.at_work_since_monotonic or self.last_confirmed_monotonic
            if started and ts - started > self._at_work_limit_sec(cycle_minutes):
                self.stable = WorkingStatus.FINISHED
                self.at_work_since_monotonic = 0.0
                return WorkingStatus.FINISHED
            return self.stable

        if self.stable == WorkingStatus.FINISHED:
            age = ts - self.last_confirmed_monotonic if self.last_confirmed_monotonic else 0.0
            if age > float(WORKING_STATUS_FINISHED_HOLD_SEC):
                self.stable = None
                return None
            return self.stable

        if self.stable is not None:
            age = ts - self.last_confirmed_monotonic if self.last_confirmed_monotonic else 0.0
            if age > float(WORKING_STATUS_AT_WORK_HOLD_SEC):
                self.stable = None
                return None
            return self.stable

        return None

    @property
    def is_held(self) -> bool:
        return self.miss_streak > 0 and self.stable is not None
