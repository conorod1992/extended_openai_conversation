"""A fresh HA instance can load EOAI independently of optional YAML."""

import pytest

from custom_components.extended_openai_conversation_responses.const import DOMAIN
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.setup import async_setup_component


@pytest.mark.parametrize("domain", [None, "rest", "scrape", "recorder", "panel_custom"])
async def test_optional_yaml_does_not_block_setup(hass, domain):
    config = {} if domain is None else {domain: {"invalid_eoai_test_option": True}}
    if domain:
        assert not await async_setup_component(hass, domain, config)
    assert await async_setup_component(hass, DOMAIN, config)
    assert hass.services.has_service(DOMAIN, "broadcast")
    assert "extended-openai" in hass.data[DATA_PANELS]
    assert not {"rest", "scrape", "recorder", "energy", "history", "panel_custom"}.intersection(
        hass.config.components
    )
