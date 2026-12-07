# Maytronics Dolphin (BLE) for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Unofficial integration for **Maytronics Dolphin** robots that use the **MyDolphin** app (GATT service **`FFF0`**). Local Bluetooth control — no cloud account required.

**Not** MyDolphin **Plus** (v3.x / IoT). For Plus robots use **[ha-maytronics-dolphin-plus](https://github.com/randrcomputers/ha-maytronics-dolphin-plus)**.

Version **1.17.6** · Wire protocol notes: [`custom_components/maytronics_dolphin/PROTOCOL.md`](custom_components/maytronics_dolphin/PROTOCOL.md)

---

## Changelog

### Unreleased

Decoded from MyDolphin 2.3.19 (`InternalParamsRead`, `GetStatusRead`, `ConfigParamsRead/Write`, `DataByDolType`, `ErrorLogItem`). Tested on a Dolphin **M2** (type 4000).

- **Fault sensor.** Shows the robot's current fault code and, when that byte is 0, the newest entry from the robot's 10-slot **error log** (code, power-on hour, minute, turn-on count). The robot often records a fault only in the log, so the fault byte alone reads 0. Includes the app's fault descriptions and the fix steps it shows.
- **Robot details.** Model (from the type code, e.g. 4000 = M2), serial, motor hours, power-on hours, cleaning cycles started, filter status.
- **Robot/PSU settings** (read every 6 h and on demand): firmware version, robot clock, the PSU's own weekly timer and repeat flag, delayed start, climbing period, enabled features.
- **Clean mode select.** Offers the modes the app allows for the model (M2: regular, fast, floor-only, waterline, ultraclean). Floor-only is written as climbing period 234, as the app does.
- **Cycle time select** now offers the cycle lengths the app allows for the model (M2: 90 / 120 / 150 min, labelled "N min"). It writes the app's `ConfigParamsWrite` layout (4-byte little-endian), replacing the previous units+0xFF frame.
- **Buttons:** Refresh diagnostics (full status poll + settings read) and Sync robot clock (`setRTC`).
- **Write ACKs.** Config writes wait for the robot's ACK and raise an error if it rejects the value (e.g. `INVALID_ARGS`).
- **Fixes:** `InternalParamsRead` offset 30 is pool length and offset 21 is motor minutes in the APK, so they no longer drive the working-status fallback or the ultraclean wall/floor guess.

### 1.17.6

- Same discovery fixes as intended for 1.17.5 (that tag shipped without the updated sources). Thanks again [@stormshaker](https://github.com/stormshaker) — [#7](https://github.com/randrcomputers/ha-maytronics-dolphin/issues/7).
  - Discovery titles no longer keep a trailing NUL (`_discovery_title` uses `_local_name()`).
  - No duplicate discovery for robots already set up by on-air MAC (configured BD_ADDR is treated as claimed).

### 1.17.5

- Release notes only — sources were not updated on the tag. Use **1.17.6**.

### 1.17.4

- **Fix auto-discovery** when the BLE local name has a trailing NUL byte (e.g. `27572D1D4D52\x00`). Those advertisements no longer fail the 12-hex identity check. Thanks [@stormshaker](https://github.com/stormshaker) — [#7](https://github.com/randrcomputers/ha-maytronics-dolphin/issues/7).

---

## Requirements

| Requirement | Notes |
|-------------|--------|
| Home Assistant **2024.1+** | HAOS, Supervised, Container, or Core |
| **Bluetooth** | Built-in adapter or [Bluetooth proxy](https://www.home-assistant.io/integrations/bluetooth/) in range of the pool |
| Robot BLE address | From HA **Settings → Bluetooth** (see **MAC / identity** below) |
| MyDolphin phone app | **Close it** while HA is connected — only one BLE client at a time |

---

## Install (HACS)

1. HACS → **Integrations** → **⋮** → **Custom repositories**
2. Add: `https://github.com/randrcomputers/ha-maytronics-dolphin` — category **Integration**
3. Download **Maytronics Dolphin (BLE)** → restart Home Assistant
4. **Settings → Devices & services → Add integration → Maytronics Dolphin (BLE)**
5. Pick a discovered device, or enter the MAC manually

### Manual install

Copy `custom_components/maytronics_dolphin` into your HA `config/custom_components/` folder and restart.

---

## Setup & discovery (v1.17+)

- **Auto-discovery** and the setup picker list devices that advertise **`FFF0`** and look like a Dolphin: Texas Instruments manufacturer data **`0x000D`** and/or a **12-hex local name** (e.g. `22554C074D50`).
- Some power supplies pad that name with a trailing **NUL** (`\x00`); v1.17.4+ strips that so discovery still matches, and v1.17.5+ keeps that NUL out of discovery titles / device names.
- If the robot was already added by **on-air MAC** before identity-based discovery worked, v1.17.5+ will not offer a second “new” discovery for the same PS.
- Plain `FFF0` boards (e.g. named `sps`) are **ignored** so Discovered does not fill with junk.
- Manual MAC entry always remains available.

### MAC vs identity (important)

These PSUs often show **two** identifiers:

| Kind | Example | Use |
|------|---------|-----|
| **On-air BD_ADDR** | `E0:FF:F1:41:12:61` | What HA Bluetooth lists for **connect** — prefer this |
| **Stable identity** | `22:55:4C:07:4D:50` or name `22554C074D50` | Often printed / shown on the PS or in older docs |

If controls fail with *“did not advertise within 25s”*, open **Settings → Bluetooth** and configure the address HA actually sees (often `E0:FF:…`), not only the identity MAC.

The integration can also resolve a configured identity MAC to the on-air address when the advertisement’s **name** matches the same 12 hex digits and **FFF0** is present.

---

## What you get

| Entity / feature | Purpose |
|------------------|---------|
| **Power** | STARTUP / SHUTDOWN (`BTCommand` on `FFF8`) |
| **Cycle time** | PS cycle length, options per model (M2: 90 / 120 / 150 min) — APK `setCicleTime` |
| **Clean mode** | Clean program, options per model — APK `setCleanMode` |
| **Fault** | Current fault or newest error-log entry, with description and fix steps |
| Model, serial, motor / power-on hours, cycles, filter | Decoded from `InternalParamsRead` |
| Firmware, robot clock, PSU weekly timer, delayed start, climbing, features | `ConfigParamsRead`, every 6 h |
| **Autoclean** | Autoclean enable/disable |
| **Cleaner state** | `PS_State` (off / on / hold / …) |
| **Clean program**, surface, working status | From config/status polls |
| **Cleaner schedule** | Built-in HA schedule (see below) |
| Buttons | Ping, Home, reset faults, RC quit, LED/card tests, … |
| Joystick numbers + send | Manual drive aids |
| **Release Bluetooth** | Drop the GATT session (optional) |

Works with the **[Pool Cleaner Card](https://github.com/randrcomputers/ha-pool-cleaner-card)** (integration schedule, Dolphin v1.15+; v1.17+ schedule states recommended).

### Schedule sensor (v1.17+)

| State | Meaning |
|-------|---------|
| `off` | Schedule disabled |
| `scheduled` | Armed; no timed run in progress |
| `active` | Timed run or manual Power cycle countdown in progress |

Attributes include day/time fields, `enabled`, `run_active`, `run_started_at`, `run_ends_at`, and `run_duration_minutes`. Manual Power uses the PS **Cycle time** for the countdown (display only — the PS stops itself). Timed runs abort on Power off or unexpected `PS_State` OFF, and do not stay “active” if the PS never powers on.

---

## Options

**Settings → Devices & services → Maytronics Dolphin (BLE) → Configure**

| Option | Typical use |
|--------|-------------|
| State poll interval | How often `PS_State` is read (`0` = commands only) |
| Periodic BLE release | Safety disconnect if a session is held |
| Responsive mode | Faster adaptive polling |
| Release Bluetooth button / diagnostic probe | Optional UI / deeper GATT reads |

---

## Troubleshooting

1. Confirm the robot appears under **Settings → Bluetooth** when awake and in range.
2. **Close MyDolphin** on the phone.
3. Prefer a **Bluetooth proxy near the pool** if the HA host is far away.
4. Use the **on-air** address from the Bluetooth list (see MAC vs identity above).
5. Try **Release Bluetooth**, wait, then Ping / Power again.
6. Debug logs:

```yaml
logger:
  default: info
  logs:
    custom_components.maytronics_dolphin: debug
```

---

## Plus vs this integration

| | **This repo** (legacy) | **[ha-maytronics-dolphin-plus](https://github.com/randrcomputers/ha-maytronics-dolphin-plus)** |
|---|---|---|
| App | MyDolphin **2.x** | MyDolphin **Plus** 3.x |
| BLE | GATT `FFF0` / `FFF8` | IoT GATT / Nordic UART |
| Typical hardware | Older BLE-only PSUs | IoT230 / E35i / Triton PS Plus class |

Install only the one that matches your app.

---

## Legal

Maytronics®, Dolphin®, and MyDolphin® are trademarks of their respective owners. Independent community software — not endorsed by Maytronics.

---

## Links

- **Issues:** [github.com/randrcomputers/ha-maytronics-dolphin/issues](https://github.com/randrcomputers/ha-maytronics-dolphin/issues)
- **Protocol:** [PROTOCOL.md](custom_components/maytronics_dolphin/PROTOCOL.md)
- **Pool Cleaner Card:** [ha-pool-cleaner-card](https://github.com/randrcomputers/ha-pool-cleaner-card)
- **Plus integration:** [ha-maytronics-dolphin-plus](https://github.com/randrcomputers/ha-maytronics-dolphin-plus)
