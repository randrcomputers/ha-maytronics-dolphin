"""GetStatusRead / InternalParamsRead helpers (MyDolphin 2.3.19 APK)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from .config_params import CleanMode, PSState, build_short_frame
from .const import SOP

_LOGGER = logging.getLogger(__name__)

# ``GetStatusRead.getBytes()`` → ``[SOP, 0x01, crc]``; ``getAckDataLength`` = 12.
GET_STATUS_CMD = 0x01
GET_STATUS_ACK_LEN = 12

# ``InternalParamsRead.getBytes()`` → ``[SOP, 0x01, crc]``; ``getAckDataLength`` = 132.
INTERNAL_PARAMS_CMD = 0x01
INTERNAL_PARAMS_MIN_LEN = 122

# ``InternalParamsRead.getAck`` with PS on uses data base index **3** (error byte at index 2).
_INTERNAL_BASE_WHEN_PS_ON = 3
# APK marks ``floor_only`` when clean byte is 1 and climb-every byte is 234 (0xEA).
_FLOOR_ONLY_CLIMB_MARKER = 234

# Offsets from ``v7 + N`` in ``InternalParamsRead.getAck`` (PS on, base=3).
_OFF_CLEAN_MODE = 9
_OFF_CLIMB_EVERY = 31
_OFF_MOTOR_AUX = 21
_OFF_PHASE = 30
_OFF_ALT_CLEAN = 41
_OFF_DOLPHIN_ERROR = 118


class WorkingStatus(StrEnum):
    """``GetStatusRead$WorkingStatus``."""

    AT_WORK = "at_work"
    FINISHED = "finished"
    FAULT = "fault"
    UNKNOWN = "unknown"


class CleaningSurface(StrEnum):
    """Best-effort live surface (not all models expose a dedicated wall/floor byte)."""

    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    FLOOR = "floor"
    WALL = "wall"
    WATERLINE = "waterline"


@dataclass(frozen=True)
class InternalParamsSnapshot:
    """Subset of the 132-byte ``InternalParamsRead`` notify."""

    clean_mode_byte: int
    climb_every: int
    motor_aux: int
    phase_byte: int
    alt_clean_byte: int
    dolphin_error: int


def build_get_status_read_request() -> bytes:
    """3-byte read trigger for ``fffc`` (same layout as ``GetStatusRead.getBytes``)."""
    return build_short_frame(GET_STATUS_CMD)


def build_internal_params_read_request() -> bytes:
    """3-byte read trigger for ``fffd`` (``InternalParamsRead.getBytes``)."""
    return build_short_frame(INTERNAL_PARAMS_CMD)


def _internal_data_base(data: bytes) -> int | None:
    """Locate payload start: ``[SOP][cmd][err==0][payload…]`` or PS-on style at index 3."""
    if len(data) >= _INTERNAL_BASE_WHEN_PS_ON + 20:
        if data[2] == 0:
            return _INTERNAL_BASE_WHEN_PS_ON
    i = 0
    while i < len(data):
        if data[i] != SOP:
            i += 1
            continue
        if i + 2 >= len(data) or data[i + 2] != 0:
            i += 1
            continue
        return i + 3
    return None


def parse_internal_params_snapshot(data: bytes) -> InternalParamsSnapshot | None:
    """Parse internal params notify (132-byte APK ``getAck`` layout, PS-on offsets)."""
    base = _internal_data_base(data)
    if base is None or len(data) < base + _OFF_DOLPHIN_ERROR + 1:
        return None
    return InternalParamsSnapshot(
        clean_mode_byte=data[base + _OFF_CLEAN_MODE] & 0xFF,
        climb_every=data[base + _OFF_CLIMB_EVERY] & 0xFF,
        motor_aux=data[base + _OFF_MOTOR_AUX] & 0xFF,
        phase_byte=data[base + _OFF_PHASE] & 0xFF,
        alt_clean_byte=data[base + _OFF_ALT_CLEAN] & 0xFF,
        dolphin_error=data[base + _OFF_DOLPHIN_ERROR] & 0xFF,
    )


# ``DataByDolType.getName`` (subset) and per-model clean modes / cycle minutes.
# Unlisted types, including Triton, are not given the M2 lists. Cycle time for
# those stays 60/120 and the existing units+0xFF write.
DOL_TYPE_NAMES: dict[int, str] = {
    901: "Everblue S",
    903: "Everblue M",
    908: "Select",
    2002: "Dynamic",
    2007: "Wizard",
    2008: "Magic",
    2009: "Magic Luminous",
    2022: "Super Suction",
    3002: "Dynamic",
    3003: "Dynamic Plus / M4",
    3004: "Dynamic Pro",
    3006: "Dynamic Virtuoso",
    3007: "Natural Bio",
    3016: "M5 gyro BLE",
    3333: "Wave",
    3334: "Wave",
    3335: "Wave 150",
    4000: "M2",
    4001: "M1",
    4002: "Plus Battery",
    4003: "ProX Battery",
}
DOL_TYPE_MODES: dict[int, list[str]] = {
    4000: ["regular", "fast_mode", "floor_only", "waterline", "ultraclean"],
    3016: ["regular", "floor_only", "waterline", "ultraclean"],
}
DOL_TYPE_CYCLE_MINUTES: dict[int, list[int]] = {
    4000: [90, 120, 150],
    3016: [90, 150, 210],
}
# Used only as documentation for unlisted models. The cycle select keeps
# "1 hour" / "2 hours" unless the type code is in DOL_TYPE_CYCLE_MINUTES.
DEFAULT_MODES = ["regular"]
DEFAULT_CYCLE_MINUTES = [60, 120]

# ``ErrorLogItem.getErrorDescription`` (non-Wave) — used for the error log.
ERROR_LOG_DESCRIPTIONS: dict[int, str] = {
    1: "DC in voltage",
    2: "Out of water",
    3: "Impeller 1 overload",
    4: "Impeller 1 underload",
    5: "Impeller 2 overload",
    6: "Impeller 2 underload",
    7: "Drive 1 overload",
    8: "Drive 1 underload",
    9: "Drive 2 overload",
    10: "Drive 2 underload",
    11: "Wall/floor sensor",
    12: "DC in voltage 23V",
    13: "Wall/floor sensor 2",
    14: "Robot stuck",
    15: "Power supply overheat",
    16: "Power supply overload",
    17: "Impeller 1 motor failure",
    18: "Impeller 2 motor failure",
    19: "Drive 1 motor failure",
    20: "Drive 2 motor failure",
    21: "Servo underload",
    22: "Servo overload",
    23: "Servo motor driver failure",
    24: "Impeller controller 1",
    25: "Impeller 1 no current",
    26: "Drive controller 1",
    27: "Drive 1 no current",
    28: "Impeller controller 2",
    29: "Impeller 2 no current",
    30: "Drive controller 2",
    31: "Drive 2 no current",
    32: "Tilt sensor",
    33: "Gyro sensor",
    34: "Technician stamp",
}


def internal_frame(internal_hex: str | None) -> tuple[bytes, int] | None:
    """Raw InternalParams frame + data base index (3 when PS on, as the APK assumes)."""
    if not internal_hex:
        return None
    try:
        raw = bytes.fromhex(internal_hex)
    except ValueError:
        return None
    base = _internal_data_base(raw)
    if base is None or len(raw) < base + 127:
        return None
    return raw, base


def decode_internal_details(internal_hex: str | None) -> dict[str, object] | None:
    """Port of ``InternalParamsRead.getAck`` field extraction (2.3.19)."""
    framed = internal_frame(internal_hex)
    if framed is None:
        return None
    raw, i = framed
    dol_type = (raw[i + 6] << 16) | (raw[i + 7] << 8) | raw[i + 8]

    def _digit_or_char(v: int) -> str:
        return str(v) if v <= 9 else chr(v + 48)

    def _printable(v: int) -> str:
        return chr(v) if 32 <= v < 127 else ""

    serial = (
        _digit_or_char(raw[i + 37])
        + f"{raw[i + 1]:02d}"
        + f"{raw[i + 2]:02d}"
        + _digit_or_char(raw[i + 3])
        + _printable(raw[i + 4])
        + _printable(raw[i + 5])
    )
    return {
        "dol_type": dol_type,
        "model": DOL_TYPE_NAMES.get(dol_type, f"type {dol_type}"),
        "serial": serial,
        "cycle_minutes": raw[i + 10] | (raw[i + 11] << 8),
        "clean_mode_byte": raw[i + 41],
        "climb_every": raw[i + 31],
        "pool_length": raw[i + 30],
        "motor_hours": (raw[i + 20] << 8) | raw[i + 19],
        "motor_minutes": raw[i + 21],
        "pcb_hours": (raw[i + 17] << 8) | raw[i + 16],
        "pcb_minutes": raw[i + 18],
        "turn_on_count": (raw[i + 23] << 8) | raw[i + 22],
        "part_cycles": (raw[i + 25] << 8) | raw[i + 24],
        "filter_state_hex": f"{raw[i + 34]:02x}{raw[i + 35]:02x}",
        "led_state_hex": f"{raw[i + 36]:02x}",
        "dolphin_error": raw[i + 118],
    }


def decode_error_log(internal_hex: str | None) -> list[dict[str, object]]:
    """10 x 8-byte entries at base+47: code, hour, minute, turn-on count, timestamp."""
    framed = internal_frame(internal_hex)
    if framed is None:
        return []
    raw, i = framed
    out: list[dict[str, object]] = []
    for off in range(47, 127, 8):
        p = i + off
        code = raw[p]
        if code == 0:
            continue
        out.append(
            {
                "code": code,
                "description": ERROR_LOG_DESCRIPTIONS.get(code, "Unknown"),
                "pcb_hour": raw[p + 1] | (raw[p + 2] << 8),
                "minute": raw[p + 3],
                "turn_on_count": raw[p + 4] | (raw[p + 5] << 8),
                "timestamp": raw[p + 6] | (raw[p + 7] << 8),
            }
        )
    return out


def is_floor_only_marker(snap: InternalParamsSnapshot | None) -> bool:
    """APK rewrites ``regular``+climb 234 to ``floor_only`` in ``InternalParamsRead.getAck``."""
    if snap is None:
        return False
    return (
        snap.clean_mode_byte == int(CleanMode.REGULAR)
        and snap.climb_every == _FLOOR_ONLY_CLIMB_MARKER
    )


def resolve_working_status(
    ps: PSState | None,
    gatt: WorkingStatus | None,
    internal: InternalParamsSnapshot | None,
) -> WorkingStatus | None:
    """Prefer ``GetStatusRead`` (APK ``mWorkingStatus`` @ SOP+4); internal is fallback only."""
    if ps is None or ps == PSState.OFF:
        return None
    if ps == PSState.HOLD:
        return WorkingStatus.FINISHED
    if gatt is not None and gatt != WorkingStatus.UNKNOWN:
        return gatt
    if internal is not None:
        if internal.dolphin_error != 0:
            return WorkingStatus.FAULT
        # Offsets 30 and 21 are pool length and motor minutes in the APK,
        # not a phase or motor-activity flag, so they cannot infer at_work.
        return None
    if gatt == WorkingStatus.FAULT:
        return WorkingStatus.FAULT
    return None


def _working_from_code(code: int) -> WorkingStatus | None:
    if code == 0:
        return WorkingStatus.AT_WORK
    if code == 1:
        return WorkingStatus.FINISHED
    if code == 2:
        return WorkingStatus.FAULT
    if code == 0xFF:
        return None
    return WorkingStatus.UNKNOWN


def parse_get_status_working(data: bytes) -> WorkingStatus | None:
    """APK ``GetStatusRead.getAck``: ErrorCode @+2 (0=NOERR), WorkingStatus @+4 only."""
    last: WorkingStatus | None = None
    i = 0
    while i < len(data):
        if data[i] != SOP:
            i += 1
            continue
        if i + 5 >= len(data):
            return last
        if data[i + 2] != 0:
            i += 1
            continue
        parsed = _working_from_code(data[i + 4] & 0xFF)
        if parsed in (
            WorkingStatus.AT_WORK,
            WorkingStatus.FINISHED,
            WorkingStatus.FAULT,
        ):
            last = parsed
        i += 1
    return last


def infer_cleaning_surface(
    ps: PSState | None,
    clean_mode: CleanMode | None,
    internal: InternalParamsSnapshot | None,
    *,
    working: WorkingStatus | None = None,
) -> CleaningSurface:
    """Infer surface from program + internal bytes (live wall/floor is not a first-class APK field)."""
    if ps is None or ps == PSState.OFF:
        return CleaningSurface.UNAVAILABLE
    if working == WorkingStatus.FAULT:
        return CleaningSurface.UNKNOWN
    if is_floor_only_marker(internal):
        return CleaningSurface.FLOOR
    if clean_mode == CleanMode.WATERLINE:
        return CleaningSurface.WATERLINE
    if clean_mode in (CleanMode.REGULAR, CleanMode.FAST_MODE, CleanMode.DYNAMIC_FAST_CLEAN):
        return CleaningSurface.FLOOR
    if clean_mode == CleanMode.ULTRACLEAN:
        # APK offset 30 is pool length, not a wall/floor phase.
        return CleaningSurface.UNKNOWN
    if clean_mode in (CleanMode.SWIMMER, CleanMode.LINE_TO, CleanMode.TIC_TAC):
        return CleaningSurface.UNKNOWN
    return CleaningSurface.UNKNOWN
