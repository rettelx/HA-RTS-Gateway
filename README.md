# RTS Gateway

[![GH-release](https://img.shields.io/github/v/release/rettelx/HA-RTS-Gateway.svg?style=flat-square)](https://github.com/rettelx/HA-RTS-Gateway/releases)
[![GH-downloads](https://img.shields.io/github/downloads/rettelx/HA-RTS-Gateway/total?style=flat-square)](https://github.com/rettelx/HA-RTS-Gateway/releases)
[![GH-last-commit](https://img.shields.io/github/last-commit/rettelx/HA-RTS-Gateway.svg?style=flat-square)](https://github.com/rettelx/HA-RTS-Gateway/commits/main)
[![GH-code-size](https://img.shields.io/github/languages/code-size/rettelx/HA-RTS-Gateway.svg?color=red&style=flat-square)](https://github.com/rettelx/HA-RTS-Gateway)
[![marketplace_badge](https://img.shields.io/badge/Marketplace-Custom-orange.svg?style=flat-square)](https://www.hacs.xyz/docs/marketplace/)

![RTS Gateway in Home Assistant](screenshots/integration.png)

## 📌 Overview

**RTS Gateway** is an **unofficial** Home Assistant integration.
It controls **RTS shutters, blinds, curtains, awnings and gates**
(Somfy and compatible) directly from Home Assistant.

No cloud. No subscription. No proprietary hub.

It transmits RTS frames (rolling codes included, persisted in Home
Assistant). It listens to your existing physical remotes. It keeps a
position estimate up to date, even when a shutter is moved by hand.

It talks only to Home Assistant's native `radio_frequency` integration.
Any platform exposing a **transmitter** (and optionally a **receiver**)
entity at **433.42 MHz, OOK** works. This repo ships an **example ESPHome
firmware** (ESP32 + CC1101, ~10 €): the author's own test setup, provided
as a ready-to-flash example, **not a requirement**.

This project is not developed or maintained by Somfy. It builds on the
community-documented RTS protocol and on HA's native `radio_frequency`
integration.

> This integration was created with the help of Mistral Vibe.

---

## ⚠️ Disclaimer — use at your own risk

> **RTS Gateway is an unofficial community project. The author is NOT
> responsible for any damage or injury** — to motors, shutters, gates,
> other property, or persons — resulting from building, flashing or using
> this gateway and integration. That includes wiring mistakes, a wrong
> radio configuration, a board bricked by flashing, or a motor damaged by
> a mis-sent radio frame (wrong address, desynchronized rolling code, or
> a PROG/unpair command sent by mistake).
>
> You build the hardware and flash the firmware **at your own risk**. A
> shutter or gate can move unexpectedly when its motor receives a command.
> Keep people and objects clear of the travel path while testing.
> Unpair the gateway from your motors before uninstalling. The software
> is provided "as is", without warranty of any kind (see the MIT license).
>
> If in doubt, test on a single motor first. Keep a physical remote
> paired as a fallback.

---

## ⚠️ Requirements

- **Home Assistant 2026.12 or newer** (declared in `hacs.json` and
  `manifest.json`). The receive side needs the native `radio_frequency`
  **receiver** entity, which only exists since HA 2026.12. On older
  versions, receive events are silently dropped.
- **An RF gateway** exposing HA `radio_frequency` entities at
  **433.42 MHz, OOK**: a transmitter to send, and a receiver to track
  physical remotes.
- **ESPHome 2026.10 or newer** — only if you flash the example firmware
  (`esphome.yaml`). Any other `radio_frequency` platform needs no
  ESPHome at all.

---

## 🚀 Quick start

1. **Gateway** — make sure HA sees `radio_frequency` transmitter +
   receiver entities at 433.42 MHz OOK. Use your own platform, or flash
   the example firmware (see below).
2. **Integration** — install via the Marketplace (recommended) or copy
   `custom_components/rts_gateway/`. Then restart Home Assistant.
3. **Configure** — *Settings → Devices & Services → Add integration →
   RTS Gateway*. Pick the transmitter, then add and pair your devices.
   The wizard guides you through the Somfy PROG procedure.

Details below.

---

## ✅ Features

### 🪟 Covers

Roller shutters, venetian blinds, curtains (left/right/center opening),
awnings, garage doors (1 or 3 buttons) and gates (left/right/center,
1 button):

- **Estimated position** from travel times. RTS has no position
  feedback. A calibration cycle re-anchors the estimate.
- **MY favorite position** — simulated by Home Assistant or native,
  depending on the motor.
- **Tilt** for venetian blinds — 80-bit step wheel or 56-bit timed motor.
- On covers with distinct commands, two buttons: *MY position* and
  *Position recalibration*.
- **One-button garage doors and gates** (`garage1`, `lgate1`, `cgate1`,
  `rgate1`) use a cyclic physical button (`MY` by default, configurable).
  `OPEN` and `CLOSE` are aliases for this cycle; `STOP` cycles only while
  moving and sends nothing when idle. MY/Toggle received frames follow the
  same cycle, without favorite or long-MY handling. At an intermediate
  position, the cycle reverses the last movement direction and defaults
  to opening when no direction is known, matching the reference behavior.
  Target positioning, favorite and recalibration actions are rejected and
  their entities are omitted because they cannot be inferred from one button.
  Manual estimate realignment remains available and sends no RF frame.
  These types cannot be members of RTS groups because each motor's cycle
  state is independent. This path, including PROG pairing and MY/Toggle RX
  interpretation, is unit-tested but not hardware-validated; the specific
  80-bit Toggle encoding is not enabled.

### 👥 Cover groups — tested

A group is an extra RTS address paired into the memory of several
motors (reserved range 1,000,000 – 2,097,151).

- Open/close send a **single frame on the group address**.
- Setting a position drives **each member individually**.
- The displayed position is the **average** of the members.
- One-button garage/gate types are rejected as group members: their cycle
  state cannot be inferred safely for a group.

See [Cover groups](#-cover-groups) for details.

### 🎮 Physical remotes — tested

Your existing remotes keep working. HA **tracks their use**: every
received frame updates the position estimate of the matching shutter
or group.

No need to know a remote's address in advance. The *Link a physical
remote* wizard detects addresses seen over the air while you press
buttons.

### 💡 Sockets, lights, sensors — **UNTESTED**

- On/Off RTS sockets (`switch`).
- Dimmer sockets and light receivers (`light`).
- Sun/wind sensors Sunis / Eolis / Soliris (`binary_sensor`). Alarms
  are also reported as attributes on linked shutters. A dedicated
  virtual sensor can transmit wind/sun state with `send_sensor_state`;
  real sensor pairing and RF compatibility remain untested.

See the [supported devices table](#supported-devices).

### 🧩 Services and events

15 services (MY position, recalibration, pairing, raw commands, virtual sensors…).
See [Services](#-services).

A `rts_gateway_frame` event fires **once per button press**, on the
first frame. The air repeats of a press are not re-reported. This is
enough to trigger automations from physical remote buttons.

### 🧪 Testing status

Tested by the author on real hardware:

- **56-bit roller shutters** — position estimate, MY, recalibration.
- **Cover groups**.
- **Physical remotes** — detection, command tracking.

Implemented from the protocol documentation but **not tested on real
hardware**:

- The **80-bit RTS protocol** (step-wheel motors, Modulis/Situo-style
  remotes).
- **Light/switch** platforms, sun/wind sensors.
- **Tilt** (56 and 80 bit), gates and curtains.
- **One-button garage/gate cycles**, including MY/Toggle RX interpretation.

Feedback welcome!

---

## 🔧 RF gateway — any `radio_frequency` platform

The integration needs a **transmitter** entity and (to track physical
remotes) a **receiver** entity. Both must cover **433.42 MHz in OOK**.
Any platform works: ESPHome, another integration, or a DIY bridge.

### Example firmware bundled in this repo (ESP32 + CC1101)

A ready-to-use example — **not a requirement**. This is the author's
own test setup: `esphome.yaml` + `esphome_boards/`.

Hardware:

- 1 × ESP32 board — two packages ship in `esphome_boards/`, both
  tested on real hardware:
  - **ESP32-S3-Zero (Waveshare)**;
  - **Seeed Studio XIAO ESP32-C6**.

  Other boards should work too; contributions welcome!
- 1 × CC1101 module.
- 1 × 433 MHz antenna.

The CC1101 does everything: **transmit and receive** on the RTS
frequency, **433.42 MHz**.

| CC1101 pin | Role |
|---|---|
| GDO0 | transmit (TX) |
| GDO2 | receive (RX) |
| SCK / MISO / MOSI / CSN | SPI |

The board is selected in **one line** of `esphome.yaml`:

```yaml
substitutions:
  board_package: esphome_boards/esp32-s3-zero.yaml   # board + pin map
```

#### Board packages

Two board packages ship today:

| Package | Board | SCK | MISO | MOSI | CSN | GDO0 (TX) | GDO2 (RX) | Comments |
|---|---|---|---|---|---|---|---|---|
| `esp32-s3-zero.yaml` | ESP32-S3-Zero (Waveshare) | GPIO4 | GPIO5 | GPIO6 | GPIO7 | GPIO8 | GPIO1 | — |
| `xiao-esp32-c6.yaml` | Seeed Studio XIAO ESP32-C6 | GPIO19 | GPIO18 | GPIO20 | GPIO21 | GPIO17 | GPIO16 | See the comments in the YAML file |

Both packages are **tested on real hardware**.

Other ESP32 boards should work but are **untested**. The configuration is modular: each
board is a small ESPHome package in `esphome_boards/` (board,
framework, pin map) pulled in by the single `board_package` line. The
rest of `esphome.yaml` is board-agnostic.

To adapt another board:

1. Copy `esphome_boards/esp32-s3-zero.yaml` to
   `esphome_boards/my-board.yaml`.
2. Adjust the `esp32:` block: `board:` (your board's ESPHome id, e.g.
   `esp32dev`, `esp32-c3-devkitm-1`, `seeed_xiao_esp32c6`), `variant:`
   (`esp32`/`esp32s2`/`esp32s3`/`esp32c3`/`esp32c6`), `flash_size:`
   (4MB is the safe default), `framework:` (leave Arduino unless your
   board requires ESP-IDF).
3. Remap the pins in the same file: 4 SPI pins, one **output** for
   GDO0 (TX), one **input** for GDO2 (RX).
4. Point `esphome.yaml` at your package:

   ```yaml
   substitutions:
     board_package: esphome_boards/my-board.yaml   # board + pin map
   ```

5. Flash (`esphome run esphome.yaml`) and wire the CC1101 to the
   chosen pins. Everything else (CC1101 setup, `radio_frequency`
   entities) is board-independent.

Notes:

- **ESP8266 is not supported.** The example firmware relies on the
  ESP32 RMT peripheral (non-blocking `remote_transmitter`) and on the
  ESPHome `cc1101` component.
- **CI compiles every board package.** Each `esphome_boards/*.yaml`
  file becomes a matrix job, so a new board file is compiled as soon
  as it is added.
- If your board works, open a pull request adding its package to
  `esphome_boards/` — contributions welcome!

---

## 🧭 Installation in detail

### 1️⃣ Provide an RF gateway

Any platform exposing HA `radio_frequency` transmitter/receiver
entities at **433.42 MHz OOK** is detected automatically. Use yours if
you already have one.

Otherwise, flash the **example ESPHome firmware** bundled in this repo
(the author's test setup):

1. Copy `secrets.yaml.example` to `secrets.yaml`. Fill in
   `wifi_ssid`, `wifi_password`, `api_key`. The real file is ignored
   by git. OTA updates are protected by the API key.
2. Flash the ESP32 with `esphome.yaml`. RTS decoding happens in Home
   Assistant; no local ESPHome component is needed.
3. Once connected, its `radio_frequency.*` entities appear in HA
   ("RTS Gateway" device):
   - the **transmitter** ("Radio 433.42 MHz");
   - the **receiver** ("Radio 433.42 MHz RX", state = time of the
     last received frame).

### 2️⃣ Install the integration

**Via the Marketplace (recommended):**

The Marketplace is built into Home Assistant since 2026.11 — it is
HACS, brought into Home Assistant: the same catalog, the same
repositories, the same `hacs.json`. There is nothing extra to install.

1. Open **Settings → Marketplace → ⋮ → Custom repositories**.
2. Add repository `https://github.com/rettelx/HA-RTS-Gateway`,
   category **Integration**. A GitHub connection is required for
   custom repositories.
3. Download **RTS Gateway**, then restart Home Assistant.

Releases ship a `rts_gateway.zip` asset, built by the release
workflow. The Marketplace installs from releases (the default branch
is hidden in `hacs.json`).

**Manually:** copy `custom_components/rts_gateway` into
`config/custom_components/`, then restart.

### 3️⃣ Configure and pair

1. Go to **Settings → Devices & Services → Add integration**.
2. Search for **RTS Gateway**.
3. Select the transmitter, then add your devices.

![The pairing wizard in Home Assistant](screenshots/wizard.png)

#### Pairing a device

Pairing follows the Somfy procedure, guided by the wizard:

1. Hold **PROG** on a physical remote already paired with the motor,
   until the motor jogs briefly (memory open).
2. Let the wizard send the pairing command.
3. Confirm only if the motor actually reacted (movement, back-and-forth
   or beeps). The confirmation box is **unchecked by default**: leaving
   it unchecked sends the command again.

Pairing entirely from HA: the `enter_programming_mode` and `send_prog`
services, one after the other.

If you change the RF gateway, reconfigure the entry via the options
flow → **Change RF transmitter**.

#### Burst repeat count

Each config entry manages one transmitter. For 56-bit commands,
`repeat_count` controls additional complete burst transmissions: **0**
sends one burst, **1** sends two, and **2** sends three (the default).
Choose it during initial setup or under **Options → General settings**.
Lower values reduce packet size and air time for packet-constrained
transmitters such as the Broadlink RM4 Pro, but may reduce reliability.
The 80-bit encoder is unaffected and remains at `repeat_count=0`.

This setting does not change `frame_repeats`, which controls the copies
inside each burst and the duration of long presses. Changing the
transmitter resets `repeat_count` to **2**. Long PROG and group pairing
can still exceed a transmitter's packet limit even at **0**, so validate
those workflows on your hardware.

#### Supported devices

| HA platform | RTS devices |
|---|---|
| `cover` | Roller shutters, venetian blinds (56 and 80 bit tilt), curtains (L/R/center), awnings, garage doors (1/3 buttons), gates (L/R/center, 1 button) |
| `switch` | **UNTESTED** — On/Off RTS sockets (2401091, 2401093, 2401363), contact receivers |
| `light` | **UNTESTED** — 200 W dimmer socket (2401092), RTS light receivers (1811251, 1822215), Modulis-compatible ranges |
| `binary_sensor` | **UNTESTED** — Sun/wind sensors Sunis, Eolis, Soliris (wind + sun alarms) |

Not covered: dry contacts on GPIO relays, **io-homecontrol** motors,
**RTW/RTV** transmission (433.92 MHz).

---

## 📖 Usage

### MY (favorite) position

- `my_position` (default 50 %) is set through the wizard or the
  `set_my_position` service.
- **Simulated MY** (default) fits motors without a real MY position.
  HA drives the shutter to `my_position`. A short MY press on a
  physical remote triggers the same movement: the antenna hears it,
  HA drives the shutter.
- **Native MY** fits motors that memorize their own favorite. A single
  MY frame is enough: the motor stops itself at its memorized favorite,
  and no STOP frame is sent. The estimate follows and freezes on the
  target.
- The `memorize_my_position` service sends a long MY press: the motor
  memorizes its current position as the favorite (native MY only).
- These favorite semantics do **not** apply to one-button covers: MY is
  their cycle button, and favorite/position/recalibration actions are
  rejected rather than emitting an unpredictable frame.

### Device settings, editable at any time

*Settings → Devices & Services → RTS Gateway → Modify*:

- open/close travel times (down to the millisecond), tilt, step size,
  toggle command;
- up/down inversion (motor mounted upside down);
- position scale inversion (open = 0 %, closed = 100 %);
- stop method: *MY* (default) or *opposite pulse* (motors without MY).

When adding a device, only the options relevant to its type and
protocol are offered, grouped into sections.

### Removing a device

From the options flow → **Remove a device**:

- **Unpair box unchecked (default)**: the device only disappears from
  Home Assistant. The motor keeps the gateway and group addresses and
  still responds to them — it will still move on group commands.
- **Unpair box checked**: the gateway runs the guided unpairing first
  (group addresses, then its own). Each step is confirmed by the
  motor's reaction. The motor forgets these addresses and no longer
  responds to the gateway or the groups. Then the device is removed.

Physical remotes are not affected either way.

### Physical remotes

You do **not need to know the address** of your remotes. In the options
flow → **Link a physical remote**, the wizard detects the addresses
seen over the air: press a button, refresh, select.

Linked addresses show up in the `linked_remote_addresses` attribute.
They can also be typed in manually:

```yaml
service: rts_gateway.link_remote
data:
  entity_id: cover.bedroom
  remote_address: "01234567"
```

A remote's address can also be observed in the `rts_gateway_frame`
event. With the example firmware, raw bursts also show up in the
ESPHome logs with `dump: raw` on `remote_receiver`.

On HA 2027.1+, the receiver's last-received timestamp changes only
when at least one RF subscriber recognizes a frame. This gateway
returns `True` for frames from configured or linked addresses and for
its own loopback, including repeats and unsupported commands from
known addresses. It returns `False` for noise, undecodable bursts, and
unlinked addresses.

Unlinked frames still fire `rts_gateway_frame` events. Those with
supported commands also feed remote discovery; unsupported commands
remain event-only, as before. HA leaves the receiver timestamp
unchanged for unlinked frames unless another subscriber recognizes
them. Duplicate and loopback filtering are unchanged. HA 2026.12
ignores the callback result, so the same code remains compatible.

### Position drift

RTS motors have no position feedback: the estimate drifts slowly.

`recalibrate` (or the *Position recalibration* button) runs a cycle to
the nearest end stop and back — half the travel. The motor cuts at its
mechanical stop and re-anchors the estimate. The phase waits 1.3× the
configured travel time, so slightly under-measured durations still
reach the stop.

Best scheduled as a nightly automation.

### 🌀 Cover groups

Create a group from the **Add a cover group** entry (setup menu and
options flow): name, type, generated address in the reserved range,
then member selection.

Every member goes through the guided pairing sequence (Somfy
procedure):

1. The gateway holds a long PROG press. The motor does a **short
   back-and-forth** (memory open). Confirm — or open the memory
   yourself with a physical remote if the motor does not react.
2. The group's PROG press is sent. The motor reacts again (pairing
   confirmed). Confirm.

Membership (`group_addresses` on each shutter, `members` on the group)
is saved only after confirmation.

Removal follows the same principle from **Remove a cover group**, with
an optional guided unpairing of each member.

Driving the group also moves the member entities. The group's displayed
position is the **average** of its members. The group has no travel
times of its own:

- its estimate is re-anchored on the member average before every
  group command;
- its motion state (`opening`/`closing`) mirrors its live members;
- a group movement completes when the slowest member arrives.

Commands:

- **Open / close** — one frame on the group address. Motors run to
  their end stop. Member estimates follow at their own speed, without
  extra radio.
- **Position X %** — every member is commanded individually on its own
  address and stopped at X by its own timing. Direction presses use a
  single repeat (like a physical remote), spaced by their air time so
  the transceiver never sees back-to-back bursts. Stop frames keep
  their full redundancy.
- **MY, tilt, recalibration** — the mirrored estimate is kept, no
  extra radio.

The `add_to_group` / `remove_from_group` services send the same
sequence without confirmation — keep them for automations.

### Sun/wind sensors

Declare them from the add menu. Each sensor exposes two
`binary_sensor` entities (wind, sun). It also updates the
`wind_alarm`/`sun_alarm` attributes of linked shutters (`link_remote`
with the sensor's address). A declared virtual sensor address may be
linked for these attributes, but an address owned by another device is
still rejected.

For virtual transmission, use a **dedicated virtual address**, never a
cloned physical sensor or remote address. Pair that address with the
motor according to the motor manufacturer's procedure, then send both
alarm bits explicitly:

```yaml
service: rts_gateway.send_sensor_state
data:
  entity_id: binary_sensor.virtual_wind
  wind: true
  sun: false
  repeat: 3
```

The payload travels in the sensor frame's 16-bit field and does not
consume a rolling-code counter. After an accepted TX, both local HA
entities are updated; a filtered radio loopback is not applied twice.
Real Sunis/Eolis/Soliris pairing, sensor-specific RF details and motor
reactions require hardware validation. No automatic cover reaction is
built into the integration.

If a motor reacts on its own to an alarm, realign its position with
`set_position`.

**Example automation only — adapt and test it before enabling it.** Keep
people and objects clear of the motor, verify its limits and reaction,
and replace the example entity IDs. This example closes an awning when
the wind alarm turns on; it is not executed by the integration itself:

```yaml
automation:
  - alias: "Example only - wind protection"
    trigger:
      - platform: state
        entity_id: binary_sensor.virtual_wind
        to: "on"
    action:
      - service: cover.close_cover
        target:
          entity_id: cover.awning
```

---

## 🛠️ Services

| Service | Purpose |
|---|---|
| `goto_my_position` | go to the favorite position |
| `set_my_position` | save the favorite position |
| `memorize_my_position` | long MY: the motor memorizes its position (native MY) |
| `link_remote` / `unlink_remote` | link / detach a physical remote |
| `add_to_group` / `remove_from_group` | pair / unpair shutters to a group |
| `enter_programming_mode` | long PROG: the motor enters programming mode |
| `send_prog` | short PROG: pairs / unpairs the gateway's address |
| `set_position` / `set_tilt_position` | realign the estimate without moving the motor |
| `recalibrate` | nearest end stop → back to start |
| `send_command` | explicit raw RTS command (UP, DOWN, MY, STOP, PROG, STEP_*, FLAG, SUN_FLAG, TOGGLE); unvalidated 80-bit combinations are rejected |
| `send_step_command` | step with explicit size, 1-127 (80 bit) |
| `send_sensor_state` | send wind/sun bits from a declared virtual sensor (hardware validation required) |

### The `rts_gateway_frame` event

Each button press fires a **single** event, on the first frame of the
press. The air repeats (same rolling code) are not re-reported.

Fields: `address`, `command`, `command_code`, `enc_key`, `rolling_code`,
`step`, `bits`, `device` (the `radio_frequency` receiver entity that heard
the frame) and `source`. Unknown commands are emitted with `command: null`
and their raw `command_code`, but are never forwarded to entity logic.

- `remote` — a physical remote (or any other RTS transmitter);
- `gateway` — the loopback of the gateway's own transmissions. This
  requires a second receiver or an SDR: the example single-CC1101
  firmware cannot hear itself while transmitting.

---

## 📡 RTS protocol notes

### Protocols

- **56-bit RTS** (default) — the vast majority of RTS motors (Somfy
  and compatible).
- **80-bit RTS** (untested on real hardware) — step-wheel remotes
  (Modulis, Situo) and their motors. A 56-bit frame plus 3
  non-obfuscated extension bytes, with 12/14-pulse hardware sync.
- **Tilt** — on 80 bit, step-wheel commands (Step Up/Down;
  `tilt_step_percent` for the estimate, `step_size` for the frame).
  On 56 bit, a timed tilt motor (`tilt_time_ms`). A short press of a
  physical remote is read as up/down, a long press (≥ 15 repeats) as
  tilt. On RX, the received wheel `step` scales the configured tilt or
  brightness estimate by `step / step_size`; zero (or an invalid
  configured size) uses the configured per-frame estimate. Nonzero deltas
  are rounded with a minimum of one unit. This is still an estimate and
  must be calibrated with the actual remote and motor.
- The RTS frequency is **433.42 MHz**. Configure the radio with
  `frequency: 433.42MHz`.

The 80-bit TX path currently keeps its local fixed `0xA7` key and 12/14
sync pulses. `tests/test_rts_protocol.py` includes independent byte-exact
UP/STOP vectors derived from the pinned reference source. They exposed and
verify the corrected logical STOP extension `0xF1` (`b8=0x2F`, high nibble
`0xF0` in `b9`, and `b7=0xC4` initially then `0x84` on repeats). The
reference's derived keys and 12/6 active-repeat path still differ, and its
comments are contradictory. No key or RF timing was changed on that basis:
captures and hardware validation are still required before claiming
compatibility.

### Address and rolling-code rules

- **One command source per address, always.** Each RTS transmitter
  keeps its own rolling-code counter. A motor only accepts codes close
  to the last one it saw. If two sources (this gateway *and* another
  software or hub) transmit with the same address, their counters
  interleave. The motor starts dropping frames as out-of-window, and
  commands fail « at random ». The remedy is to re-pair the motor.
- That is why the integration generates a unique address per device
  and persists its rolling codes in HA storage. After a restart, the
  gateway resumes its counter and stays inside the motor's acceptance
  window. Counters wrap explicitly modulo 65536 (65535 → 0 → 1), and
  malformed stored values are normalized or reset to the initial counter.
  There is no automatic RX-based resynchronization because shared addresses
  and loopback make it unsafe. Acceptance of the zero boundary remains a
  hardware-validation item.
- Do not reuse an existing remote's address. Every RTS transmitter
  must have a unique address. Physical remotes keep their own address
  and are only *listened to* via `link_remote`, never imitated.

---

## 📋 Known limitations

- **No motor feedback.** RTS only carries button presses: every
  position is a time-based estimate. Full open/close commands
  self-verify at the end stop, but anything in between drifts slowly
  with each interrupted or unheard press. Schedule a nightly
  `recalibrate` to re-anchor the estimate (see
  [Position drift](#position-drift)).
- **Noisy 433 MHz band.** Every raw burst the gateway's receiver
  captures (including non-RTS noise from neighbors' devices) is
  forwarded to HA and decoded there. Bursts that fail the RTS
  sync/checksum are dropped silently. On a very noisy band this adds
  event-loop work.
- **A transmission can fail silently.** The gateway's radio pair (the
  ESPHome/CC1101 combo of the example firmware) can accept a command
  and radiate nothing (see the wiring warning in `esphome.yaml`).
  **The primary diagnostic is the motor's real reaction**: the
  integration logs the command, but the shutter does not move.
- **Do not rely on the loopback event** (`source: gateway`) with the
  example firmware. It switches a single CC1101 between TX and RX
  around each burst (`on_transmit`/`on_complete` in `esphome.yaml`),
  so the radio **cannot hear its own transmissions**. A loopback
  event only appears with a second receiver (another gateway) or an
  SDR, and its absence proves nothing.
- If a shutter regularly misses commands, check the radio power
  supply, the antenna and the two-pin wiring.

---

## 🔎 Troubleshooting

- **The shutter does not respond** — check that the gateway's
  `radio_frequency` entities (transmitter and receiver) are available.
  Look at the gateway logs (ESPHome logs with the example firmware)
  and the `rts_gateway_frame` events.
- **The state no longer follows the physical remote** — check that RX
  is enabled and the address is linked. Use the *Link a physical
  remote* wizard.
- **The position drifts** — run `recalibrate` (ideally as a nightly
  automation) and check the open/close travel times.
- **A command stops working after using other software** — rolling
  codes desynchronized; re-pair the motor.
- **Pairing fails** — pairing is transmit-only: the gateway does not
  need to hear anything. Holding PROG on your existing remote opens
  the motor's memory — you see the jog yourself, the gateway does not
  listen to that press. Check that the motor really entered
  programming mode, then let the wizard send PROG again. If the motor
  never reacts, check the antenna and the radio power supply.
- **The *Link a physical remote* wizard detects no address** — unlike
  pairing, this flow needs reception: press a button on the remote
  while the form is displayed, and the gateway must hear the frame.
  Check that the receiver entity is available, the antenna and the
  433.42 MHz tuning.

---

## 🗑️ Uninstalling

1. **Unpair the gateway from your motors first** (otherwise they keep
   answering it). Use the options flow → **Remove a device** with the
   unpair box checked, or the `enter_programming_mode` then `send_prog`
   services, or the motor's PROG button.
2. Then delete the entry: *Settings → Devices & Services → RTS
   Gateway → ⋮ → Delete entry*.
3. Finally remove the `custom_components/rts_gateway` folder.

---

## 🧪 Development

Use separate virtual environments for Home Assistant/tests and ESPHome,
stored outside this repository (for example as sibling directories). Their
dependency sets can conflict.

```bash
python -m venv ../rts-gateway-ha-venv
# Windows: ..\rts-gateway-ha-venv\Scripts\activate
# Linux/macOS: source ../rts-gateway-ha-venv/bin/activate
python -m pip install -r requirements_test.txt
```

```bash
python -m pytest tests/ -q                       # 518 tests
python -m mypy custom_components/rts_gateway     # strict
python -m ruff check tests custom_components/rts_gateway
```

Strict typing (Platinum checklist), 96 % coverage (gated in CI) —
configuration in `mypy.ini`.

See [SECURITY.md](SECURITY.md) for private vulnerability reporting, RTS
limitations, safe operation, and rolling-code backups. Use a second
environment such as `../rts-gateway-esphome-venv` for ESPHome commands.

GitHub Actions:

- `ci.yml` — tests, typing, lint on pushes to `main` and `feature/**`
  and on pull requests. The same workflow compiles **every board
  package** in `esphome_boards/` (one matrix job per file).
- `validate.yml` — repository validation with `hacs/action` (the
  checks the Marketplace catalog uses) on every push, pull request and
  daily.
- `release.yml` — builds and uploads `rts_gateway.zip` when a GitHub
  release is published.

### Architecture (example firmware, ESP32-S3-Zero pin map)

```
Home Assistant (rts_gateway integration)
   |  RadioFrequencyCommand (rf_protocols) via radio_frequency.async_send_command
   v
radio_frequency transmitter entity "Radio 433.42 MHz" (ir_rf_proxy)
   |  native ESPHome API
   v
ESP32: remote_transmitter -> GDO0 (GPIO8) -> CC1101 (TX)  ==>  433.42 MHz OOK
ESP32: CC1101 (RX) -> GDO2 (GPIO1) -> remote_receiver -> ir_rf_proxy
   -> radio_frequency receiver entity "Radio 433.42 MHz RX" (HA 2026.12+)
   -> raw timings -> rts_gateway decodes in Python (protocols/rts.py)
   -> cover updates + rts_gateway_frame event
```

For 56-bit TX, frame encoding (checksum, obfuscation, Manchester,
repeats) is handled by the `rf_protocols` library of the native
`radio_frequency` integration. The 80-bit encoder and both RX decoders
run in Python (`protocols/rts.py`), tested with independent vectors and
captures in `tests/test_rts_protocol.py`.

Rolling codes are persisted in HA storage (`rts_gateway.rolling_codes`).
They survive restarts — an absolute requirement not to unpair the
motors.

---

## 🙏 Acknowledgments

This project is inspired by:

- [ESPSomfy-RTS](https://github.com/rstrouse/ESPSomfy-RTS) (rstrouse) —
  opening types, tilt model, 80-bit step-wheel format.
- esphome_somfy (community ESPHome project) — RTS frame decoding on
  the ESPHome side.
- [Somfy RTS protocol](https://pushstack.wordpress.com/somfy-rts-protocol/)
  (pushstack) — RTS protocol documentation.

---

## 🤝 Contributing

Community project: issues, suggestions and pull requests are welcome
on GitHub.

---

## 📄 License

This project is released under the **MIT License** — see [LICENSE](LICENSE).
