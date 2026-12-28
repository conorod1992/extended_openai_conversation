"""Entity-service registrations for authorization test doubles."""

from functools import partial
from types import SimpleNamespace

from homeassistant.helpers import service


def registered_entity_service(*entity_ids):
    return SimpleNamespace(
        job=SimpleNamespace(
            target=partial(
                service.entity_service_call,
                None,
                {entity_id: object() for entity_id in entity_ids},
            )
        )
    )


def register_generic_power(hass, service_name, **delegates):
    """Keep the generic dispatcher distinct from its per-domain handlers."""
    target = SimpleNamespace(
        __module__="homeassistant.components.homeassistant.services",
        __qualname__="_async_handle_turn_service",
    )
    services = {
        "homeassistant": SimpleNamespace(job=SimpleNamespace(target=target)),
        **delegates,
    }
    hass.services.async_services_for_domain.side_effect = lambda domain: (
        {service_name: services[domain]} if domain in services else {}
    )
    hass.services.has_service.side_effect = lambda domain, name: (
        name == service_name and domain in services
    )
