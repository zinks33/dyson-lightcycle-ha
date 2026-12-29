# Dyson Lightcycle for Home Assistant

Controls Dyson Lightcycle Morph lamps over Bluetooth, through Home Assistant's
own adapter or an ESPHome Bluetooth proxy. Everything runs locally.

Each lamp gets a light (power, brightness, 2700-6500 K) and two switches: Auto
brightness and Movement. Changes made with the lamp's own buttons show up
straight away.

## Before you start

- **Lamp key and account ID.** The lamp only accepts its owner's key. This
  integration does not log in to Dyson; get both with `lightcycle-bridge pair`,
  which saves them as `ltk` and `accountId` in its config file.
- **One connection at a time.** Close the MyDyson app and stop
  `lightcycle-bridge` before adding a lamp.
- **Connections.** Each lamp uses one of an ESPHome proxy's 3 connections all
  the time.

## Install

1. `powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1` (needs the
   Terminal & SSH app and a `homeassistant` SSH alias).
2. Restart Home Assistant.
3. **Settings > Devices & services**: the lamp appears under Discovered.

To remove it, delete the lamp in Home Assistant, then delete
`/config/custom_components/dyson_lightcycle` and restart.

## Develop

- `scripts\test.ps1 -Lane dev tests -q` runs the tests against a simulated lamp,
  in a container on the Raspberry Pi.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) covers the structure and
  [docs/PROTOCOL.md](docs/PROTOCOL.md) the Bluetooth protocol.

Not affiliated with or endorsed by Dyson.
