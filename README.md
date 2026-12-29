# Dyson Lightcycle for Home Assistant

Controls Dyson Lightcycle Morph lamps over Bluetooth, through Home Assistant's
own adapter or an ESPHome Bluetooth proxy. Everything runs locally.

Each lamp gets a light (power, brightness, 2700-6500 K) and two switches: Auto
brightness and Movement. Changes made with the lamp's own buttons show up
straight away.

## Before you start

- Add the lamp to your account in the MyDyson app.
- Close the MyDyson app. A lamp may accept only one connection at a time.
- Each lamp keeps one Bluetooth connection open all the time. An ESPHome proxy
  has 3 by default.

## Install

Needs Home Assistant 2026.12 or newer.

1. Go to **Settings > Marketplace** and select **Add from link**.
2. Enter `https://github.com/zinks33/dyson-lightcycle-ha`. Home Assistant asks
   you to connect GitHub if you haven't already.
3. Open **Dyson Lightcycle**, select **Install**, then restart Home Assistant.
By hand: copy `custom_components/dyson_lightcycle` into Home Assistant's
`/config/custom_components`, then restart.

## Add a lamp

1. Go to **Settings > Devices & services**. The lamp appears under Discovered,
   named by its serial number. Select **Add**.
2. Select **Sign in to Dyson** and enter your email, password and country.
3. Enter the code Dyson emails you.
4. Add your other lamps within an hour and they won't need another sign-in.

Your email, password and code go only to Dyson and are never saved. Home
Assistant stores the lamp's key and your account ID, and from then on the lamp
works without the internet.

If you already have the lamp's key and account ID, select **Enter the lamp key
myself** instead.
To remove it, delete the lamp in Home Assistant, then delete
`/config/custom_components/dyson_lightcycle` and restart.

## Develop

- `scripts\deploy.ps1` copies the integration to Home Assistant over SSH, using
  the `homeassistant` alias. Restart Home Assistant afterwards.
- `scripts\test.ps1 -Lane dev tests -q` runs the tests against a simulated lamp,
  in a container on the Raspberry Pi.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) covers the structure and
  [docs/PROTOCOL.md](docs/PROTOCOL.md) the Bluetooth protocol.

Not affiliated with or endorsed by Dyson.
