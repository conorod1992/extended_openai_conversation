"""Report and bound the complete panel, startup assets and first lazy imports."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

DIST = Path("custom_components/extended_openai_conversation_responses/frontend/dist")
# Preserve the existing package and entry limits. Moving code into a dependency
# should not make startup appear cheaper. The December 2026 management build
# loads three scripts and a stylesheet (~112 KB gzip). Its largest additional
# static graph, the configuration editor, brings that to ~144 KB gzip.
CEILINGS = {
    "javascript": 1_010_100,
    "css": 65_000,
    "management_entry": 132_500,
    "startup_javascript": 342_000,
    "startup_gzip": 115_000,
    "startup_requests": 4,
    "startup_plus_one_import_gzip": 148_000,
}


def _static_files(manifest: dict, key: str) -> set[str]:
    """Visit each static dependency once, including styles referenced by URL."""
    pending = [key]
    seen = set()
    files = set()
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        if module not in manifest:
            raise ValueError(f"Missing static dependency {module} of {key}")
        part = manifest[module]
        files.add(part["file"])
        files.update(part.get("css", []))
        files.update(part.get("assets", []))
        pending.extend(part.get("imports", []))
    return files


def measure(dist: Path) -> dict[str, int]:
    manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
    entries = [key for key, part in manifest.items() if part.get("isEntry")]
    if len(entries) != 1 or manifest[entries[0]].get("name") != "management":
        raise ValueError("Expected exactly one management entry in the Vite manifest")

    raw = {}
    compressed = {}
    for path in (dist / "assets").rglob("*"):
        if path.suffix not in {".js", ".css"}:
            continue
        file = path.relative_to(dist).as_posix()
        data = path.read_bytes()
        encoded = path.with_suffix(path.suffix + ".gz").read_bytes()
        if gzip.decompress(encoded) != data:
            raise ValueError(f"Stale compressed frontend asset {file}")
        raw[file] = len(data)
        compressed[file] = len(encoded)

    def transfer(files: set[str]) -> int:
        missing = files - compressed.keys()
        if missing:
            raise ValueError(
                f"Missing or unmeasured frontend assets: {sorted(missing)}"
            )
        return sum(compressed[file] for file in files)

    entry = entries[0]
    startup = _static_files(manifest, entry)
    # The compatibility gate imports the panel immediately on capable browsers.
    if entry.endswith("/management-bootstrap.js"):
        targets = manifest[entry].get("dynamicImports", [])
        if manifest[entry].get("imports") or len(targets) != 1:
            raise ValueError("Expected an isolated bootstrap and one panel import")
        startup.update(_static_files(manifest, targets[0]))
    initial = transfer(startup)
    lazy = set()
    for key, part in manifest.items():
        # A shared dependency can be a dynamic target without a separate
        # entry flag. For example, the retention page also supplies helper text.
        lazy.update(part.get("dynamicImports", []))
        if part.get("isDynamicEntry"):
            lazy.add(key)
    largest = initial
    for key in lazy:
        largest = max(largest, transfer(startup | _static_files(manifest, key)))
    return {
        "javascript": sum(size for file, size in raw.items() if file.endswith(".js")),
        "css": sum(size for file, size in raw.items() if file.endswith(".css")),
        "management_entry": raw[manifest[entry]["file"]],
        "startup_javascript": sum(
            raw[file] for file in startup if file.endswith(".js")
        ),
        "startup_gzip": initial,
        "startup_requests": len(startup),
        "startup_plus_one_import_gzip": largest,
    }


def main() -> None:
    results = measure(DIST)
    failures = []
    for name, size in results.items():
        ceiling = CEILINGS[name]
        units = "requests" if name == "startup_requests" else "bytes"
        print(f"{name}: {size:,} {units}; ceiling {ceiling:,} {units}")
        if size > ceiling:
            failures.append(
                f"{name} exceeds its production bundle ceiling by {size - ceiling:,} {units}"
            )
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
