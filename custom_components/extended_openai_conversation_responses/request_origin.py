"""Physical request origin retained across HA's reduced LLMContext boundary."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er


class _Origin(NamedTuple):
    entity_id: str | None
    identity: tuple[str, str] | None
    registry_id: str | None
    device_id: str | None


_NO_ORIGIN = _Origin(None, None, None, None)
_REQUEST_SATELLITE: ContextVar[_Origin] = ContextVar(
    "extended_openai_request_satellite", default=_NO_ORIGIN
)


def _origin(hass: HomeAssistant, satellite_id: str | None) -> _Origin:
    entry = registered_satellite(hass, satellite_id)
    return _Origin(
        satellite_id,
        _registry_identity(entry),
        getattr(entry, "id", None),
        getattr(entry, "device_id", None),
    )


def request_satellite_changed(hass: HomeAssistant) -> bool:
    """Check for reassignment while an unsigned voice request was waiting."""
    origin = _REQUEST_SATELLITE.get()
    return origin != _origin(hass, origin.entity_id)


@contextmanager
def bind_request_satellite(
    hass: HomeAssistant, satellite_id: str | None
) -> Iterator[None]:
    """Bind each invocation, including absent origins, and restore its caller."""
    token = _REQUEST_SATELLITE.set(_origin(hass, satellite_id))
    try:
        yield
    finally:
        _REQUEST_SATELLITE.reset(token)


def get_request_satellite() -> str | None:
    """Return the trusted invocation's satellite, never model-supplied arguments."""
    return _REQUEST_SATELLITE.get().entity_id


def get_request_satellite_identity() -> tuple[str, str] | None:
    """Return the registry identity at invocation, including an absent binding."""
    return _REQUEST_SATELLITE.get().identity


def registered_satellite(
    hass: HomeAssistant, satellite_id: str | None
) -> er.RegistryEntry | None:
    """Read the current registry binding for a trusted Assist satellite ID."""
    if not isinstance(satellite_id, str) or not satellite_id.startswith(
        "assist_satellite."
    ):
        return None
    try:
        return er.async_get(hass).async_get(satellite_id)
    except AttributeError, KeyError, TypeError:
        return None


def satellite_registry_identity(
    hass: HomeAssistant, satellite_id: str | None
) -> tuple[str, str] | None:
    """Return the integration and stable unique ID rather than the entity name."""
    return _registry_identity(registered_satellite(hass, satellite_id))


def _registry_identity(entry: er.RegistryEntry | None) -> tuple[str, str] | None:
    if entry is None:
        return None
    platform = getattr(entry, "platform", None)
    unique_id = getattr(entry, "unique_id", None)
    if (
        isinstance(platform, str)
        and platform
        and isinstance(unique_id, str)
        and unique_id
    ):
        return platform, unique_id
    return None
