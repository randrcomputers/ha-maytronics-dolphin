"""Sensors: cleaner state from ``PS_State`` + diagnostic GATT reads."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .config_params import CleanMode, PSState, clean_mode_to_str, ps_state_to_str
from .status_params import (
    CleaningSurface,
    WorkingStatus,
    decode_error_log,
    decode_internal_details,
)
from .const import CONF_ADDRESS, CONF_NAME, DATA_COORDINATOR, DATA_SCHEDULE, DOMAIN
from .coordinator import DolphinCoordinator
from .schedule import DolphinScheduleManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create sensors."""
    coordinator: DolphinCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]
    schedule: DolphinScheduleManager = hass.data[DOMAIN][entry.entry_id][
        DATA_SCHEDULE
    ]
    async_add_entities(
        [
            DolphinCleanerStateSensor(coordinator, entry),
            DolphinCleanProgramSensor(coordinator, entry),
            DolphinCleaningSurfaceSensor(coordinator, entry),
            DolphinWorkingStatusSensor(coordinator, entry),
            DolphinFaultSensor(coordinator, entry),
            DolphinRobotInfoSensor(
                coordinator, entry, "model", "Model", "model", None, None
            ),
            DolphinRobotInfoSensor(coordinator, entry, "serial", "Serial", "serial"),
            DolphinRobotInfoSensor(
                coordinator, entry, "motor_hours", "Motor hours", "motor_hours", "h"
            ),
            DolphinRobotInfoSensor(
                coordinator, entry, "pcb_hours", "Power-on hours", "pcb_hours", "h"
            ),
            DolphinRobotInfoSensor(
                coordinator,
                entry,
                "turn_on_count",
                "Cleaning cycles started",
                "turn_on_count",
            ),
            DolphinRobotInfoSensor(
                coordinator,
                entry,
                "filter_status",
                "Filter",
                "filter_status",
                None,
                None,
            ),
            DolphinSettingSensor(
                coordinator, entry, "firmware", "Firmware", "firmware", "mdi:chip"
            ),
            DolphinSettingSensor(
                coordinator,
                entry,
                "robot_clock",
                "Robot clock",
                "robot_clock",
                "mdi:clock-outline",
            ),
            DolphinSettingSensor(
                coordinator,
                entry,
                "robot_weekly_timer",
                "Robot weekly timer",
                "weekly_program",
                "mdi:calendar-clock",
            ),
            DolphinSettingSensor(
                coordinator,
                entry,
                "delayed_start",
                "Delayed start",
                "delay_minutes",
                "mdi:timer-sand",
            ),
            DolphinSettingSensor(
                coordinator,
                entry,
                "climbing_period",
                "Climbing period",
                "climbing_period",
                "mdi:wall",
            ),
            DolphinSettingSensor(
                coordinator,
                entry,
                "features",
                "Enabled features",
                "features",
                "mdi:feature-search-outline",
            ),
            DolphinScheduleSensor(schedule, entry),
            DolphinStatusRawSensor(coordinator, entry, "fffc"),
            DolphinStatusRawSensor(coordinator, entry, "fffd"),
        ],
        update_before_add=False,
    )


class _DolphinDiagSensorBase(CoordinatorEntity[DolphinCoordinator], SensorEntity):
    """Shared device info for coordinator-backed sensors."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: DolphinCoordinator,
        entry: ConfigEntry,
        *,
        key: str,
        name: str,
        entity_category: EntityCategory | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._address = entry.data[CONF_ADDRESS]
        dev_name = entry.data.get(CONF_NAME) or "Dolphin"
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_name = name
        if entity_category is not None:
            self._attr_entity_category = entity_category
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=dev_name,
            manufacturer="Maytronics",
            model="Dolphin (BLE)",
            connections={(dr.CONNECTION_BLUETOOTH, dr.format_mac(self._address))},
        )


class DolphinCleanerStateSensor(_DolphinDiagSensorBase):
    """Text state from ``ConfigParamsRead`` PS_State (same poll as Power sync)."""

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            key="cleaner_state",
            name="Cleaner state",
        )

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        ps: PSState | None = data.get("ps_state") if data else None
        return ps_state_to_str(ps)


class DolphinCleanProgramSensor(_DolphinDiagSensorBase):
    """Selected clean program from ``Working_Clean_Mode`` (ConfigParamsRead cmd **5**)."""

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            key="clean_program",
            name="Clean program",
        )

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        mode: CleanMode | None = data.get("clean_mode") if data else None
        return clean_mode_to_str(mode)


class DolphinWorkingStatusSensor(_DolphinDiagSensorBase):
    """``GetStatusRead$WorkingStatus`` — at_work vs finished (for pool card / automations)."""

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            key="working_status",
            name="Working status",
        )

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        working: WorkingStatus | None = data.get("working_status") if data else None
        if working is not None:
            return str(working)
        return "unknown"

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        data = self.coordinator.data or {}
        raw = data.get("working_status_raw")
        return {
            "working_status_raw": str(raw) if raw is not None else None,
            "working_status_held": bool(data.get("working_status_held")),
        }


FAULT_DESCRIPTIONS: dict[int, str] = {
    0: "No fault reported",
    1: "DC in voltage",
    2: "Out of water",
    3: "Impeller 1 overload (debris in impeller)",
    4: "Impeller 1 underload",
    5: "Impeller 2 overload (debris in impeller)",
    6: "Impeller 2 underload",
    7: "Drive 1 overload (blockage in drive system)",
    8: "Drive 1 underload",
    9: "Drive 2 overload (blockage in drive system)",
    10: "Drive 2 underload",
    11: "Wall/floor sensor",
    12: "DC in voltage 23V",
    13: "Wall/floor sensor 2",
    14: "Robot stuck",
    15: "Power supply overheat",
    16: "Power supply overload",
    17: "Impeller 1 driver failure",
    18: "Impeller 2 driver failure",
    19: "Drive 1 driver failure",
    20: "Drive 2 driver failure",
    21: "Servo overload",
    22: "Impeller 1 motor failure",
    23: "Impeller 2 motor failure",
    24: "Drive 1 motor failure",
    25: "Drive 2 motor failure",
}
_IMPELLER_HELP = (
    "Unplug the power supply, clear debris from the impeller opening (dismantle the "
    "impeller compartment if needed), reassemble and retry. If it returns, the "
    "impeller motor or its driver needs service."
)
_DRIVE_HELP = (
    "Unplug the power supply, remove any object or blockage from the drive system "
    "(tracks, brushes), and retry. If it returns, contact the dealer."
)
FAULT_HELP: dict[int, str] = {
    2: "The robot thinks it is out of water: tilt it under water to purge trapped air before letting it sink.",
    3: _IMPELLER_HELP,
    4: _IMPELLER_HELP,
    5: _IMPELLER_HELP,
    6: _IMPELLER_HELP,
    7: _DRIVE_HELP,
    8: _DRIVE_HELP,
    9: _DRIVE_HELP,
    10: _DRIVE_HELP,
    14: "Robot stuck: check for obstacles, the swivel cable length and tangles.",
    17: _IMPELLER_HELP,
    18: _IMPELLER_HELP,
    22: _IMPELLER_HELP,
    23: _IMPELLER_HELP,
    24: _DRIVE_HELP,
    25: _DRIVE_HELP,
}
LOG_HELP: dict[int, str] = {
    17: _IMPELLER_HELP,
    18: _IMPELLER_HELP,
    25: _IMPELLER_HELP,
    29: _IMPELLER_HELP,
    19: _DRIVE_HELP,
    20: _DRIVE_HELP,
    27: _DRIVE_HELP,
    31: _DRIVE_HELP,
}


def _status_detail(status_hex: str | None) -> dict[str, object]:
    """``GetStatusRead.getAck``: filter @3, cycle timer @5-7, last cycle @8-10."""
    if not isinstance(status_hex, str):
        return {}
    try:
        raw = bytes.fromhex(status_hex)
    except ValueError:
        return {}
    if len(raw) < 11:
        return {}
    return {
        "filter_status": {0: "clean", 1: "full", 2: "partially_full"}.get(raw[3], raw[3]),
        "cycle_timer": f"{raw[5] | (raw[6] << 8)}m {raw[7]}s",
        "last_cycle_length": f"{raw[8] | (raw[9] << 8)}m {raw[10]}s",
    }


def _latest_log_entry(data: dict) -> dict[str, object] | None:
    """Most recent error-log entry (highest PCB hour/minute)."""
    log = decode_error_log(data.get("internal_hex"))
    if not log:
        return None
    return max(log, key=lambda entry: (entry["pcb_hour"], entry["minute"]))


class DolphinFaultSensor(_DolphinDiagSensorBase):
    """Robot fault: current error byte, else the newest error-log entry."""

    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, key="fault", name="Fault")

    def _code(self) -> int | None:
        data = self.coordinator.data or {}
        snap = data.get("internal_snapshot")
        return None if snap is None else int(snap.dolphin_error)

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data or {}
        working = data.get("working_status")
        ps = data.get("ps_state")
        if ps is None or ps == PSState.OFF:
            return "off"
        code = self._code()
        if working != WorkingStatus.FAULT and not code:
            return "none"
        if code:
            return f"{FAULT_DESCRIPTIONS.get(code, 'Unknown')} (code {code})"
        last = _latest_log_entry(data)
        if last is not None:
            return f"{last['description']} (code {last['code']}, error log)"
        return "fault (robot gave no code)"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        data = self.coordinator.data or {}
        code = self._code()
        last = _latest_log_entry(data)
        help_text = FAULT_HELP.get(code) if code else None
        if help_text is None and last is not None:
            logged = int(last["code"])
            help_text = LOG_HELP.get(logged) or FAULT_HELP.get(logged)
        return {
            **_status_detail(data.get("get_status_hex")),
            "fault_code": code,
            "description": FAULT_DESCRIPTIONS.get(code) if code is not None else None,
            "last_logged_fault": last,
            "error_log": decode_error_log(data.get("internal_hex")),
            "help": help_text,
            "working_status": (
                str(data["working_status"]) if data.get("working_status") else None
            ),
            "internal_poll_ok": data.get("internal_poll_ok"),
            "internal_read_at": data.get("internal_read_at"),
            "get_status_hex": data.get("get_status_hex"),
            "internal_hex": data.get("internal_hex"),
        }


class DolphinRobotInfoSensor(_DolphinDiagSensorBase):
    """Model / serial / hours / counters decoded from ``InternalParamsRead``."""

    _attr_icon = "mdi:robot-vacuum"

    def __init__(
        self,
        coordinator: DolphinCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        field: str,
        unit: str | None = None,
        category: EntityCategory | None = EntityCategory.DIAGNOSTIC,
    ) -> None:
        super().__init__(
            coordinator, entry, key=key, name=name, entity_category=category
        )
        self._field = field
        if unit:
            self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self):
        data = self.coordinator.data or {}
        if self._field == "filter_status":
            return _status_detail(data.get("get_status_hex")).get("filter_status")
        details = decode_internal_details(data.get("internal_hex"))
        if details is None:
            return None
        if self._field == "motor_hours":
            return round(int(details["motor_hours"]) + int(details["motor_minutes"]) / 60, 1)
        if self._field == "pcb_hours":
            return round(int(details["pcb_hours"]) + int(details["pcb_minutes"]) / 60, 1)
        return details.get(self._field)

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        if self._field != "model":
            return None
        details = decode_internal_details((self.coordinator.data or {}).get("internal_hex")) or {}
        return {
            "dol_type": details.get("dol_type"),
            "part_cycles": details.get("part_cycles"),
            "filter_state_hex": details.get("filter_state_hex"),
            "led_state_hex": details.get("led_state_hex"),
        }


class DolphinSettingSensor(_DolphinDiagSensorBase):
    """A value from the robot/PSU settings read (``ConfigParamsRead``)."""

    def __init__(
        self,
        coordinator: DolphinCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        setting: str,
        icon: str,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            key=key,
            name=name,
            entity_category=EntityCategory.DIAGNOSTIC,
        )
        self._setting = setting
        self._attr_icon = icon

    def _settings(self) -> dict:
        return (self.coordinator.data or {}).get("settings") or {}

    @property
    def native_value(self):
        settings = self._settings()
        value = settings.get(self._setting)
        if self._setting == "weekly_program":
            if not isinstance(value, dict):
                return None
            return "on" if value else "off"
        if self._setting == "features":
            if not isinstance(value, dict):
                return None
            return ", ".join(k for k, on in value.items() if on is True) or "none"
        if self._setting == "robot_clock":
            if not isinstance(value, dict):
                return None
            days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            day = value.get("day")
            day_label = days[day] if isinstance(day, int) and day < 7 else day
            return f"{day_label} {value.get('time')}"
        return value

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        settings = self._settings()
        if self._setting == "weekly_program":
            days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            prog = settings.get("weekly_program") or {}
            return {
                **{
                    days[day]: when
                    for day, when in sorted(prog.items())
                    if isinstance(day, int) and day < 7
                },
                "repeat_weekly": settings.get("weekly_repeat"),
                "owner": settings.get("weekly_timer_owner"),
                "settings_read_at": (self.coordinator.data or {}).get("settings_read_at"),
            }
        if self._setting == "features":
            features = settings.get("features")
            return features if isinstance(features, dict) else None
        return None


class DolphinCleaningSurfaceSensor(_DolphinDiagSensorBase):
    """Best-effort floor/wall/waterline from ``InternalParamsRead`` + clean program."""

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            key="cleaning_surface",
            name="Cleaning surface",
        )

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        surface: CleaningSurface | None = (
            data.get("cleaning_surface") if data else None
        )
        if surface is None:
            return "unknown"
        return str(surface)

    @property
    def extra_state_attributes(self) -> dict[str, str | int | None]:
        data = self.coordinator.data or {}
        snap = data.get("internal_snapshot")
        attrs: dict[str, str | int | None] = {
            "working_status": (
                str(data["working_status"]) if data.get("working_status") else None
            ),
            "internal_poll_ok": data.get("internal_poll_ok"),
        }
        if snap is not None:
            attrs["phase_byte"] = snap.phase_byte
            attrs["motor_aux_byte"] = snap.motor_aux
            attrs["climb_every_byte"] = snap.climb_every
            attrs["clean_mode_byte"] = snap.clean_mode_byte
        return attrs


class DolphinStatusRawSensor(_DolphinDiagSensorBase):
    """Hex dump of optional GATT read on ``fffc`` / ``fffd`` (diagnostic)."""

    def __init__(
        self,
        coordinator: DolphinCoordinator,
        entry: ConfigEntry,
        which: str,
    ) -> None:
        key = f"status_raw_{which}"
        title = f"Status raw ({which})"
        super().__init__(
            coordinator,
            entry,
            key=key,
            name=title,
            entity_category=EntityCategory.DIAGNOSTIC,
        )
        self._which = which

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        if not data:
            return None
        if self._which == "fffc":
            return data.get("status_fffc_hex")
        return data.get("internal_fffd_hex")


class DolphinScheduleSensor(SensorEntity):
    """Stored daily schedule (read by Pool Cleaner Card; no YAML helpers required)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, manager: DolphinScheduleManager, entry: ConfigEntry
    ) -> None:
        self._manager = manager
        self._entry = entry
        self._address = entry.data[CONF_ADDRESS]
        dev_name = entry.data.get(CONF_NAME) or "Dolphin"
        self._attr_unique_id = f"{entry.entry_id}_schedule"
        self._attr_name = "Cleaner schedule"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=dev_name,
            manufacturer="Maytronics",
            model="Dolphin (BLE)",
            connections={(dr.CONNECTION_BLUETOOTH, dr.format_mac(self._address))},
        )
        manager.add_listener(self._schedule_changed)

    @callback
    def _schedule_changed(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        """active = timed run in progress; scheduled = armed; off = disabled."""
        return self._manager.schedule_state()

    @property
    def extra_state_attributes(self) -> dict[str, bool | int | str | None]:
        attrs = self._manager.config.as_attributes()
        attrs["run_active"] = self._manager.run_active
        started = self._manager.run_started_at
        ends = self._manager.run_ends_at
        attrs["run_started_at"] = (
            started.isoformat() if started is not None else None
        )
        attrs["run_ends_at"] = ends.isoformat() if ends is not None else None
        attrs["run_duration_minutes"] = self._manager.run_duration_minutes
        return attrs
