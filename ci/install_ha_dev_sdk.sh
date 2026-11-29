#!/usr/bin/env bash
set -euo pipefail

constraints="${RUNNER_TEMP:?}/ha-sdk-constraints.txt"
manifest=custom_components/extended_openai_conversation_responses/manifest.json
python -m pip install packaging
sdk="$(python ci/sdk_advisory.py "$constraints")"
case "${SDK_LANE:?}" in
  ha-dev-sdk-early-warning)
    # Exercise the upcoming pin even before EOAI's release ceiling includes it.
    # Keep Core's constraints and all other integration requirements intact.
    advisory_manifest="$RUNNER_TEMP/ha-sdk-advisory-manifest.json"
    python - "$manifest" "$advisory_manifest" "$sdk" <<'PY'
import json
from pathlib import Path
import sys

from packaging.requirements import Requirement

source, destination, sdk = sys.argv[1:]
data = json.loads(Path(source).read_text(encoding="utf-8"))
data["requirements"] = [
    f"openai=={sdk}" if Requirement(item).name.lower() == "openai" else item
    for item in data["requirements"]
]
Path(destination).write_text(json.dumps(data), encoding="utf-8")
PY
    manifest="$advisory_manifest"
    ;;
  *)
    [[ "$sdk" == "$SDK_LANE" ]]
    ;;
esac

# HA selects gazetteer and Brotli on this lane. The stable test fixture would
# install another Core build, so the native runner installs Core's own plugin.
grep -viE '^(pytest-homeassistant-custom-component|gazetteer-matcher|brotli)' \
  requirements_test.txt > "$RUNNER_TEMP/ha-sdk-test-requirements.txt"
python -m pip install --constraint "$constraints" \
  "git+https://github.com/home-assistant/core.git@${EXPECTED_HA_CORE_SHA:?}" \
  -r "$RUNNER_TEMP/ha-sdk-test-requirements.txt" "openai==$sdk" brotli
python ci/install_ha_dependencies.py --manifest "$manifest"
python -m pip check
python - "$EXPECTED_HA_CORE_SHA" "$sdk" <<'PY'
from importlib.metadata import distribution, version
import json
import sys

sha, sdk = sys.argv[1:]
origin = json.loads(distribution("homeassistant").read_text("direct_url.json"))
assert origin["vcs_info"]["commit_id"] == sha
assert version("openai") == sdk
print(f"HA {version('homeassistant')} at {sha}, OpenAI SDK {sdk}")
PY
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  printf 'HA Core `%s` pins OpenAI SDK `%s`.\n' "$EXPECTED_HA_CORE_SHA" "$sdk" >> "$GITHUB_STEP_SUMMARY"
fi
