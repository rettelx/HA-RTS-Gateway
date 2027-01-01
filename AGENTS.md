# AGENTS.md

## Project overview

This repository contains:

- the `rts_gateway` Home Assistant integration (a HACS custom component);
- an example ESPHome firmware for an ESP32 with a CC1101 radio;
- the associated tests, documentation, and CI workflows.

The integration controls Somfy RTS devices at 433.42 MHz using OOK modulation, with local push and no cloud dependency.

**Architecture boundary:** ESPHome and other native `radio_frequency` platforms provide the RF transport, including raw signal reception. All RTS logic belongs to the Python integration running in Home Assistant: encoding/decoding, rolling codes, RX deduplication, command interpretation, position/tilt estimation, groups, and services. Do not move this decision logic into ESPHome or turn the example firmware into an RTS controller. The example firmware is only one possible `radio_frequency` platform; do not confuse the firmware with the Python integration.

## AGENTS.md maintenance

Update this file in the same change as any structural or important modification. This includes changes to architecture or responsibility boundaries, RF/protocol behavior, supported platforms, dependencies, build/test/validation commands, repository layout, safety/security rules, and pinned references. Document the reason for the change and any new validation requirement; do not defer the update to a later documentation pass. Keep this file in English at the repository root.

## Development environment

Use separate virtual environments for Home Assistant/tests and ESPHome, preferably outside the repository, for example `../rts-gateway-ha-venv` and `../rts-gateway-esphome-venv`. Do not mix their dependencies.

Reference versions:

- Python 3.14 in CI;
- Home Assistant 2026.12.0;
- `rf-protocols==4.3.0`;
- ESPHome 2026.10.0 in CI, with `radio_frequency` reception requiring HA 2026.12+.

Target versions and test dependencies are declared in `requirements_test.txt`; some dependencies have minimum-version constraints rather than exact pins. Check the exact pins and the active environment before diagnosing a behavior difference.

Install the test dependencies in the Home Assistant environment with:

```bash
python -m pip install -r requirements_test.txt
```

## Build, test, and validation commands

With the Home Assistant virtual environment activated, run these commands from the repository root:

```bash
python -m pytest tests/ -q --cov=custom_components/rts_gateway --cov-report=term --cov-fail-under=96
python -m mypy custom_components/rts_gateway
python -m ruff check tests custom_components/rts_gateway
git diff --check
```

The minimum coverage is 96%, and mypy is configured in strict mode (`mypy.ini`). Do not replace Ruff with a repository-wide reformat: `ruff format` is not enforced yet. `git diff --check` is an additional local hygiene check, not a step in the CI workflow.

For ESPHome, follow `.github/workflows/ci.yml` in an isolated temporary working copy: install the pinned version, create a dummy `secrets.yaml` from `secrets.yaml.example` there, select each package from `esphome_boards/*.yaml` into `esphome-ci.yaml`, and run `esphome compile esphome-ci.yaml`. CI performs its copy on an ephemeral runner; never run that copy step in a checkout containing a real `secrets.yaml`.

After adding or removing tests, update the test count stated in `README.md`.

## Repository map

- `custom_components/rts_gateway/`: HA lifecycle, config flow, entities, services, and translations.
- `custom_components/rts_gateway/protocols/`: RTS 80-bit encoding, 56-bit/80-bit decoding, and command mappings; 56-bit encoding is delegated to the `rf-protocols` library.
- `custom_components/rts_gateway/rf.py`: access to `radio_frequency` entities, TX serialization, and loopback handling.
- `custom_components/rts_gateway/rolling_code.py`: persistent per-address rolling-code counters.
- `custom_components/rts_gateway/rx_handler.py`: reception, deduplication, and dispatch to entities.
- `tests/`: unit tests and HA fakes; `tests/fakes.py` does not always replace real HA objects.
- `esphome.yaml`, `esphome_boards/`: example firmware and board variants.
- `.github/workflows/`: CI checks, ESPHome compilation, HACS validation, and releases.
- `SECURITY.md`: security, safe physical operation, and rolling-code backups.

Files under `.esphome/`, `.venv/`, and other dependency directories are not project sources. Do not treat their local `AGENTS.md` files as instructions for this repository.

## Protocol and state invariants

- Rolling codes are persistent modulo-65536 counters, including the `65535 → 0 → 1` boundary. Stored values are normalized defensively; `async_set()` accepts only integers from 0 through 65535. Never add automatic RX resynchronization: shared addresses and loopback make it unsafe. Acceptance of counter zero remains a hardware-validation item.
- RX deduplication uses `(address, rolling code, logical command)`. Raw aliases decoded to the same logical command share one press, while distinct commands such as UP and DOWN do not suppress each other. Preserve the logical maximum across receivers. Unknown frames may be emitted with `command: null` and their raw code, but must never reach entity logic.
- RF receiver callbacks return `bool` on every normal path for HA 2027.1+: `False` for short or undecodable bursts and unlinked addresses; `True` for configured/linked addresses and intentional own loopback, including repeats and unsupported commands from known addresses. Unknown frames still fire events; supported-command unknown frames feed recent-address discovery, while unsupported commands remain event-only. Unlinked frames must not update the HA receiver timestamp unless another subscriber recognizes them. Recognition never depends on event firing or entity forwarding.
- HA 2026.12 ignores the callback result but annotates callbacks as returning `None`, so keep the compatibility cast inside `rf.subscribe_receiver()` and do not weaken the handler annotation. Tests must exercise the actual subscribed callback, prove nonempty short bursts do not call the decoder, cover known/unknown addresses, repeats, unsupported commands and loopback, and retain adapter pass-through and timestamp-only receiver state tests.
- One-button types (`garage1`, `lgate1`, `cgate1`, `rgate1`) implement an independent cycle per motor, with configurable MY/UP/DOWN and MY as default. At intermediate positions, reverse the last movement direction and default to up/open (100 on the HA scale) when no history exists, matching the pinned reference; this source-based alignment still requires hardware validation. OPEN/CLOSE alias the cycle; idle STOP sends nothing. Reject target positioning, favorite, recalibration, and group membership; do not create their MY/recalibration entities or wizard fields. Manual estimate realignment remains local-only and sends no RF. Their pairing, PROG, and RX cycle interpretation require hardware validation.
- RX wheel steps scale cover/group/light estimates by `configured_delta × received_step / configured_step_size`, rounded with a minimum of one for a nonzero delta. Zero or an invalid configured size uses the configured delta. Do not apply this RX scaling to TX calculations.
- `send_sensor_state` uses a dedicated declared virtual-sensor address, explicit wind/sun payload bits, native 56-bit button `0xE`, and no rolling-code counter. It updates local HA sensor state only; loopback is filtered and no automatic motor reaction is built in. Sensor pairing, RF compatibility, and motor reactions remain unvalidated. Address collisions with devices or other sensors stay rejected.
- Validate addresses, codes, steps, repeats, commands, and protocol combinations before acquiring a counter. Repeats are limited to 0–50. Unknown TX commands raise `ValueError`; never restore the silent 80-bit fallback to MY. FLAG/SUN_FLAG/TOGGLE mappings are explicit and may have receiver-specific physical effects.
- `repeat_count` is a per-config-entry outer-burst setting (one entry per transmitter), restricted to integers 0–2 with default 2; options override data. It applies only to 56-bit commands and never changes `frame_repeats`, which remains command-specific. The initial flow passes an explicit override before the entry exists. Every later transmission and `press_air_time_s()` call must resolve the same effective value so TX locks, loopback deadlines, stop timers, and group gaps stay aligned. Changing the transmitter resets the value to 2.

## Code style and change conventions

- Keep diffs minimal and focused; do not reformat or refactor neighboring files without a reason related to the request.
- Read the code, its callers, and its tests before changing behavior.
- Keep `translations/en.json`, `translations/fr.json`, `services.yaml`, and the documentation in sync when the interface changes.
- Add a regression test for every logic or protocol fix. Use real HA objects when fakes would hide the behavior being tested.
- Keep config-flow schemas serializable by HA's `probatio.to_field_list()`; do not put custom Python callables in `vol.All()` form fields. Run custom validation explicitly in the step's submission path and cover the form with the real HA serializer.
- For the RTS codec, do not rely only on a round-trip through our own encoder: add independent vectors or a real capture, then validate on the relevant hardware.
- Do not change RF timings solely because a source differs. Document the vector, capture, or hardware test that justifies the change.
- Preserve existing uncommitted changes; inspect `git status` before any destructive operation.

## Git and pull request workflow

- Follow the existing Conventional Commits style (`feat:`, `fix:`, `docs:`, `ci:`, `chore:`) used in the repository history.
- Use a feature branch and a pull request for changes targeting `main`; do not push directly to `main` without explicit authorization.
- Run the tests, mypy, and Ruff before committing. CI runs on `main`, `feature/**`, and pull requests; do not assume that a direct push to a `dev-*` branch triggers the full CI matrix (`.github/workflows/ci.yml`).
- For releases, keep the version in `custom_components/rts_gateway/manifest.json` synchronized with the release tag. `.github/workflows/release.yml` enforces this match and builds the HACS zip.

## Safety and security boundaries

- Rolling codes are sensitive synchronization data: persist them on every transmission and never reset or manually edit them to “repair” a motor.
- Back up and restore rolling codes together with their matching config entries and pairings. Never commit `.storage`, counters, or backups containing them.
- `PROG` can pair or unpair a device. In 56-bit RTS, `STOP` is encoded as `MY` on air and may, depending on the motor, call a favorite position. The 80-bit STOP extension is distinct but remains hardware-unvalidated. Ask for explicit confirmation before changes that expand these actions.
- Validate every member and address before an RF group transmission; keep the same transmitter and the serialization locks.
- Preserve group-cycle prevention, persistence snapshot isolation, and RX deduplication by logical maximum across receivers. Changes to these mechanisms require concurrency and repeat tests.
- Never commit secrets, API keys, real rolling codes, or `.storage` files. Keep `secrets.yaml` untracked.
- Do not treat an API-accepted transmission as proof that the motor actually received the radio frame.
- For vulnerabilities, follow `SECURITY.md` and the project’s GitHub Security Advisories.

## Hardware validation and references

The README distinguishes features tested on hardware from features that are only implemented. Do not broaden that claim without evidence: 80-bit operation, lights/switches, sensors, tilt, one-button cycles, and one-button PROG pairing must not be declared hardware-validated based only on unit tests.

The `repeat_count` option reduces RF redundancy and is not hardware-validated by unit tests. Validate normal commands and long PROG/group pairing on each transmitter class. In particular, `repeat_count=0` does not guarantee that long RM4 Pro packets are accepted.

The local 80-bit encoder retains fixed key `0xA7` and 12/14 sync pulses. Independent byte-exact UP/STOP vectors verify its frame bytes and the corrected logical STOP extension `0xF1`; they are not RF acceptance captures. The reference's derived keys and 12/6 active-repeat path remain divergent. Do not change keys, syncs, or timings without independent vectors and appropriate hardware validation.

For comparisons with ESPSomfy-RTS, use this pinned revision:

`https://github.com/rstrouse/ESPSomfy-RTS/commit/eb75868adb92b3e6f5d3ead069f915d84a72efde`

The reference itself contains ambiguous comments and code paths. Compare it with vectors and hardware; do not copy it blindly.

Secondary protocol references are also pinned:

- `https://github.com/xkain/ESPSomfy-RTS/commit/d395f088b4cea4de92b1c857f6135e73cd3739f3`
- `https://github.com/xkain/ESPSomfy-RTS-enhanced/commit/f2beaa48c0adb2f67f61b9320ad43d9e005b2736`

Their device-side HTTP/WebSocket/MQTT architecture is not the target architecture, and their feature claims are not proof of implementation or hardware validation.
