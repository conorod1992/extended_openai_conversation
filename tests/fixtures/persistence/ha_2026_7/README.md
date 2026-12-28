# Files written by Extended OpenAI 7.0.2 and Home Assistant 2026.7.0

These are synthetic inputs from the published release. A newer writer can
succeed with its own reader while breaking an existing home. Keep these
examples fixed when current output changes. Put samples for a later format in
a separate directory.

| File | How it was made | What the current reader must preserve |
| --- | --- | --- |
| `stores.json` | Four files read back from disk after the real HA Store and Energy writers ran | Rule order and availability, archive ownership and all accessible Energy references including the generated battery rate. Core removes the old daily cost adjustment from Energy format 1.5 onwards. The tests also derive empty, truncated and newer rule files. Only a valid empty collection may load as empty. |
| `recorder.sql` | SQLite dump of schema 53, metadata, migration records and two temperature statistics after Recorder committed | Real HA migration, sample values, unit conversion and removal of access after exposure changes. The dump omits user events and state data and uses fixed creation times. |
| `transfer.json` | A custom EOAI backup with rules and archived turns | Successful restore and reload without changing the provider. Reject damaged sections and future formats. |
| `chat_completions.json`, `responses.json` | Tool request and result from each SDK continuation after one simulated light action | Recreate each turn through the installed SDK, confirm one service call and compare the actual continuation pair with the recorded pair. |

## Regenerate and compare

Use a disposable Linux directory and CPython 3.14. Start at the current
repository root with the release tag available. The released fixtures need
`pytest-homeassistant-custom-component` 0.13.344 and OpenAI SDK 2.21.0.
Dependency installation needs access to package sources. All test homes,
names and messages are fictitious. The SDK transport is intercepted locally.
Use the current repository’s test plugin installer so that the Bluetooth
library follows the installed Core constraints. The integration, its test
harness and the payload writer still run from the isolated release directory.
The writer creates fresh files and refuses to replace existing ones.

```bash
set -euo pipefail
repo="$PWD"
fixture="$repo/tests/fixtures/persistence/ha_2026_7"
work=$(mktemp -d)
release=7ec37a699334d3c502eaa418c21dcc46c2e019c3
test "$(git rev-parse '7.0.2^{commit}')" = "$release"
mkdir "$work/release" "$work/generated"
git archive "$release" | tar xf - -C "$work/release"
cp "$fixture/write_reference.py" "$work/release/tests_real_ha/"
cd "$work/release"
python3.14 -m venv "$work/venv"
source "$work/venv/bin/activate"
python -m pip install --upgrade pip
grep -Ev '^(gazetteer-matcher|pytest-homeassistant-custom-component)' requirements_test.txt > "$work/common.txt"
python -m pip install -r "$work/common.txt"
python "$repo/ci/install_ha_test_plugin.py" 2026.7.0 0.13.344
python ci/install_ha_dependencies.py --manifest custom_components/extended_openai_conversation_responses/manifest.json
python -m pip check
export EOAI_REFERENCE_DIR="$work/generated"
python -m pytest -q tests_real_ha/write_reference.py
for file in stores.json transfer.json recorder.sql chat_completions.json responses.json
do
    cmp "$fixture/$file" "$EOAI_REFERENCE_DIR/$file"
done
```

The writer sorts independent index definitions so that SQLAlchemy index
creation order does not change the file. A different SQLite build can still
change dump formatting. Review every difference
before changing an input. Run the reader with the **candidate** environment
from the repository root using
`python -m pytest tests_real_ha/test_historical_state_compatibility.py`.
This second step also runs in the HA compatibility matrix.
