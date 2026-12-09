"""BLE client for Maytronics Dolphin — short sessions (connect, work, disconnect).

Holding an idle GATT link wedges some robots (BT LED stays on, unit frozen until
power cycle). We release the link after every command and poll.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .ble import _noop_notify, async_resolve_ble_device
from .config_params import (
    CONFIG_PARAMS_CMD_CYCLE_TIME,
    CONFIG_PARAMS_CMD_PS_STATE,
    CONFIG_PARAMS_CMD_WORKING_CLEAN_MODE,
    SETTINGS_COMMANDS,
    SETTINGS_KEYS,
    CleanMode,
    PSState,
    build_config_params_read_request,
    build_config_params_write,
    build_config_params_write_cycle_time,
    config_params_payload_parser,
    decode_settings_payload,
    parse_config_params_clean_mode,
    parse_config_params_cycle_time_minutes,
    parse_config_params_ps_state,
    parse_config_params_write_ack,
)

_T = TypeVar("_T")
from .const import (
    COMMAND_CHAR_UUID,
    CONFIG_PARAMS_READ_UUID,
    CONFIG_PARAMS_WRITE_UUID,
    DATA_BLE_COMMAND_WAITERS,
    DATA_BLE_CONNECT_LOCK,
    DATA_BLE_SESSION,
    DOMAIN,
    GET_STATUS_READ_UUID,
    INTERNAL_PARAMS_READ_UUID,
    OPT_BLE_KEEPALIVE_SEC,
    OPT_BLE_PERSISTENT_SESSION,
    OPT_DIAGNOSTIC_PROBE,
    WORKING_STATUS_RETRY_DELAY_SEC,
)
from .status_params import (
    InternalParamsSnapshot,
    WorkingStatus,
    build_get_status_read_request,
    build_internal_params_read_request,
    parse_get_status_working,
    parse_internal_params_snapshot,
)
from .options import get_integration_options

_LOGGER = logging.getLogger(__name__)

_PS_READ_PER_STRATEGY_TIMEOUT = 2.5
_PS_FAIL_LOG_INTERVAL_SEC = 300.0
# Keep poll strategies short — long multi-strategy reads block Power on proxies.
_PS_MAX_STRATEGIES = 2
_GATT_READ_PROBE_TIMEOUT = 4.0
# HA/ESPHome proxy path often cancels ~20s; fail faster and retry with a fresh ad.
_COMMAND_SEND_TIMEOUT = 45.0
# MyDolphin APK writePacketRetryHelper: waitIdle(300) then waitFixedTime(300).
_APK_NOTIFY_SETTLE_SEC = 0.30
_APK_POST_WRITE_SEC = 0.30
# APK writePacket(..., retries=5).
_APK_WRITE_MAX_ATTEMPTS = 5
# Confirm power on the same GATT session (no reconnect per attempt).
_POWER_SAME_SESSION_ATTEMPTS = 6
_POWER_SAME_SESSION_DELAY_SEC = 0.45


class _PsFailLogThrottle:
    last_monotonic: float = 0.0


def _throttled_ps_fail_warning(message: str) -> None:
    now = time.monotonic()
    if now - _PsFailLogThrottle.last_monotonic >= _PS_FAIL_LOG_INTERVAL_SEC:
        _PsFailLogThrottle.last_monotonic = now
        _LOGGER.warning("%s", message)


class DolphinBleConnection:
    """Connect only for each operation, then disconnect so the robot can run."""

    def __init__(self, hass: HomeAssistant, address: str, entry_id: str) -> None:
        self.hass = hass
        self.address = address
        self._entry_id = entry_id
        self._lock = asyncio.Lock()
        self._command_waiters = 0
        self._client: BleakClientWithServiceCache | None = None
        self._shutting_down = False
        self.last_get_status_hex: str | None = None
        self.last_internal_hex: str | None = None

    @property
    def command_active(self) -> bool:
        """True while a user/service BLE command is queued or running."""
        return self._command_pending()

    def mark_shutting_down(self) -> None:
        self._shutting_down = True

    @property
    def is_connected(self) -> bool:
        c = self._client
        return c is not None and c.is_connected

    def _options(self) -> dict[str, int | bool]:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return {}
        return get_integration_options(entry)

    def _persistent_session(self) -> bool:
        return bool(self._options().get(OPT_BLE_PERSISTENT_SESSION))

    async def _release_after_operation_locked(self, *, force: bool = False) -> None:
        """Disconnect after an operation unless persistent session is enabled."""
        if force or not self._persistent_session():
            await self._disconnect_locked()

    async def async_disconnect(self) -> None:
        self._shutting_down = True
        async with self._lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        if self._client is None:
            return
        try:
            if self._client.is_connected:
                await self._client.disconnect()
                _LOGGER.debug("Maytronics Dolphin: BLE released")
        except BleakError:
            _LOGGER.debug("disconnect raised BleakError (ignored)", exc_info=True)
        self._client = None

    def _domain_connect_lock(self) -> asyncio.Lock:
        """One GATT connect/write at a time across all Dolphin entries (proxy slots)."""
        root = self.hass.data.setdefault(DOMAIN, {})
        lock = root.get(DATA_BLE_CONNECT_LOCK)
        if lock is None:
            lock = asyncio.Lock()
            root[DATA_BLE_CONNECT_LOCK] = lock
        return lock

    def _domain_command_pending(self) -> bool:
        """True if any Dolphin entry has a user command waiting/running."""
        root = self.hass.data.get(DOMAIN, {})
        return int(root.get(DATA_BLE_COMMAND_WAITERS, 0) or 0) > 0

    def _bump_domain_command_waiters(self, delta: int) -> None:
        root = self.hass.data.setdefault(DOMAIN, {})
        root[DATA_BLE_COMMAND_WAITERS] = max(
            0, int(root.get(DATA_BLE_COMMAND_WAITERS, 0) or 0) + delta
        )

    def _command_pending(self) -> bool:
        """True while *this* entry has a command in flight (not other entries)."""
        return self._command_waiters > 0

    async def _ensure_connected_locked(
        self, *, urgent: bool = False
    ) -> BleakClientWithServiceCache:
        if self._shutting_down:
            raise HomeAssistantError("Maytronics Dolphin BLE is shutting down")
        if self._client is not None and self._client.is_connected:
            return self._client

        # Background polls must not sit in multi-minute connect retries while Power waits.
        if not urgent and self._command_waiters > 0:
            raise HomeAssistantError("BLE command pending — poll deferred")

        await self._disconnect_locked()

        async def _resolve() -> Any:
            return await async_resolve_ble_device(self.hass, self.address)

        ble_device = await _resolve()
        # Keep connect attempts short — long bleak retries hold the domain lock and
        # starve status polls (no BT LED) until they finish or HA is restarted.
        timeout = 12.0 if urgent else 8.0
        max_attempts = 3 if urgent else 2
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                name=ble_device.name or self.address,
                timeout=timeout,
                max_attempts=max_attempts,
                use_services_cache=True,
                ble_device_callback=_resolve,
            )
        except TypeError:
            # Older bleak-retry-connector without newer kwargs.
            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                name=ble_device.name or self.address,
                timeout=timeout,
            )
        if not client.is_connected:
            raise HomeAssistantError("Failed to connect over BLE")
        self._client = client
        mode = "persistent" if self._persistent_session() else "ephemeral"
        _LOGGER.info(
            "Maytronics Dolphin: BLE connected (%s via %s, %s)",
            getattr(ble_device, "address", self.address),
            getattr(ble_device, "name", None) or "?",
            mode,
        )
        return self._client

    async def async_release_ble_link(self) -> None:
        """Drop GATT if held (frees robot when link was wedged)."""
        if self._shutting_down:
            return
        try:
            async with self._lock:
                await self._disconnect_locked()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("release BLE: %s", err)

    async def _write_command_char_locked(
        self,
        client: BleakClient,
        payload: bytes,
        char_uuid: str,
        *,
        pre_write_delay: float | None = None,
        post_write_delay: float | None = None,
        stop_notify: bool = True,
    ) -> None:
        """Write FFF0/FFF8 like MyDolphin APK ``writePacketRetryHelper``.

        APK order (non-Plus ``BLEManager``):
        1. ``setCharacteristicNotification(true)`` + CCCD write
        2. ``waitIdle(300)`` — wait for GATT busy clear
        3. ``writeCharacteristic`` with ``WRITE_TYPE_DEFAULT`` (with response)
        4. ``waitFixedTime(300)``
        Up to 5 attempts if the link is not ready.
        """
        settle = (
            _APK_NOTIFY_SETTLE_SEC if pre_write_delay is None else pre_write_delay
        )
        after = _APK_POST_WRITE_SEC if post_write_delay is None else post_write_delay
        last_err: Exception | None = None
        for attempt in range(1, _APK_WRITE_MAX_ATTEMPTS + 1):
            try:
                try:
                    await client.start_notify(char_uuid, _noop_notify)
                except BleakError:
                    # Already subscribed from an earlier attempt / same session.
                    _LOGGER.debug(
                        "start_notify before command (ignored)", exc_info=True
                    )
                await asyncio.sleep(settle)
                # WRITE_TYPE_DEFAULT == 2 → Bleak response=True
                await client.write_gatt_char(char_uuid, payload, response=True)
                await asyncio.sleep(after)
                if stop_notify:
                    try:
                        await client.stop_notify(char_uuid)
                    except BleakError:
                        _LOGGER.debug(
                            "stop_notify after command (ignored)", exc_info=True
                        )
                return
            except BleakError as err:
                last_err = err
                _LOGGER.warning(
                    "Maytronics Dolphin FFF8 write attempt %s/%s failed: %s",
                    attempt,
                    _APK_WRITE_MAX_ATTEMPTS,
                    err,
                )
                await asyncio.sleep(0.15 * attempt)
        assert last_err is not None
        raise last_err

    async def async_send_gatt_packet(
        self,
        payload: bytes,
        char_uuid: str,
        *,
        pre_write_delay: float | None = None,
        post_write_delay: float | None = None,
    ) -> None:
        """Write ``BTCommand`` frames to FFF8 (non-Plus MyDolphin notify+write path)."""
        self._command_waiters += 1
        self._bump_domain_command_waiters(1)
        try:
            await asyncio.wait_for(
                self._send_gatt_under_domain_lock(
                    payload,
                    char_uuid,
                    pre_write_delay=pre_write_delay,
                    post_write_delay=post_write_delay,
                ),
                timeout=_COMMAND_SEND_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise HomeAssistantError(
                "Timed out sending command (BLE busy — try again in a few seconds)"
            ) from err
        finally:
            self._command_waiters = max(0, self._command_waiters - 1)
            self._bump_domain_command_waiters(-1)

    async def _send_gatt_under_domain_lock(
        self,
        payload: bytes,
        char_uuid: str,
        *,
        pre_write_delay: float | None,
        post_write_delay: float | None,
    ) -> None:
        async with self._domain_connect_lock():
            await self._send_gatt_packet_locked(
                payload,
                char_uuid,
                pre_write_delay=pre_write_delay,
                post_write_delay=post_write_delay,
            )

    async def async_send_power_command(self, *, turn_on: bool) -> PSState | None:
        """STARTUP/SHUTDOWN + PS_State confirm on **one** GATT session.

        Avoids the old path (connect→write→disconnect)×N confirms that took ~120s
        on ESPHome proxies.
        """
        from .protocol import BTCommandType, build_bt_command_19

        payload = build_bt_command_19(
            BTCommandType.STARTUP if turn_on else BTCommandType.SHUTDOWN
        )
        label = "STARTUP" if turn_on else "SHUTDOWN"
        _LOGGER.info("Maytronics Dolphin %s → fff8: %s", label, payload.hex())

        self._command_waiters += 1
        self._bump_domain_command_waiters(1)
        try:
            # Timeout wraps the lock so a wedged connect cannot hold it forever.
            await asyncio.wait_for(
                self._power_command_under_domain_lock(payload, turn_on=turn_on),
                timeout=_COMMAND_SEND_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise HomeAssistantError(
                "Timed out sending power command (BLE busy — try again)"
            ) from err
        finally:
            self._command_waiters = max(0, self._command_waiters - 1)
            self._bump_domain_command_waiters(-1)

        return getattr(self, "_last_power_confirm_ps", None)

    async def _power_command_under_domain_lock(
        self, payload: bytes, *, turn_on: bool
    ) -> None:
        async with self._domain_connect_lock():
            await self._power_command_session_locked(payload, turn_on=turn_on)

    async def _power_command_session_locked(
        self, payload: bytes, *, turn_on: bool
    ) -> None:
        from .config_params import ps_state_matches_power_command

        self._last_power_confirm_ps = None
        async with self._lock:
            try:
                client = await self._ensure_connected_locked(urgent=True)
                # Keep FFF8 notify armed for the whole power session (APK leaves it on).
                await self._write_command_char_locked(
                    client,
                    payload,
                    COMMAND_CHAR_UUID,
                    stop_notify=False,
                )
                for attempt in range(_POWER_SAME_SESSION_ATTEMPTS):
                    await asyncio.sleep(_POWER_SAME_SESSION_DELAY_SEC)
                    ps = await self._read_ps_state_locked(
                        client,
                        timeout=2.5,
                        pre_write_delay=0.1,
                        abort_if_command_pending=False,
                    )
                    if ps is not None and ps_state_matches_power_command(
                        ps, expect_on=turn_on
                    ):
                        self._last_power_confirm_ps = ps
                        _LOGGER.info(
                            "Maytronics Dolphin power confirm OK (%s) attempt %s",
                            ps.name,
                            attempt + 1,
                        )
                        return
                _LOGGER.warning(
                    "Maytronics Dolphin power command sent but PS_State did not confirm"
                )
            except BleakError as err:
                await self._release_after_operation_locked(force=True)
                raise HomeAssistantError(f"BLE error: {err}") from err
            finally:
                try:
                    if self._client is not None and self._client.is_connected:
                        await self._client.stop_notify(COMMAND_CHAR_UUID)
                except BleakError:
                    _LOGGER.debug(
                        "stop_notify after power session (ignored)", exc_info=True
                    )
                await self._release_after_operation_locked()

    async def _send_gatt_packet_locked(
        self,
        payload: bytes,
        char_uuid: str,
        *,
        pre_write_delay: float | None,
        post_write_delay: float | None,
    ) -> None:
        async with self._lock:
            try:
                client = await self._ensure_connected_locked(urgent=True)
                await self._write_command_char_locked(
                    client,
                    payload,
                    char_uuid,
                    pre_write_delay=pre_write_delay,
                    post_write_delay=post_write_delay,
                )
            except BleakError as err:
                await self._release_after_operation_locked(force=True)
                raise HomeAssistantError(f"BLE error: {err}") from err
            finally:
                await self._release_after_operation_locked()

    async def _read_config_params_notify_once(
        self,
        client: BleakClient,
        notify_uuid: str,
        write_uuid: str,
        payload: bytes,
        parser: Callable[[bytes], _T | None],
        *,
        timeout: float,
        pre_write_delay: float,
        write_with_response: bool = True,
        abort_if_command_pending: bool = False,
    ) -> _T | None:
        acc = bytearray()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[_T] = loop.create_future()

        def _handler(_sender: Any, data: bytearray) -> None:
            acc.extend(data)
            parsed = parser(bytes(acc))
            if parsed is not None and not fut.done():
                fut.set_result(parsed)

        await client.start_notify(notify_uuid, _handler)
        try:
            if abort_if_command_pending and self._command_pending():
                return None
            await asyncio.sleep(pre_write_delay)
            if abort_if_command_pending and self._command_pending():
                return None
            await client.write_gatt_char(
                write_uuid, payload, response=write_with_response
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            try:
                await client.stop_notify(notify_uuid)
            except BleakError:
                _LOGGER.debug("stop_notify after PS read (ignored)", exc_info=True)

    async def _read_status_probe_locked(
        self, client: BleakClient
    ) -> tuple[bytes | None, bytes | None]:
        ffc: bytes | None = None
        ffd: bytes | None = None
        try:
            raw = await asyncio.wait_for(
                client.read_gatt_char(GET_STATUS_READ_UUID),
                timeout=_GATT_READ_PROBE_TIMEOUT,
            )
            ffc = bytes(raw) if raw else None
        except (BleakError, asyncio.TimeoutError):
            _LOGGER.debug("GATT read fffc failed", exc_info=True)
        try:
            raw = await asyncio.wait_for(
                client.read_gatt_char(INTERNAL_PARAMS_READ_UUID),
                timeout=_GATT_READ_PROBE_TIMEOUT,
            )
            ffd = bytes(raw) if raw else None
        except (BleakError, asyncio.TimeoutError):
            _LOGGER.debug("GATT read fffd failed", exc_info=True)
        return (ffc, ffd)

    def _config_params_strategies(
        self, command_code: int
    ) -> list[tuple[str, str, bytes, str, bool]]:
        req = build_config_params_read_request(command_code)
        all_s: list[tuple[str, str, bytes, str, bool]] = [
            (
                CONFIG_PARAMS_READ_UUID,
                CONFIG_PARAMS_READ_UUID,
                req,
                "notify=fffa write=fffa rsp=True",
                True,
            ),
            (
                CONFIG_PARAMS_READ_UUID,
                CONFIG_PARAMS_WRITE_UUID,
                req,
                "notify=fffa write=fff9 rsp=True",
                True,
            ),
            (
                CONFIG_PARAMS_READ_UUID,
                CONFIG_PARAMS_READ_UUID,
                req,
                "notify=fffa write=fffa rsp=False",
                False,
            ),
            (
                CONFIG_PARAMS_READ_UUID,
                CONFIG_PARAMS_WRITE_UUID,
                req,
                "notify=fffa write=fff9 rsp=False",
                False,
            ),
        ]
        return all_s[:_PS_MAX_STRATEGIES]

    async def _read_config_params_locked(
        self,
        client: BleakClient,
        command_code: int,
        parser: Callable[[bytes], _T | None],
        log_label: str,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
        warn_on_fail: bool = True,
        abort_if_command_pending: bool = False,
    ) -> _T | None:
        per = timeout if timeout is not None else _PS_READ_PER_STRATEGY_TIMEOUT
        for notify_u, write_u, payload, label, rsp in self._config_params_strategies(
            command_code
        ):
            if abort_if_command_pending and self._command_pending():
                _LOGGER.debug("%s read aborted (command pending)", log_label)
                return None
            try:
                got = await self._read_config_params_notify_once(
                    client,
                    notify_u,
                    write_u,
                    payload,
                    parser,
                    timeout=per,
                    pre_write_delay=pre_write_delay,
                    write_with_response=rsp,
                    abort_if_command_pending=abort_if_command_pending,
                )
                if got is not None:
                    _LOGGER.debug("%s read ok (%s)", log_label, label)
                    return got
            except BleakError as err:
                _LOGGER.debug(
                    "%s strategy %s BLE error: %s", log_label, label, err, exc_info=True
                )
                continue
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "%s strategy %s failed: %s", log_label, label, err, exc_info=True
                )
                continue
        if warn_on_fail:
            _throttled_ps_fail_warning(
                f"Maytronics Dolphin: {log_label} read failed (other BLE commands may still work)."
            )
        return None

    async def _read_ps_state_locked(
        self,
        client: BleakClient,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
        abort_if_command_pending: bool = False,
    ) -> PSState | None:
        return await self._read_config_params_locked(
            client,
            CONFIG_PARAMS_CMD_PS_STATE,
            parse_config_params_ps_state,
            "PS_State",
            timeout=timeout,
            pre_write_delay=pre_write_delay,
            abort_if_command_pending=abort_if_command_pending,
        )

    async def _read_clean_mode_locked(
        self,
        client: BleakClient,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
    ) -> CleanMode | None:
        return await self._read_config_params_locked(
            client,
            CONFIG_PARAMS_CMD_WORKING_CLEAN_MODE,
            parse_config_params_clean_mode,
            "Working_Clean_Mode",
            timeout=timeout,
            pre_write_delay=pre_write_delay,
            warn_on_fail=False,
            abort_if_command_pending=True,
        )

    async def _read_cycle_time_locked(
        self,
        client: BleakClient,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
    ) -> int | None:
        return await self._read_config_params_locked(
            client,
            CONFIG_PARAMS_CMD_CYCLE_TIME,
            parse_config_params_cycle_time_minutes,
            "Cycle_Time",
            timeout=timeout,
            pre_write_delay=pre_write_delay,
            warn_on_fail=False,
            abort_if_command_pending=True,
        )

    async def _read_gatt_notify_locked(
        self,
        client: BleakClient,
        notify_uuid: str,
        write_uuid: str,
        payload: bytes,
        parser: Callable[[bytes], _T | None],
        log_label: str,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
        abort_if_command_pending: bool = False,
    ) -> _T | None:
        per = timeout if timeout is not None else _PS_READ_PER_STRATEGY_TIMEOUT
        strategies = (
            (notify_uuid, notify_uuid, True),
            (notify_uuid, CONFIG_PARAMS_WRITE_UUID, True),
            (notify_uuid, notify_uuid, False),
        )
        for notify_u, write_u, rsp in strategies:
            if abort_if_command_pending and self._command_pending():
                _LOGGER.debug("%s read aborted (command pending)", log_label)
                return None
            try:
                got = await self._read_config_params_notify_once(
                    client,
                    notify_u,
                    write_u,
                    payload,
                    parser,
                    timeout=per,
                    pre_write_delay=pre_write_delay,
                    write_with_response=rsp,
                    abort_if_command_pending=abort_if_command_pending,
                )
                if got is not None:
                    _LOGGER.debug("%s read ok (notify=%s write=%s)", log_label, notify_u, write_u)
                    return got
            except BleakError as err:
                _LOGGER.debug("%s BLE error: %s", log_label, err, exc_info=True)
                continue
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s failed: %s", log_label, err, exc_info=True)
                continue
        return None

    async def _read_internal_params_locked(
        self,
        client: BleakClient,
    ) -> InternalParamsSnapshot | None:
        def _capture_internal(data: bytes) -> InternalParamsSnapshot | None:
            parsed = parse_internal_params_snapshot(data)
            if parsed is not None:
                self.last_internal_hex = bytes(data).hex()
            return parsed

        snap = await self._read_gatt_notify_locked(
            client,
            INTERNAL_PARAMS_READ_UUID,
            INTERNAL_PARAMS_READ_UUID,
            build_internal_params_read_request(),
            _capture_internal,
            "InternalParamsRead",
            abort_if_command_pending=True,
        )
        if snap:
            _LOGGER.debug(
                "InternalParams: clean=%s climb=%s phase=%s motor=%s error=%s",
                snap.clean_mode_byte,
                snap.climb_every,
                snap.phase_byte,
                snap.motor_aux,
                snap.dolphin_error,
            )
        return snap

    async def _read_get_status_locked(
        self, client: BleakClient
    ) -> WorkingStatus | None:
        def _capture_status(data: bytes) -> WorkingStatus | None:
            parsed = parse_get_status_working(data)
            if parsed is not None:
                self.last_get_status_hex = bytes(data).hex()
            return parsed

        working = await self._read_gatt_notify_locked(
            client,
            GET_STATUS_READ_UUID,
            GET_STATUS_READ_UUID,
            build_get_status_read_request(),
            _capture_status,
            "GetStatusRead",
            abort_if_command_pending=True,
        )
        if working is not None:
            _LOGGER.debug("GetStatusRead parsed: %s", working)
            return working
        try:
            raw = await asyncio.wait_for(
                client.read_gatt_char(GET_STATUS_READ_UUID),
                timeout=_GATT_READ_PROBE_TIMEOUT,
            )
            if raw:
                plain = parse_get_status_working(bytes(raw))
                if plain is not None:
                    self.last_get_status_hex = bytes(raw).hex()
                    _LOGGER.debug("GetStatusRead plain read: %s (%s)", plain, bytes(raw).hex())
                return plain
        except (BleakError, asyncio.TimeoutError):
            _LOGGER.debug("GetStatusRead plain GATT read failed", exc_info=True)
        return None

    async def async_poll_robot_state(
        self,
    ) -> tuple[
        PSState | None,
        CleanMode | None,
        int | None,
        WorkingStatus | None,
        InternalParamsSnapshot | None,
        bytes | None,
        bytes | None,
    ]:
        """Return raw reads; coordinator merges cache and resolves ``working_status``."""
        if self._command_pending():
            _LOGGER.debug("poll skipped (command active)")
            return (None, None, None, None, None, None, None)
        include_probe = bool(self._options().get(OPT_DIAGNOSTIC_PROBE, False))
        domain_lock = self._domain_connect_lock()
        # Wait briefly for the lock — never skip forever when locked() (that left
        # status polls dead with no BT LED after a stuck Power/connect).
        try:
            await asyncio.wait_for(domain_lock.acquire(), timeout=3.0)
        except TimeoutError:
            _LOGGER.warning(
                "Maytronics Dolphin poll: BLE lock busy >3s — skipping this cycle"
            )
            return (None, None, None, None, None, None, None)
        try:
            if self._command_pending():
                return (None, None, None, None, None, None, None)
            async with self._lock:
                if self._command_pending():
                    return (None, None, None, None, None, None, None)
                try:
                    client = await self._ensure_connected_locked()
                except (BleakError, HomeAssistantError) as err:
                    _LOGGER.warning("Maytronics Dolphin poll: could not connect: %s", err)
                    await self._release_after_operation_locked(force=True)
                    return (None, None, None, None, None, None, None)
                try:
                    ps = await self._read_ps_state_locked(
                        client,
                        abort_if_command_pending=True,
                    )
                    if self._command_pending():
                        return (ps, None, None, None, None, None, None)
                    clean_mode = await self._read_clean_mode_locked(client)
                    if self._command_pending():
                        return (ps, clean_mode, None, None, None, None, None)
                    cycle_time = await self._read_cycle_time_locked(client)
                    if self._command_pending():
                        return (ps, clean_mode, cycle_time, None, None, None, None)
                    internal: InternalParamsSnapshot | None = None
                    gatt_working: WorkingStatus | None = None
                    if ps is not None and ps != PSState.OFF:
                        internal = await self._read_internal_params_locked(client)
                        if self._command_pending():
                            return (ps, clean_mode, cycle_time, None, internal, None, None)
                        gatt_working = await self._read_get_status_locked(client)
                        if gatt_working is None and not self._command_pending():
                            await asyncio.sleep(WORKING_STATUS_RETRY_DELAY_SEC)
                            gatt_working = await self._read_get_status_locked(client)
                            if internal is None and not self._command_pending():
                                internal = await self._read_internal_params_locked(client)
                    if self._command_pending():
                        return (ps, clean_mode, cycle_time, gatt_working, internal, None, None)
                    ffc, ffd = (None, None)
                    if include_probe:
                        ffc, ffd = await self._read_status_probe_locked(client)
                    return (ps, clean_mode, cycle_time, gatt_working, internal, ffc, ffd)
                except BleakError:
                    await self._release_after_operation_locked(force=True)
                    raise
                finally:
                    await self._release_after_operation_locked()
        finally:
            domain_lock.release()

    async def async_read_cycle_time_minutes(self) -> int | None:
        """``ConfigParamsRead`` ``Cycle_Time`` (minutes = ACK × 6)."""
        async with self._domain_connect_lock():
            async with self._lock:
                try:
                    client = await self._ensure_connected_locked()
                except (BleakError, HomeAssistantError) as err:
                    _LOGGER.debug("Cycle_Time read: could not connect: %s", err)
                    await self._release_after_operation_locked(force=True)
                    return None
                try:
                    return await self._read_cycle_time_locked(client)
                except BleakError:
                    await self._release_after_operation_locked(force=True)
                    raise
                finally:
                    await self._release_after_operation_locked()

    async def async_write_cycle_time_minutes(self, minutes: int) -> None:
        """``BLEManager.setCicleTime`` → ``ConfigParamsWrite(cycle_time)`` on FFF9."""
        payload = build_config_params_write_cycle_time(minutes)
        _LOGGER.info(
            "Maytronics Dolphin setCicleTime %s min → fff9: %s",
            minutes,
            payload.hex(),
        )
        await self.async_send_gatt_packet(payload, CONFIG_PARAMS_WRITE_UUID)

    async def async_write_config(
        self, cmd: int, args: list[int], *, style: str = "int"
    ) -> str:
        """Write a ``ConfigParamsWrite`` frame to fff9 and wait briefly for its ACK.

        Returns ``NOERR``, or ``NO_ACK`` when the robot sent none.
        Raises ``HomeAssistantError`` when the robot rejects the write.
        Cycle time for unlisted models does not use this; it stays on
        ``async_write_cycle_time_minutes``.
        """
        payload = build_config_params_write(cmd, args, style=style)
        _LOGGER.info(
            "Maytronics Dolphin config write cmd=%s args=%s → %s",
            cmd,
            args,
            payload.hex(),
        )
        self._command_waiters += 1
        self._bump_domain_command_waiters(1)
        result = "NO_ACK"
        try:
            async with self._domain_connect_lock():
                async with self._lock:
                    try:
                        client = await self._ensure_connected_locked(urgent=True)
                        acc = bytearray()
                        loop = asyncio.get_running_loop()
                        fut: asyncio.Future[str] = loop.create_future()

                        def _handler(_sender: Any, data: bytearray) -> None:
                            acc.extend(data)
                            res = parse_config_params_write_ack(bytes(acc), cmd)
                            if res is not None and not fut.done():
                                fut.set_result(res)

                        try:
                            await client.start_notify(CONFIG_PARAMS_WRITE_UUID, _handler)
                        except BleakError:
                            _LOGGER.debug("start_notify fff9 (ignored)", exc_info=True)
                        await asyncio.sleep(_APK_NOTIFY_SETTLE_SEC)
                        await client.write_gatt_char(
                            CONFIG_PARAMS_WRITE_UUID, payload, response=True
                        )
                        try:
                            result = await asyncio.wait_for(fut, timeout=3.0)
                        except TimeoutError:
                            result = "NO_ACK"
                        try:
                            await client.stop_notify(CONFIG_PARAMS_WRITE_UUID)
                        except BleakError:
                            pass
                    except BleakError as err:
                        await self._release_after_operation_locked(force=True)
                        raise HomeAssistantError(f"BLE error: {err}") from err
                    finally:
                        await self._release_after_operation_locked()
        finally:
            self._command_waiters = max(0, self._command_waiters - 1)
            self._bump_domain_command_waiters(-1)
        _LOGGER.info("Maytronics Dolphin config write cmd=%s ack=%s", cmd, result)
        if result not in ("NOERR", "NO_ACK"):
            raise HomeAssistantError(f"Robot rejected setting (cmd {cmd}): {result}")
        return result

    async def async_read_settings(self) -> dict[str, object]:
        """Read the robot/PSU settings the MyDolphin app shows (one BLE session)."""
        out: dict[str, object] = {}
        async with self._domain_connect_lock():
            async with self._lock:
                try:
                    client = await self._ensure_connected_locked()
                except (BleakError, HomeAssistantError) as err:
                    _LOGGER.debug("settings read: could not connect: %s", err)
                    await self._release_after_operation_locked(force=True)
                    return out
                try:
                    for cmd in SETTINGS_COMMANDS:
                        if self._command_pending():
                            _LOGGER.debug("settings read aborted (command pending)")
                            break
                        payload = await self._read_config_params_locked(
                            client,
                            cmd,
                            config_params_payload_parser(cmd),
                            f"Settings cmd {cmd}",
                            timeout=2.5,
                            warn_on_fail=False,
                            abort_if_command_pending=True,
                        )
                        if payload is None:
                            continue
                        out[SETTINGS_KEYS[cmd]] = decode_settings_payload(cmd, payload)
                except BleakError:
                    await self._release_after_operation_locked(force=True)
                    raise
                finally:
                    await self._release_after_operation_locked()
        _LOGGER.debug("Maytronics Dolphin settings: %s", out)
        return out

    async def async_read_ps_state(
        self,
        *,
        timeout: float | None = None,
        pre_write_delay: float = 0.2,
    ) -> PSState | None:
        async with self._domain_connect_lock():
            async with self._lock:
                try:
                    client = await self._ensure_connected_locked(urgent=True)
                except (BleakError, HomeAssistantError) as err:
                    _LOGGER.debug("PS_State read: could not connect: %s", err)
                    await self._release_after_operation_locked(force=True)
                    return None
                try:
                    return await self._read_ps_state_locked(
                        client, timeout=timeout, pre_write_delay=pre_write_delay
                    )
                except BleakError:
                    await self._release_after_operation_locked(force=True)
                    raise
                finally:
                    await self._release_after_operation_locked()

    async def async_read_status_probe(self) -> tuple[bytes | None, bytes | None]:
        async with self._domain_connect_lock():
            async with self._lock:
                try:
                    client = await self._ensure_connected_locked()
                except (BleakError, HomeAssistantError):
                    return (None, None)
                try:
                    return await self._read_status_probe_locked(client)
                except BleakError:
                    await self._release_after_operation_locked(force=True)
                    raise
                finally:
                    await self._release_after_operation_locked()

    async def async_reconnect(self) -> None:
        """Release BLE (same as app disconnecting) — does not open a new session."""
        if self._shutting_down:
            self._shutting_down = False
        await self.async_release_ble_link()


async def async_ble_periodic_release(hass: HomeAssistant, entry_id: str) -> None:
    """Periodically disconnect so HA never holds the robot hostage."""
    try:
        while True:
            entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
            session: DolphinBleConnection | None = (
                entry_data.get(DATA_BLE_SESSION) if entry_data else None
            )
            if session is None or session._shutting_down:
                return
            entry = hass.config_entries.async_get_entry(entry_id)
            opts = get_integration_options(entry) if entry else {}
            if opts.get(OPT_BLE_PERSISTENT_SESSION):
                await asyncio.sleep(60)
                continue
            interval = int(opts.get(OPT_BLE_KEEPALIVE_SEC, 0))
            if interval <= 0:
                await asyncio.sleep(60)
                continue
            await asyncio.sleep(interval)
            if session.is_connected:
                _LOGGER.debug(
                    "Maytronics Dolphin: periodic BLE release (%ss)", interval
                )
            await session.async_release_ble_link()
    except asyncio.CancelledError:
        raise
