# Security Policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately through
[GitHub Security Advisories](https://github.com/rettelx/HA-RTS-Gateway/security/advisories/new).
Do not open a public issue for a sensitive vulnerability.

Include the integration and firmware versions, the Home Assistant and
ESPHome versions, the expected and actual behavior, and reproduction steps
when possible. Do not include passwords, API keys, Home Assistant tokens,
valid rolling codes, or the contents of `.storage` files in a report.

## RTS protocol limitations

Somfy RTS has no native authentication or encryption. A rolling code is a
synchronization counter, not proof of a trusted sender. A nearby radio
transmitter can inject commands or replay captured frames; network passwords
and the ESPHome API encryption key do not change this radio-layer limitation.

Only use the gateway on trusted RF and IP networks, and protect the physical
receiver and transmitter as well as the Home Assistant host.

## Safe physical operation

- Keep people and objects clear of the travel path during pairing, testing,
  recalibration, and firmware work.
- The RTS `STOP` command used by this project is encoded as `MY` on air.
  Depending on the motor and its state, it can start movement toward a
  favorite position instead of stopping.
- `PROG` can pair or unpair a transmitter or group. Use the programming
  services only when the motor is intentionally in the required state.
- Test first with one motor and keep a paired physical remote available as a
  fallback. Unpair the gateway before uninstalling it.

Treat the ESPHome API, OTA endpoints, and fallback access point as sensitive.
Use strong, unique Wi-Fi/AP passwords and API keys, keep them in the untracked
`secrets.yaml`, and use the example firmware only on trusted networks. When
the fallback AP or captive portal is active, devices that can join that AP may
reach services exposed by the firmware.

## Rolling codes and backups

Rolling codes and device pairing data must be backed up together:

- `.storage/rts_gateway.rolling_codes`
- the RTS Gateway config entries, normally in `.storage/core.config_entries`

Protect these backups as sensitive credentials. Never edit or reset rolling
code counters manually. Restore only a matching set of files from the same
backup and pairing state. Restoring counters without the corresponding device
configuration can desynchronize the motors; in that case, use the guided
re-pairing procedure instead of copying counters from another installation.

## Development environments

Use separate virtual environments for Home Assistant/tests and ESPHome,
preferably outside this repository. Their dependency sets can conflict.
See the Development section of [README.md](README.md) for the test commands.
