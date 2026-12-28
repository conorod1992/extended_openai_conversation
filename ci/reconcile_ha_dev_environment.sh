#!/usr/bin/env bash
set -euo pipefail

REQUIREMENTS_FILE="${1:-requirements_test.txt}"
MANIFEST_FILE="${2:-custom_components/extended_openai_conversation_responses/manifest.json}"
MEDIA_MARKER="${3:-/tmp/eoai-ha-dev-media-dependencies.ready}"

# Core is already installed from the selected commit. Resolve the project's
# test tools alongside the actual manifests under that Core's constraints.
# The runner obtains its native pytest helpers from the same commit.
python ci/install_ha_dependencies.py --manifest "$MANIFEST_FILE" \
  --dev-test-requirements "$REQUIREMENTS_FILE"
python ci/install_ha_media_dependencies.py --marker "$MEDIA_MARKER"
python ci/check_ha_dev_environment.py
