"""The production frontend manifest owns shipped asset registration."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from ci import check_frontend_bundle as bundle
from custom_components.extended_openai_conversation_responses import frontend_assets

COMPONENT = Path(frontend_assets.__file__).parent
FRONTEND = COMPONENT / "frontend"
DIST = FRONTEND / "dist"


def _manifest() -> dict[str, dict]:
    return json.loads((DIST / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_has_one_public_management_entry() -> None:
    entries = [entry for entry in _manifest().values() if entry.get("isEntry") is True]
    assert [entry.get("name") for entry in entries] == ["management"]
    assert entries[0]["file"].startswith("assets/management-")
    assert (DIST / entries[0]["file"]).is_file()


def test_manifest_dynamic_chunks_all_exist() -> None:
    manifest = _manifest()
    for source, entry in manifest.items():
        assert (DIST / entry["file"]).is_file(), source
        for dependency in (*entry.get("imports", []), *entry.get("dynamicImports", [])):
            assert dependency in manifest, f"{source} references missing {dependency}"
            assert (DIST / manifest[dependency]["file"]).is_file()


def test_management_bundle_fits_package_and_initial_delivery_limits() -> None:
    sizes = bundle.measure(DIST)
    assert sizes.keys() == bundle.CEILINGS.keys()
    for name, value in sizes.items():
        assert 0 < value <= bundle.CEILINGS[name], name
    panel = next(
        part for part in _manifest().values() if part.get("name") == "management-core"
    )
    assert sizes["startup_javascript"] >= (
        sizes["management_entry"] + (DIST / panel["file"]).stat().st_size
    )
    assert sizes["startup_gzip"] < sizes["startup_plus_one_import_gzip"]


@pytest.fixture
def package(tmp_path: Path) -> Path:
    assets = tmp_path / "assets"
    assets.mkdir()
    manifest = {
        "entry": {
            "name": "management",
            "isEntry": True,
            "imports": ["shared", "helper"],
            "dynamicImports": ["first", "second"],
            "assets": ["assets/main.css"],
        },
        "shared": {"imports": ["helper"], "css": ["assets/main.css"]},
        "helper": {"imports": ["shared"]},
        "first": {
            "imports": ["shared", "detail"],
            "dynamicImports": ["second"],
        },
        "detail": {},
        "second": {"isDynamicEntry": True, "imports": ["shared"]},
    }
    for key, part in manifest.items():
        part["file"] = f"assets/{key}.js"
    for filename in ["main.css", *(f"{key}.js" for key in manifest), "compat.js"]:
        data = filename.encode()
        (assets / filename).write_bytes(data)
        (assets / (filename + ".gz")).write_bytes(gzip.compress(data, mtime=0))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_bundle_counts_static_cycles_once_and_bounds_one_lazy_graph(
    package: Path,
) -> None:
    actual = bundle.measure(package)
    startup = ["entry.js", "shared.js", "helper.js", "main.css"]
    largest = [*startup, "first.js", "detail.js"]
    assert actual["startup_requests"] == 4
    assert actual["management_entry"] == len("entry.js")
    assert actual["startup_javascript"] == sum(map(len, startup[:3]))
    assert actual["css"] == len("main.css")
    assert actual["javascript"] == sum(
        map(len, [*startup[:3], "first.js", "detail.js", "second.js", "compat.js"])
    )
    for key, files in [
        ("startup_gzip", startup),
        ("startup_plus_one_import_gzip", largest),
    ]:
        assert actual[key] == sum(
            (package / "assets" / (f + ".gz")).stat().st_size for f in files
        )


def test_bundle_rejects_missing_or_stale_assets(package: Path) -> None:
    helper = package / "assets" / "helper.js"
    helper.write_bytes(b"changed")
    with pytest.raises(ValueError, match=r"Stale.*helper\.js"):
        bundle.measure(package)
    helper.unlink()
    with pytest.raises(ValueError, match=r"Missing.*helper\.js"):
        bundle.measure(package)
    (package / "assets" / "second.js.gz").unlink()
    with pytest.raises(FileNotFoundError, match=r"second\.js\.gz"):
        bundle.measure(package)


def test_bundle_rejects_unresolved_imports_and_duplicate_entry(package: Path) -> None:
    path = package / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["shared"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="Missing static dependency shared"):
        bundle.measure(package)
    manifest["second"]["isEntry"] = True
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one"):
        bundle.measure(package)


def test_bundle_check_fails_on_startup_growth(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundle, "DIST", package)
    bundle.main()
    monkeypatch.setitem(bundle.CEILINGS, "startup_requests", 3)
    with pytest.raises(SystemExit, match="startup_requests exceeds"):
        bundle.main()
