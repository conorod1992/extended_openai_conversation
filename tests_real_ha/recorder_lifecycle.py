"""Cross the Recorder startup queue before a fixture or test sends final write."""

from homeassistant.components import recorder
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant


async def async_finish_recorder_startup(hass: HomeAssistant) -> None:
    """Let Recorder process its first batch before it receives a stop.

    A short flow can end after the database opens but before the startup batch
    runs. A stop in that batch can be cleared before Recorder waits for more
    work. An explicit final write can also stop Recorder while Core still runs.
    """
    if (
        hass.is_running
        and "recorder" in hass.config.components
        and recorder.get_instance(hass).is_alive()
    ):
        from pytest_homeassistant_custom_component.components.recorder.common import (
            async_recorder_block_till_done,
        )

        await async_recorder_block_till_done(hass)


async def async_fire_final_write(hass: HomeAssistant) -> None:
    """Flush real Home Assistant stores and wait for shutdown listeners."""
    await async_finish_recorder_startup(hass)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
