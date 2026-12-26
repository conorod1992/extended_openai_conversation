"""Broad production bundle ceilings for major size regressions."""

from __future__ import annotations

import json
from pathlib import Path

DIST = Path("custom_components/extended_openai_conversation_responses/frontend/dist")
# 2026-09-27 baseline: 675,482 JS bytes, 48,540 CSS bytes, 91,651 entry bytes.
# These ceilings allow roughly 25-35% growth before flagging a review.
# 2026-11-02 review: admission retry and import recovery add about 3.7 KiB
# to the 849,603-byte pre-change JS bundle (under 0.5%). Keep finite headroom
# for this scoped feature; entry and CSS budgets remain unchanged.
# The subsequent eight-fix review adds about 10 KiB (1.2%) for retained Voice
# authoring and complete Group repair. Allow that reviewed feature growth with
# finite headroom; do not relax the separate entry or CSS ceilings.
# Reviewed private-publication ownership guards add about 1.2 KiB.
# Shared committed-import retention recovery adds under 1 KiB; keep the
# separate entry and CSS limits unchanged and less than 1 KiB of JS headroom.
# Fresh committed-recovery reads and receiving Voice baselines add 558 bytes.
# Allow 600 reviewed bytes, keeping the independent entry and CSS limits.
# Retained Discard cleanup and model-intent retirement add 209 bytes.
# Budget 873,300 total JS bytes; retain the separate entry and CSS limits.
# Uncertain policy recovery and its fresh-read cache bypass add 1,208 JS bytes.
# Budget 874,500 total JS bytes; keep entry and CSS limits unchanged.
# Competing scope reviews and uncertain interval recovery add 2,225 JS bytes.
# Budget 876,800 total JS bytes; keep entry and CSS limits unchanged.
# Owned read-only reconnect retries add a further 885 JS bytes.
# Budget 877,700 total JS bytes; keep entry and CSS limits unchanged.
# Explicit interval recovery intent and retained review decisions add 969 bytes.
# Budget 878,700 total JS bytes; keep entry and CSS limits unchanged.
# Sequencing independent reviews adds under 200 bytes. Keep each retained
# configuration's dismissal independently, without relaxing entry/CSS limits.
# Owned interval read reconciliation and guarded native-input updates add
# about 1.6 KiB, including submission tracking and read certificates. Keep finite
# headroom and the separate entry/CSS ceilings.
# Expired finite Guest activation now requires an explicit future end or
# indefinite choice. The local validation adds 243 reviewed JS bytes.
# The reviewed Azure route binding and provider-aware lookup allowance keeps
# the separate entry and CSS limits intact.
# Native-selector admission and lossless context/reset handling add 225 JS bytes.
# Budget 250 bytes for these correctness fixes; entry and CSS limits stay fixed.
# Scoped compact-choice styling and Quiet Hours unavailable messaging add 650
# measured JS bytes (882,120 -> 882,770). Budget 700 bytes, retaining the
# independently fixed management entry and CSS ceilings.
# Bounded reverse transcript paging adds 358 minified JS bytes to 882,770.
# Allow 400 reviewed bytes; the management-entry and CSS limits stay unchanged.
# The Broadcast switch, ownership guards, legacy opt-out guidance and Guide
# add 4,367 JS bytes (883,128 -> 887,495). Keep the reviewed 887,500 ceiling;
# keep the independent management-entry and CSS ceilings unchanged.
# Retained Broadcast setting controls need 19 more bytes for owned cleanup.
# Allow 887,550 total JS bytes; keep the entry and CSS ceilings unchanged.
# The consolidated Overview, contextual editor guidance and accessible capture
# switch add 3,626 JS bytes (under 0.5%). Allow 891,300 bytes for this reviewed
# presentation change; retain the independent entry and CSS ceilings.
# Memory instant ordering and validated create/update/duplicate acknowledgement
# add 1,602 JS bytes (890,720 -> 892,322, under 0.2%). Retain the independent
# entry/CSS limits and a measured total-JS ceiling with under 100 bytes headroom.
# Rejecting incomplete numeric input and offering reasoning captures add 343
# minified JS bytes (892,243 -> 892,586). Keep a 14-byte margin.
# Restore retention notices, reasoning guards and Usage drill-down add 2,148
# bytes (892,586 -> 894,734). Allow 16 bytes of headroom for the combined change.
# Satellite-aware tool discovery and Unicode-aware Knowledge validation add
# 913 bytes (894,648 -> 895,561). Keep 39 bytes of headroom for the total.
# Conversation search drafts and Quiet Hours replacement controls bring the
# minified JS bundle to 898,856 bytes. Allow 44 bytes of total JS headroom.
# Scheduled Actions increases the measured management entry by 837 bytes
# (119,626 -> 120,463); allow 37 bytes of headroom. Keep total JS/CSS unchanged.
# The five-batch lifecycle and recovery fixes add 5,863 minified JS bytes
# (898,853 -> 904,716). Keep the existing management-entry and CSS ceilings.
# Voice assignment reconciliation and renewed Broadcast tracking add 2,486
# minified JS bytes (904,716 -> 907,202). Allow 98 bytes of total JS headroom.
# Voice duplicate removal, registry freshness and retained-draft alias checks
# add 352 minified JS bytes (907,202 -> 907,554). Allow 21 bytes of total headroom.
# Authoritative Voice registry refresh reconciliation adds 167 minified JS
# bytes (907,554 -> 907,721). Allow 24 bytes of total JS headroom.
# Scoped, ordered Voice registry reads add 479 minified JS bytes
# (907,721 -> 908,200). Allow 25 bytes of total JS headroom.
# Broadcast reconciliation and Overview, Voice, and Memory status fixes add
# 2,904 minified JS bytes (908,200 -> 911,104). Keep 26 bytes of headroom.
# The persistent Assistant actions menu and layout fixes add 1,742 minified JS
# bytes (918,163 -> 919,905). Keep 26 bytes of total JS headroom.
# The retained Memories heading and Overview labels add 286 minified JS bytes.
# Keep 26 bytes of total JS headroom and retain the entry and CSS limits.
# Clarifying the in-app Guide and Request Rules help adds 865 minified JS bytes
# (920,217 -> 921,082). Keep the CSS and entry limits.
# Quiet Hours committed-policy recovery adds 426 minified JS bytes
# (921,079 -> 921,505). Retain the CSS and management entry limits.
# Pending Management fixes already measured 923,279 JS and 120,979 entry
# bytes. Cancellation acknowledgement and History focus recovery add 323 JS
# bytes, 270 in the entry. Keep the existing CSS ceiling and 36 bytes or less
# of headroom in the measured JS budgets.
# Retained-field inspection and download add 3,156 bytes to the lazy frontend
# bundle. The independent management-entry and CSS ceilings remain fixed.
# The Request Debugging session and cache labels add 120 lazy JS bytes.
# Broadcast monitoring, saved settings reconciliation and delivery explanations
# bring total JS to 929,572 bytes. Keep 48 bytes of total headroom.
# Memory diagnostics and bounded search retention total 930,922 bytes after
# deduplication. Keep 53 bytes of total headroom and the existing CSS and entry limits.
# Scheduled Action health, cleanup and local timestamps add 1,583 lazy JS bytes.
# Voice Identity confirmation adds a shared-policy preload reference. The
# management entry measures 121,300 bytes; keep five bytes of headroom.
# Knowledge read-only inspection and creation receipt recovery bring total JS
# to 934,272 bytes after moving the editor logic into the lazy Knowledge route.
# The management entry and CSS retain their independent limits.
# Usage calendar provenance, reported measurements and repair projections add
# roughly 2.6 KiB to the total. Keep the independent entry and CSS limits.
# Incomplete provider measurement and omission labels add 554 lazy JS bytes.
# Matching accounting generations across dashboard reads adds 248 lazy JS bytes.
# Overview snapshot validation and section recovery add about 4.7 KiB across JS assets.
# Panel read retirement, permission transitions and authoring recovery add about 10.6 KiB across JS assets.
# Overview focus, catalogue acknowledgement and frontend recovery add about 10.7 KiB across JS assets.
# Centering and the document gutter bring total JS to 964,497 bytes, with
# 129,274 bytes in the management entry.
# The recovery follow-up adds around 4.4 kB of total JS and 1.8 kB to the entry.
# Retention repair, exposure fallback and owned history transitions add 553 JS bytes.
# Usage restore impact and Archive page recovery bring total JS to 970,480
# bytes. Retain the independent management-entry and CSS ceilings.
# Request Rule group counts and defaults add 299 bytes of total JavaScript.
# Native Home Assistant sidebar access adds about 1 kB to the management shell.
# Usability follow-up adds grouped settings, scoped actions, and mobile request summaries.
# Camera permissions and debugging, shortcuts, timing upgrades and live
# model controls on the mobile shell bring JS to 993,171 bytes. HA fragment
# navigation and assistant isolation add 251 bytes, including 57 in the entry.
# Request Rule creation modes, satellite replay settings and requested-call
# help bring total JS to 995,897 bytes. Keep the existing entry and CSS limits.
# Diagnostics Model Test Bench adds the virtual switch comparison controls.
# Tier verification and optional third choice add about 1.6 kB.
# Comparison statistics and timing guidance add about 1.8 kB.
# Large-home selection and provider usage details add about 1.4 kB.
# Keep the separate CSS and management entry limits.
# Request Rule skip summaries and trial Usage invalidation bring JS to 1,007,658 bytes.
# Searchable reply limits, diagnostic repair links, associated control
# descriptions and the speech correction choice add 2,352 JS bytes.
# Entry and CSS stay unchanged.
CEILINGS = {"javascript": 1_010_100, "css": 65_000, "management_entry": 132_500}


def measure(dist: Path) -> dict[str, int]:
    manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
    entries = [
        item
        for item in manifest.values()
        if item.get("isEntry") and item.get("name") == "management"
    ]
    if len(entries) != 1:
        raise ValueError("Expected exactly one management entry in the Vite manifest")
    assets = list((dist / "assets").iterdir())
    return {
        "javascript": sum(
            path.stat().st_size for path in assets if path.suffix == ".js"
        ),
        "css": sum(path.stat().st_size for path in assets if path.suffix == ".css"),
        "management_entry": (dist / entries[0]["file"]).stat().st_size,
    }


def main() -> None:
    results = measure(DIST)
    failures = []
    for name, size in results.items():
        ceiling = CEILINGS[name]
        print(f"{name}: {size:,} bytes; ceiling {ceiling:,} bytes")
        if size > ceiling:
            failures.append(
                f"{name} exceeds its production bundle ceiling by {size - ceiling:,} bytes"
            )
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
