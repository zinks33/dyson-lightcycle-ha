"""Print the pip requirements of Home Assistant components and their dependencies."""

import json
import sys
from pathlib import Path

import homeassistant.components

ROOT = Path(homeassistant.components.__path__[0])

seen: set[str] = set()
queue = sys.argv[1:]
requirements: set[str] = set()
while queue:
    domain = queue.pop()
    if domain in seen:
        continue
    seen.add(domain)
    manifest = json.loads((ROOT / domain / "manifest.json").read_text())
    requirements.update(manifest.get("requirements", []))
    queue += manifest.get("dependencies", []) + manifest.get("after_dependencies", [])
print("\n".join(sorted(requirements)))
