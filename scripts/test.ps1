# Run pytest in a container on the Raspberry Pi (this PC has no Python).
# Usage: scripts\test.ps1 -Lane lib tests/lib -q
param(
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9-]+$')][string]$Lane,
    [Parameter(ValueFromRemainingArguments)][string[]]$PytestArgs = @('-q')
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$tar = Join-Path $env:TEMP "dlha-$Lane.tgz"
$remote = "/tmp/dlha-$Lane"

$items = 'custom_components', 'tests', 'scripts', 'pyproject.toml', 'requirements_test.txt' |
    Where-Object { Test-Path (Join-Path $root $_) }
tar -czf $tar -C $root --exclude __pycache__ @items
if ($LASTEXITCODE) { throw 'tar failed' }
ssh homelab "rm -rf $remote && mkdir -p $remote"
if ($LASTEXITCODE) { throw 'could not prepare the Pi' }
scp -q $tar "homelab:$remote.tgz"
if ($LASTEXITCODE) { throw 'copy failed' }
Remove-Item $tar

$quoted = ($PytestArgs | ForEach-Object { "'" + ($_ -replace "'", "'\''") + "'" }) -join ' '
# Dependencies are baked into the image, rebuilt only when requirements change.
ssh homelab "set -e; tar -xzf $remote.tgz -C $remote; rm $remote.tgz; sudo docker build -q -t dlha-test -f $remote/scripts/Dockerfile.test $remote >/dev/null; sudo docker run --rm --network none -v ${remote}:/src:ro -w /src dlha-test python -m pytest -p no:cacheprovider $quoted"
exit $LASTEXITCODE
