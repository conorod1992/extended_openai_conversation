"""Fixtures for acceptance tests against a genuine Home Assistant instance."""

from pathlib import Path
import sys

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import recorder as recorder_helper
from homeassistant.setup import async_setup_component

# Keep these tests independent from tests/conftest.py, whose ``hass`` fixture is a
# deliberate MagicMock used by the fast unit/regression suite.  Adding the repository
# root here also makes ``pytest tests_real_ha/`` work outside GitHub Actions.
repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))


from custom_components.extended_openai_conversation_responses.restore_recovery import (  # noqa: E402
    _RestoreJournalStore,
)


@pytest.fixture
def hass_storage(request: pytest.FixtureRequest):
    """Select real disk I/O before Core constructs stores for OS-boundary tests."""
    if "real_store_io" in request.fixturenames:
        yield {}
        return
    from pytest_homeassistant_custom_component.common import mock_storage
    with mock_storage() as stored_data:
        yield stored_data


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Choose each instance's directory before HA constructs its storage owners."""
    # Recent Core binds Store I/O paths during construction. Relocating config_dir
    # afterward would split early Core stores from fresh restore-verification stores.
    return str(tmp_path)


@pytest.fixture(autouse=True)
async def real_ha_prerequisites(
    hass: HomeAssistant,
    enable_custom_integrations,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Initialize HA services that bootstrap normally provides before integrations."""
    # The pytest-HA shim injects serialized Store envelopes through _data rather
    # than files. Extend that shim to the strict journal reader for ordinary HA
    # tests; OS/process-fresh probes deliberately retain the actual reader.
    if "real_store_io" not in request.fixturenames:
        from homeassistant.helpers.storage import Store

        monkeypatch.setattr(
            _RestoreJournalStore, "_async_load_data", Store._async_load_data
        )
        monkeypatch.setattr(_RestoreJournalStore, "async_load", Store.async_load)
        monkeypatch.setattr(_RestoreJournalStore, "async_remove", Store.async_remove)

    # Core tests explicitly set up the Home Assistant integration before tests that
    # rely on exposed-entity preferences.  The lightweight test ``hass`` fixture does
    # not run the full bootstrap sequence itself.
    assert await async_setup_component(hass, "homeassistant", {})

    # Recorder is a hard dependency of this integration.  Normal HA bootstrap creates
    # its shared RecorderData before component setup; the standalone test fixture does
    # not.  Initialize only that bootstrap-owned data and let Home Assistant perform
    # the actual recorder component setup when resolving the integration dependency.
    if recorder_helper.DATA_RECORDER not in hass.data:
        recorder_helper.async_initialize_recorder(hass)

    # Direct backend acceptance probes deliberately execute as the system actor.
    # Conversation/service entry points replace this with their actual Context;
    # missing-authority probes must explicitly use a fresh, unbound task context.
    from custom_components.extended_openai_conversation_responses.ha_permissions import (
        bind_active_ha_context,
    )
    from tests_real_ha.recorder_lifecycle import async_finish_recorder_startup

    with bind_active_ha_context(None):
        yield

    await async_finish_recorder_startup(hass)
