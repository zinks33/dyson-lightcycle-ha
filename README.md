<p align="center">
  <img src="https://raw.githubusercontent.com/zinks33/dyson-lightcycle-ha/main/custom_components/dyson_lightcycle/brand/icon%402x.png" alt="A desk lamp shining warm to cool light" width="160">
</p>

# Dyson Lightcycle for Home Assistant

Control your Dyson Lightcycle Morph lamp from Home Assistant over Bluetooth. You
sign in to Dyson once to set it up. After that everything stays in your home,
with no internet needed.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=zinks33&repository=dyson-lightcycle-ha&category=integration)

## What you get

| Entity | What it does |
| --- | --- |
| Light | On and off, brightness, and warm to cool white (2700-6500 K) |
| Auto brightness switch | The lamp adjusts itself to the light in the room |
| Movement switch | The lamp's motion setting |

Select the lamp to open its controls. Both switches are there too, below the
brightness slider and colour presets.

Changes you make with the lamp's own buttons show up in Home Assistant too.

## Supported lamps

| Lamp | Status |
| --- | --- |
| Lightcycle Morph desk lamp (CD06) | Works, tested on two lamps |
| Solarcycle Morph floor lamp (CF06) | Should work, not tested |
| Other Dyson lights | Not supported |

If you try a lamp that isn't marked as tested, please
[say how it went](https://github.com/zinks33/dyson-lightcycle-ha/issues).

## What you need

- Home Assistant 2026.12 or newer.
- A Bluetooth adapter in Home Assistant, within range of the lamp. An ESPHome
  Bluetooth proxy may also work, but the lamps did not connect through the one
  tried so far (an ESP32-WROOM-32D).
- The lamp added to your account in the MyDyson app.

Each lamp uses one Bluetooth connection all the time.

## Install

1. Select the button above, or go to **Settings > Marketplace**, select **Add
   from link** and enter `https://github.com/zinks33/dyson-lightcycle-ha`. It
   won't show up in search until you add it. Home Assistant asks you to connect
   GitHub if you haven't already.
2. Open **Dyson Lightcycle** and select **Install**.
3. Restart Home Assistant if it asks you to.

To install by hand instead, copy `custom_components/dyson_lightcycle` into
`/config/custom_components` and restart.

## Add your lamp

1. Close the MyDyson app. The lamp may accept only one connection at a time.
2. Go to **Settings > Devices & services**. The lamp appears under Discovered,
   named by its serial number. Select **Add**.
3. Select **Sign in to Dyson** and enter your email, password and country.
4. Enter the code Dyson emails you.

Have more than one lamp? Add the others within an hour and you won't need to
sign in again.

If you already have the lamp's key and account ID, select **Enter the lamp key
myself** instead.

### Your Dyson account

Your email, password and code go only to Dyson and are never saved. Home
Assistant stores the lamp's key and your account ID, so treat your backups as
private.

## Example automation

Turn a lamp on at sunset with a warm, dim light. Replace `light.desk_lamp` with
your lamp's entity ID.

```yaml
alias: Warm lamp at sunset
triggers:
  - trigger: sun
    event: sunset
actions:
  - action: light.turn_on
    target:
      entity_id: light.desk_lamp
    data:
      brightness_pct: 40
      color_temp_kelvin: 2700
```

## Troubleshooting

**The lamp isn't discovered.** Check that it is plugged in, close the MyDyson
app, and move it closer to the Bluetooth adapter.

**The lamp keeps becoming unavailable.** This usually means a weak Bluetooth
signal. Move the lamp or the adapter closer, and keep the adapter away from USB 3
devices and metal. The lamp reconnects by itself.

**The lamp's controls are blank after an update.** Refresh the page, or close and
reopen the Home Assistant app.

**The switches show up as favourites on the Overview page.** Home Assistant adds
what you use most. Open each switch's settings and turn off **Visible**. The
switches stay in the lamp's controls.

**Dyson is rate limiting sign-in.** Wait before you try again. More attempts can
make the wait longer.

**The lamp rejected the key.** Open the lamp's three-dot menu under **Settings >
Devices & services > Dyson Lightcycle**, select **Reconfigure** and sign in
again. A wrong key can take up to two minutes to be reported.

**Something else?** [Open an issue](https://github.com/zinks33/dyson-lightcycle-ha/issues)
and attach the lamp's diagnostics, from the same three-dot menu. The lamp's key,
account ID, name and address are removed from that file.

## Remove it

Delete your lamps under **Settings > Devices & services > Dyson Lightcycle**, then
uninstall **Dyson Lightcycle** in the Marketplace.

## Develop

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) covers the structure and
  [docs/PROTOCOL.md](docs/PROTOCOL.md) the Bluetooth protocol.
- `scripts/test.ps1 -Lane dev tests -q` runs the tests against a simulated lamp.
  It needs a Docker host you can reach over SSH.
- `scripts/deploy.ps1` copies a development version to Home Assistant over SSH.

Not affiliated with or endorsed by Dyson.
