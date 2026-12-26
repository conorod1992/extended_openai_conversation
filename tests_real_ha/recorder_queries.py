"""Recorder inputs shared by native Core children and the pytest integration tests."""

from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from homeassistant.components.recorder.tasks import SynchronizeTask

GARAGE = "binary_sensor.garage"
ENTITY_LIST = [{"entity_id": GARAGE}]


async def commit_recorder(hass, instance):
    future = hass.loop.create_future()
    instance.queue_task(SynchronizeTask(future))
    await future


async def read_history(hass, name, start, end, state="on"):
    return await NativeFunction().execute(
        hass,
        {"type": "native", "name": name},
        {
            "entity_id": GARAGE,
            "state": state,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
        None,
        ENTITY_LIST,
    )
