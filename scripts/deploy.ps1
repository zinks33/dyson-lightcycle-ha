# Copy the integration to Home Assistant over SSH (Terminal & SSH app).
# Restart Home Assistant afterwards to load the new code.
param([string]$HaHost = 'homeassistant')
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$tar = Join-Path $env:TEMP 'dyson_lightcycle.tgz'

tar -czf $tar -C (Join-Path $root 'custom_components') --exclude __pycache__ dyson_lightcycle
if ($LASTEXITCODE) { throw 'tar failed' }
scp -q $tar "${HaHost}:/tmp/dyson_lightcycle.tgz"
if ($LASTEXITCODE) { throw 'copy failed' }
Remove-Item $tar

# Unpack next to the live folder, then swap, so a failed copy changes nothing.
$remote = 'set -e; cd /config/custom_components; rm -rf /tmp/dlha; mkdir /tmp/dlha; ' +
    'tar -xzf /tmp/dyson_lightcycle.tgz -C /tmp/dlha; test -f /tmp/dlha/dyson_lightcycle/manifest.json; ' +
    'rm -rf dyson_lightcycle; cp -r /tmp/dlha/dyson_lightcycle .; rm -rf /tmp/dlha /tmp/dyson_lightcycle.tgz'
ssh $HaHost $remote
if ($LASTEXITCODE) { throw 'install failed' }
'Installed. Restart Home Assistant to load it.'
