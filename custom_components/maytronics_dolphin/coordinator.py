"""Poll robot ``PS_State`` and optional GATT diagnostics."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .config_params import CleanMode, PSState, ps_state_matches_power_command, ps_state_implies_power_on
from .connection import DolphinBleConnection
from .const import DOMAIN, OPT_STATE_POLL_SEC
from .const import (
    OPT_RESPONSIVE_MODE,
    POWER_CONFIRM_ATTEMPTS,
    POWER_CONFIRM_DELAY_SEC,
    POWER_CONFIRM_INITIAL_DELAY_SEC,
    RESPONSIVE_ACTIVE_FULL_POLL_EVERY,
    RESPONSIVE_ACTIVE_POLL_SEC,
    RESPONSIVE_IDLE_FULL_POLL_EVERY,
    RESPONSIVE_IDLE_POLL_SEC,
)
from .options import get_integration_options
from .status_params import (
    CleaningSurface,
    InternalParamsSnapshot,
    WorkingStatus,
    infer_cleaning_surface,
)
from .status_tracker import WorkingStatusTracker

_LOGGER = logging.getLogger(__name__)


class DolphinCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Periodic ``ConfigParamsRead`` (PS_State) + best-effort ``fffc``/``fffd`` reads."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DolphinBleConnection,
        entry: ConfigEntry,
    ) -> None:
        poll_sec = int(get_integration_options(entry)[OPT_STATE_POLL_SEC])
        if get_integration_options(entry).get(OPT_RESPONSIVE_MODE):
            interval = timedelta(seconds=RESPONSIVE_IDLE_POLL_SEC)
        else:
            interval = None if poll_sec <= 0 else timedelta(seconds=poll_sec)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=interval,
        )
        self._session = session
        self._entry = entry
        self._responsive_tick = 0
        self._working_tracker = WorkingStatusTracker()
        self._force_full_poll = False
        self._fresh_ps_read = False
        self._settings_lock = asyncio.Lock()
        self._settings_task_running = False

    def _responsive_enabled(self) -> bool:
        return bool(get_integration_options(self._entry).get(OPT_RESPONSIVE_MODE, False))

    def _merge_poll(
        self,
        prev: dict[str, Any],
        *,
        ps: PSState | None,
        clean_mode: CleanMode | None,
        cycle_time_minutes: int | None,
        gatt_working: WorkingStatus | None,
        internal: InternalParamsSnapshot | None,
        fffc_raw: bytes | None,
        fffd_raw: bytes | None,
    ) -> dict[str, Any]:
        """Keep last good values when a read fails — failed read is not ``off``."""
        from .status_params import parse_get_status_working, resolve_working_status

        prev_ps: PSState | None = prev.get("ps_state")
        if ps is None and prev_ps is not None and not self._fresh_ps_read:
            ps = prev_ps
            ps_poll_ok = False
        else:
            ps_poll_ok = ps is not None

        if clean_mode is None:
            clean_mode = prev.get("clean_mode")
        clean_mode_poll_ok = clean_mode is not None

        if cycle_time_minutes is None:
            cycle_time_minutes = prev.get("cycle_time_minutes")
        cycle_time_poll_ok = cycle_time_minutes is not None

        internal_fresh = internal is not None
        if internal is None:
            internal = prev.get("internal_snapshot")
        internal_poll_ok = internal_fresh

        gatt_fresh = gatt_working is not None
        if gatt_working is None and fffc_raw:
            gatt_working = parse_get_status_working(bytes(fffc_raw))
            gatt_fresh = gatt_working is not None

        # Never treat a cached fffc/internal frame as a live working-status read.
        # That kept at_work stuck for hours after BLE dropped mid-cycle.
        raw_working = resolve_working_status(
            ps,
            gatt_working if gatt_fresh else None,
            internal if internal_fresh else None,
        )
        surface = infer_cleaning_surface(
            ps, clean_mode, internal, working=raw_working
        )

        prev_surface: CleaningSurface | None = prev.get("cleaning_surface")
        if surface in (None, CleaningSurface.UNAVAILABLE, CleaningSurface.UNKNOWN):
            if (
                ps is not None
                and ps != PSState.OFF
                and prev_surface
                in (
                    CleaningSurface.FLOOR,
                    CleaningSurface.WALL,
                    CleaningSurface.WATERLINE,
                )
            ):
                surface = prev_surface

        if surface is None and prev_surface is not None:
            surface = prev_surface

        return {
            "ps_state": ps,
            "ps_poll_ok": ps_poll_ok,
            "clean_mode": clean_mode,
            "clean_mode_poll_ok": clean_mode_poll_ok,
            "cycle_time_minutes": cycle_time_minutes,
            "cycle_time_poll_ok": cycle_time_poll_ok,
            "cleaning_surface": surface,
            "internal_poll_ok": internal_poll_ok,
            "internal_snapshot": internal,
            "status_fffc_hex": fffc_raw.hex() if fffc_raw else prev.get("status_fffc_hex"),
            "internal_fffd_hex": fffd_raw.hex() if fffd_raw else prev.get("internal_fffd_hex"),
            "_raw_working": raw_working,
            "_gatt_working": gatt_working,
            "get_status_hex": self._session.last_get_status_hex or prev.get("get_status_hex"),
            "internal_hex": (
                self._session.last_internal_hex
                if internal_fresh
                else prev.get("internal_hex")
            ),
            "internal_read_at": (
                dt_util.utcnow().isoformat()
                if internal_fresh
                else prev.get("internal_read_at")
            ),
            "settings": prev.get("settings") or {},
            "settings_read_at": prev.get("settings_read_at"),
        }

    def _finalize_payload(
        self,
        payload: dict[str, Any],
        *,
        raw_working: WorkingStatus | None = None,
        update_tracker: bool = True,
    ) -> dict[str, Any]:
        if "_raw_working" in payload:
            raw_working = payload.pop("_raw_working")
        payload.pop("_gatt_working", None)
        ps: PSState | None = payload.get("ps_state")
        if update_tracker:
            stable = self._working_tracker.update(
                raw_working,
                ps,
                cycle_minutes=payload.get("cycle_time_minutes"),
            )
            payload["working_status_raw"] = raw_working
        else:
            stable = self._working_tracker.stable
            payload.setdefault("working_status_raw", None)
        payload["working_status"] = stable
        payload["working_status_held"] = self._working_tracker.is_held
        if ps is not None and ps != PSState.OFF:
            payload["cleaning_surface"] = infer_cleaning_surface(
                ps,
                payload.get("clean_mode"),
                payload.get("internal_snapshot"),
                working=stable,
            )
        return payload

    async def _async_update_data(self) -> dict[str, Any]:
        prev = self.data or {}

        if self._session.command_active:
            _LOGGER.debug("Maytronics Dolphin: deferring status poll (command active)")
            return self._finalize_payload(dict(prev), update_tracker=False)

        prev_ps: PSState | None = prev.get("ps_state")
        prev_clean: CleanMode | None = prev.get("clean_mode")

        force_full = self._force_full_poll
        self._force_full_poll = False
        fresh_ps = self._fresh_ps_read
        self._fresh_ps_read = False

        if self._responsive_enabled() and not force_full:
            self._responsive_tick += 1
            prev_active = prev_ps is not None and prev_ps != PSState.OFF
            self.update_interval = timedelta(
                seconds=RESPONSIVE_ACTIVE_POLL_SEC
                if prev_active
                else RESPONSIVE_IDLE_POLL_SEC
            )
            full_every = (
                RESPONSIVE_ACTIVE_FULL_POLL_EVERY
                if prev_active
                else RESPONSIVE_IDLE_FULL_POLL_EVERY
            )
            should_full_poll = (self._responsive_tick % full_every) == 0 or prev_ps is None
            if not should_full_poll:
                try:
                    ps = await self._session.async_read_ps_state(
                        timeout=2.8, pre_write_delay=0.1
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "Maytronics Dolphin responsive PS_State read failed: %s", err
                    )
                    ps = None

                if ps is not None and ((ps == PSState.OFF) != (prev_ps == PSState.OFF)):
                    should_full_poll = True
                else:
                    merged = self._merge_poll(
                        prev,
                        ps=ps,
                        clean_mode=prev_clean,
                        cycle_time_minutes=prev.get("cycle_time_minutes"),
                        gatt_working=None,
                        internal=None,
                        fffc_raw=None,
                        fffd_raw=None,
                    )
                    return self._finalize_payload(merged, update_tracker=True)

        try:
            (
                ps,
                clean_mode,
                cycle_time_minutes,
                gatt_working,
                internal,
                fffc_raw,
                fffd_raw,
            ) = await self._session.async_poll_robot_state()
            merged = self._merge_poll(
                prev,
                ps=ps,
                clean_mode=clean_mode,
                cycle_time_minutes=cycle_time_minutes,
                gatt_working=gatt_working,
                internal=internal,
                fffc_raw=fffc_raw,
                fffd_raw=fffd_raw,
            )
            result = self._finalize_payload(merged)
            if (
                ps is not None
                and self.settings_stale()
                and not self._settings_task_running
                and not self._session.command_active
            ):
                result["settings_read_at"] = dt_util.utcnow().isoformat()
                self._settings_task_running = True

                async def _bg() -> None:
                    try:
                        await self.async_refresh_settings()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("settings refresh failed: %s", err)
                    finally:
                        self._settings_task_running = False

                self.hass.async_create_task(_bg())
            return result
        except Exception as err:  # noqa: BLE001 — keep last values
            _LOGGER.debug("Maytronics Dolphin coordinator update failed: %s", err)
            merged = self._merge_poll(
                prev,
                ps=None,
                clean_mode=None,
                cycle_time_minutes=None,
                gatt_working=None,
                internal=None,
                fffc_raw=None,
                fffd_raw=None,
            )
            merged["ps_poll_ok"] = False
            merged["clean_mode_poll_ok"] = False
            merged["cycle_time_poll_ok"] = False
            merged["internal_poll_ok"] = False
            return self._finalize_payload(merged, raw_working=None)

    async def async_force_full_refresh(self) -> None:
        """Immediate full robot poll (bypasses responsive PS-only shortcut)."""
        self._force_full_poll = True
        await self.async_refresh()

    SETTINGS_MAX_AGE = timedelta(hours=6)

    async def async_refresh_settings(self) -> None:
        """Read climbing/delay/weekly timer/RTC/firmware/features and publish them.

        A failed or empty read still stamps the time so a down robot is not
        retried on every status poll.
        """
        async with self._settings_lock:
            try:
                settings = await self._session.async_read_settings()
            except Exception:
                data = dict(self.data or {})
                data["settings_read_at"] = dt_util.utcnow().isoformat()
                self.async_set_updated_data(data)
                raise
            data = dict(self.data or {})
            data["settings_read_at"] = dt_util.utcnow().isoformat()
            if settings:
                merged = dict(data.get("settings") or {})
                merged.update({k: v for k, v in settings.items() if v is not None})
                data["settings"] = merged
            self.async_set_updated_data(data)

    def settings_stale(self) -> bool:
        ts = (self.data or {}).get("settings_read_at")
        if not ts:
            return True
        parsed = dt_util.parse_datetime(ts)
        return parsed is None or dt_util.utcnow() - parsed > self.SETTINGS_MAX_AGE

    async def async_refresh_until_power(
        self,
        expected_on: bool,
        *,
        attempts: int = POWER_CONFIRM_ATTEMPTS,
        delay_sec: float = POWER_CONFIRM_DELAY_SEC,
    ) -> bool:
        """Poll PS_State until it matches power command (lightweight — no full GATT sweep)."""
        prev = self.data or {}
        for attempt in range(max(1, attempts)):
            if attempt == 0:
                await asyncio.sleep(POWER_CONFIRM_INITIAL_DELAY_SEC)
            elif attempt > 0:
                await asyncio.sleep(delay_sec)
            try:
                ps = await self._session.async_read_ps_state(
                    timeout=2.5,
                    pre_write_delay=0.1,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Maytronics Dolphin power confirm read failed: %s", err)
                ps = None
            if ps is None:
                continue
            if ps_state_matches_power_command(ps, expect_on=expected_on):
                merged = self._merge_poll(
                    prev,
                    ps=ps,
                    clean_mode=prev.get("clean_mode"),
                    cycle_time_minutes=prev.get("cycle_time_minutes"),
                    gatt_working=None,
                    internal=None,
                    fffc_raw=None,
                    fffd_raw=None,
                )
                self.async_set_updated_data(self._finalize_payload(merged))
                return True
            prev = self.data or prev
        return False
