"""Card self-test + PS cycle-time selectors."""

from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .config_params import (
    CMD_CLEAN_MODE,
    CMD_CLIMBING,
    CMD_CYCLE_TIME,
    CYCLE_TIME_UNIT_MINUTES,
    FLOOR_ONLY_CLIMB,
    CleanMode,
    clean_mode_to_str,
    cycle_time_label,
    cycle_time_minutes_from_label,
)
from .status_params import (
    DOL_TYPE_CYCLE_MINUTES,
    DOL_TYPE_MODES,
    decode_internal_details,
)
from .connection import DolphinBleConnection
from .const import (
    CONF_ADDRESS,
    CONF_NAME,
    DATA_BLE_SESSION,
    DATA_CARD_SUB,
    DATA_COORDINATOR,
    DOMAIN,
)
from .coordinator import DolphinCoordinator

_LOGGER = logging.getLogger(__name__)

OPTIONS: list[tuple[str, int]] = [
    ("vdd", 1),
    ("tilt", 2),
    ("impeller", 3),
    ("drive", 4),
    ("gyro", 5),
    ("servo", 6),
    ("servo_calib", 7),
]

CYCLE_TIME_OPTIONS = ["1 hour", "2 hours"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Card test preset + cycle time."""
    coordinator: DolphinCoordinator = hass.data[DOMAIN][entry.entry_id][
        DATA_COORDINATOR
    ]
    async_add_entities(
        [
            DolphinCardTestSelect(entry),
            DolphinCycleTimeSelect(coordinator, entry),
            DolphinCleanModeSelect(coordinator, entry),
        ],
        update_before_add=False,
    )


class DolphinCardTestSelect(SelectEntity):
    """Select which `Card_Test` sub-byte to send with *Run card test*."""

    _attr_has_entity_name = True
    _attr_name = "Card test type"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__()
        self._entry = entry
        self._address = entry.data[CONF_ADDRESS]
        name = entry.data.get(CONF_NAME) or "Dolphin"
        self._attr_unique_id = f"{entry.entry_id}_card_test_type"
        self._attr_options = [o[0] for o in OPTIONS]
        self._map = {o[0]: o[1] for o in OPTIONS}
        self._attr_current_option = "drive"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=name,
            manufacturer="Maytronics",
            model="Dolphin (BLE)",
            connections={(dr.CONNECTION_BLUETOOTH, dr.format_mac(self._address))},
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hass.data[DOMAIN][self._entry.entry_id][DATA_CARD_SUB] = self._map[
            self._attr_current_option
        ]

    async def async_select_option(self, option: str) -> None:
        if option not in self._map:
            return
        self._attr_current_option = option
        self.hass.data[DOMAIN][self._entry.entry_id][DATA_CARD_SUB] = self._map[
            option
        ]
        self.async_write_ha_state()


def _model_type(coordinator: DolphinCoordinator) -> int:
    details = decode_internal_details((coordinator.data or {}).get("internal_hex"))
    if not details:
        return 0
    try:
        return int(details["dol_type"])  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


class DolphinCleanModeSelect(CoordinatorEntity, SelectEntity):
    """Clean program write for models whose mode list was verified.

    Unlisted models (Triton until its type code is known) keep this unavailable
    so the M2 mode list cannot be written.
    """

    _attr_has_entity_name = True
    _attr_name = "Clean mode"
    _attr_icon = "mdi:robot-vacuum-variant"

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        SelectEntity.__init__(self)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_clean_mode_select"
        name = entry.data.get(CONF_NAME) or "Dolphin"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=name,
            manufacturer="Maytronics",
            model="Dolphin (BLE)",
            connections={(dr.CONNECTION_BLUETOOTH, dr.format_mac(entry.data[CONF_ADDRESS]))},
        )

    @property
    def available(self) -> bool:
        return _model_type(self.coordinator) in DOL_TYPE_MODES

    @property
    def options(self) -> list[str]:
        return DOL_TYPE_MODES.get(_model_type(self.coordinator), ["regular"])

    @property
    def current_option(self) -> str | None:
        if not self.available:
            return None
        data = self.coordinator.data or {}
        details = decode_internal_details(data.get("internal_hex"))
        mode = data.get("clean_mode")
        if details is not None and details["climb_every"] == FLOOR_ONLY_CLIMB and (
            mode is None or mode == CleanMode.REGULAR
        ):
            return "floor_only" if "floor_only" in self.options else None
        label = clean_mode_to_str(mode) if mode is not None else None
        return label if label in self.options else None

    async def async_select_option(self, option: str) -> None:
        model = _model_type(self.coordinator)
        allowed = DOL_TYPE_MODES.get(model)
        if not allowed or option not in allowed:
            raise HomeAssistantError(f"{option} is not available on this model")
        session: DolphinBleConnection = self.hass.data[DOMAIN][self._entry.entry_id][
            DATA_BLE_SESSION
        ]
        if option == "floor_only":
            await session.async_write_config(CMD_CLIMBING, [FLOOR_ONLY_CLIMB])
        else:
            code = {
                "regular": CleanMode.REGULAR,
                "ultraclean": CleanMode.ULTRACLEAN,
                "waterline": CleanMode.WATERLINE,
                "fast_mode": CleanMode.FAST_MODE,
            }[option]
            await session.async_write_config(CMD_CLEAN_MODE, [int(code)])
        await self.coordinator.async_force_full_refresh()


class DolphinCycleTimeSelect(CoordinatorEntity, SelectEntity):
    """PS cycle length. Unlisted models stay on 1 hour / 2 hours."""

    _attr_has_entity_name = True
    _attr_name = "Cycle time"

    def __init__(self, coordinator: DolphinCoordinator, entry: ConfigEntry) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        SelectEntity.__init__(self)
        self._entry = entry
        self._address = entry.data[CONF_ADDRESS]
        name = entry.data.get(CONF_NAME) or "Dolphin"
        self._attr_unique_id = f"{entry.entry_id}_cycle_time"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=name,
            manufacturer="Maytronics",
            model="Dolphin (BLE)",
            connections={(dr.CONNECTION_BLUETOOTH, dr.format_mac(self._address))},
        )

    @property
    def options(self) -> list[str]:
        minutes = DOL_TYPE_CYCLE_MINUTES.get(_model_type(self.coordinator))
        if minutes:
            return [f"{m} min" for m in minutes]
        return list(CYCLE_TIME_OPTIONS)

    @property
    def current_option(self) -> str | None:
        minutes = (self.coordinator.data or {}).get("cycle_time_minutes")
        if _model_type(self.coordinator) in DOL_TYPE_CYCLE_MINUTES:
            if not isinstance(minutes, int):
                return None
            label = f"{minutes} min"
            return label if label in self.options else None
        label = cycle_time_label(minutes if isinstance(minutes, int) else None)
        if label in CYCLE_TIME_OPTIONS:
            return label
        if isinstance(minutes, int):
            if minutes <= 90:
                return "1 hour"
            return "2 hours"
        return None

    async def async_select_option(self, option: str) -> None:
        if option not in self.options:
            return
        session: DolphinBleConnection = self.hass.data[DOMAIN][self._entry.entry_id][
            DATA_BLE_SESSION
        ]
        model = _model_type(self.coordinator)
        try:
            if model in DOL_TYPE_CYCLE_MINUTES:
                minutes = int(option.split()[0])
                await session.async_write_config(
                    CMD_CYCLE_TIME, [minutes // CYCLE_TIME_UNIT_MINUTES]
                )
            else:
                minutes = cycle_time_minutes_from_label(option)
                await session.async_write_cycle_time_minutes(minutes)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Maytronics Dolphin cycle time write failed: %s", err)
            raise
        # Optimistic + refresh so Power countdown / select stay in sync.
        prev = dict(self.coordinator.data or {})
        prev["cycle_time_minutes"] = minutes
        prev["cycle_time_poll_ok"] = True
        self.coordinator.async_set_updated_data(prev)
        await self.coordinator.async_force_full_refresh()
