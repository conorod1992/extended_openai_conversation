"""Tripwires for dynamically discovered frontend control reachability coverage."""

from __future__ import annotations

import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = (
    ROOT / "custom_components" / "extended_openai_conversation_responses" / "frontend"
)
INVENTORY = ROOT / "tests_stress" / "frontend_control_reachability_inventory.json"
ROUTES = ROOT / "tests_stress" / "frontend_route_inventory.json"
SPEC = ROOT / "tests_browser" / "control-reachability.spec.mjs"
STRESS_CONFIG = ROOT / "playwright.stress.config.mjs"

INTERACTIVE_MARKER = re.compile(
    r"<(?:button|input|select|textarea|summary|a)\b"
    r"|<ha-selector\b"
    r"|role=[\"'](?:button|switch|checkbox|link|tab)[\"']"
)


def _payload() -> dict:
    return json.loads(INVENTORY.read_text(encoding="utf-8"))


def _actual_source_markers() -> dict[str, int]:
    result: dict[str, int] = {}
    for path in sorted(FRONTEND.glob("*.js")):
        count = len(INTERACTIVE_MARKER.findall(path.read_text(encoding="utf-8")))
        if count:
            result[path.name] = count
    return result


def test_interactive_frontend_markup_requires_reviewed_inventory_update() -> None:
    """Adding/removing/moving interactive markup cannot silently escape review."""
    payload = _payload()
    actual = _actual_source_markers()

    assert payload["schema_version"] == 1
    assert actual == payload["files"], (
        "Interactive frontend markup changed. Update the reviewed reachability "
        "inventory and ensure the new/changed controls are exercised by the "
        "dynamic browser campaign."
    )
    assert sum(actual.values()) == payload["expected_total_markers"]


def test_reachability_campaign_covers_every_shipped_route_and_viewport_class() -> None:
    payload = _payload()
    route_payload = json.loads(ROUTES.read_text(encoding="utf-8"))
    source = SPEC.read_text(encoding="utf-8")

    assert "frontend_route_inventory.json" in source
    assert "frontend_control_reachability_inventory.json" in source
    assert set(route_payload["routes"])
    assert len(payload["viewports"]) >= 5
    widths = {item["width"] for item in payload["viewports"]}
    heights = {item["height"] for item in payload["viewports"]}
    assert min(widths) <= 360
    assert any(700 <= width <= 800 for width in widths)
    assert max(widths) >= 1400
    assert min(heights) <= 640

    for marker in (
        "scrollIntoView({block:",
        "boundingBox",
        "click({trial: true",
        "scrollWidth",
        "clientWidth",
        "details",
        "dialog",
        "popover",
    ):
        assert marker in source


def test_reachability_campaign_is_part_of_normal_and_nightly_browser_discovery() -> (
    None
):
    """The .spec file is normal CI-discovered and explicitly retained nightly."""
    spec = SPEC.read_text(encoding="utf-8")
    stress = STRESS_CONFIG.read_text(encoding="utf-8")
    assert (
        'test.describe("all rendered controls remain reachable across shipped routes and viewports"'
        in spec
    )
    assert '"control-reachability.spec.mjs"' in stress
    contract = json.loads(
        (ROOT / "tests_stress/nightly_execution_contract.json").read_text(
            encoding="utf-8"
        )
    )
    reviewed = set(contract["browser"]["browser"])
    prefix = (
        "tests_browser/control-reachability.spec.mjs::chromium::"
        "control-reachability.spec.mjs::"
    )
    inventory = _payload()
    routes = json.loads(ROUTES.read_text(encoding="utf-8"))["routes"]
    sections = {route.split("/", 1)[0] for route in routes}
    groups = inventory["route_groups"]
    assert all(groups.values())
    grouped = [part for group in groups.values() for part in group]
    assert sorted(grouped) == sorted(sections)
    for viewport in inventory["viewports"]:
        assert (
            prefix
            + f"conditional recovery controls remain reachable ({viewport['name']})"
        ) in reviewed
        for group in groups:
            assert (
                prefix
                + "all rendered controls remain reachable across shipped routes and viewports::"
                + f"reachable controls: {viewport['name']} / {group}"
            ) in reviewed


def test_review_controls_account_for_both_mobile_save_footers() -> None:
    controls = next(
        entry
        for entry in _payload()["conditional_controls"]
        if entry["source"] == "management-mobile-shell.js"
        and "[data-review=config]" in entry["selectors"]
    )
    assert controls["selectors"] == ["[data-review=config]", "[data-review=page]"]
    mobile = (ROOT / controls["browser_spec"]).read_text(encoding="utf-8")
    for selector in controls["selectors"]:
        assert selector in mobile
    for footer in ("#save-page", "#save-config"):
        assert footer in mobile
    assert "[data-review=config]" in SPEC.read_text(encoding="utf-8")


def test_conditional_group_repair_controls_have_reviewed_browser_coverage() -> None:
    controls = _payload()["conditional_controls"]
    group_controls = next(
        item for item in controls if item["source"] == "management-function-repair.js"
    )
    assert group_controls["selectors"] == [
        ".group-repair-entry .edit-group",
        ".group-repair-entry .delete-group",
    ]
    spec = (ROOT / group_controls["browser_spec"]).read_text(encoding="utf-8")
    assert "reachabilityInventory.viewports" in spec
    assert "page.setViewportSize" in spec
    assert ".group-repair-entry" in spec
    for selector in (".edit-group", ".delete-group"):
        assert selector in spec
    assert "acceptConfirmation(panel)" in spec
    assert "#group-save" in spec


def test_usage_pagination_controls_have_reviewed_browser_coverage() -> None:
    controls = next(
        item
        for item in _payload()["conditional_controls"]
        if item["source"] == "usage-chart.js"
    )
    assert controls["selectors"] == [
        "#usage-request-previous",
        "#usage-request-next",
        "#usage-request-retry",
        "[data-usage-recent-run-id]",
        "[data-usage-all-requests]",
    ]
    spec = (ROOT / controls["browser_spec"]).read_text(encoding="utf-8")
    assert "reachabilityInventory.viewports" in spec
    assert "page.setViewportSize" in spec
    for selector in controls["selectors"]:
        assert selector in spec


def test_complete_group_repair_controls_have_reviewed_browser_coverage() -> None:
    controls = next(
        item for item in _payload()["conditional_controls"]
        if item["source"] == "function-group-collection-repair.js"
    )
    spec = (ROOT / controls["browser_spec"]).read_text(encoding="utf-8")
    assert controls["selectors"] == [
        "#group-collection-editor", "#group-collection-guests",
        "#group-collection-save", "#group-collection-discard",
    ]
    for selector in controls["selectors"]:
        assert selector in spec
    for scenario in ("non-list", "missing-id", "numeric-id", "duplicate-id", "releaseGroupCollection"):
        assert scenario in spec
