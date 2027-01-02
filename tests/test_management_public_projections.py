"""Verify Management presents safe, usable status for non-administrators."""

from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_FUNCTION_TOOLS,
    CONF_SHARED_MEMORY_MODE,
    SHARED_MEMORY_MODES,
)
from custom_components.extended_openai_conversation_responses.management_projections import (
    conversation_settings_projection,
    overview_projection,
)


def test_overview_recovers_from_unknown_config_and_obscures_internal_diagnostics():
    issue = {"key": "functions", "label": "Function Tools", "message": "private path"}
    overview = {
        "kind": "detail",
        "agent": {
            "title": "Kitchen",
            "provider": "unrecognized-provider",
            "temporary_memory": "unrecognized-mode",
            "guest_mode": {"state": "active", "policy": "private policy"},
            "feature_status": {
                "memory": {
                    "state": "loaded",
                    "shared_memory_mode": "unrecognized-mode",
                },
                "knowledge": {"available": True},
            },
            "metadata_errors": [None, issue],
            "configuration_issue": {
                "field": CONF_FUNCTION_TOOLS,
                "message": "private YAML",
            },
        },
        "setup_health": {
            "provider_runtime": {
                "provider": "unrecognized-provider",
                "configured_api_mode": "unrecognized-mode",
                "client_loaded": True,
            },
            "web_search": {
                "available": False,
                "effective_api_mode": "unrecognized-mode",
            },
            "function_tools": {
                "valid_count": 1,
                "invalid_count": 2,
                "validation_error": "secret diagnostic",
            },
        },
        "conversations": {
            CONF_ARCHIVE_ENABLED: True,
            CONF_ARCHIVE_RETENTION_DAYS: False,
            CONF_SHARED_MEMORY_MODE: "unrecognized-mode",
        },
        "usage": {"today": 20, "latest": {"user_text": "private request"}},
        "loading": {"memory": True, "extra": False},
        "load_errors": ["ignored", issue],
    }

    projected = overview_projection(overview, is_admin=False)
    diagnostic = "Some Function Tools are unavailable. Ask an administrator to review the configuration."
    assert projected == {
        "kind": "detail",
        "agent": {
            "title": "Kitchen",
            "provider": "unknown",
            "guest_mode": {"state": "active"},
            "feature_status": {
                "memory": {"state": "loaded"},
                "knowledge": {"available": True},
            },
            "metadata_errors": [{"key": "functions", "label": "Function Tools"}],
            "configuration_issue": {
                "field": CONF_FUNCTION_TOOLS,
                "message": diagnostic,
                "repairable": True,
            },
        },
        "setup_health": {
            "provider_runtime": {"client_loaded": True},
            "web_search": {"available": False},
            "function_tools": {"invalid_count": 2, "validation_error": diagnostic},
        },
        "conversations": {CONF_ARCHIVE_ENABLED: True},
        "usage": {"restricted": True, "latest": None},
        "loading": {"memory": True},
        "load_errors": [
            {
                "key": "functions",
                "label": "Function Tools",
                "message": "Status is unavailable.",
            }
        ],
    }
    assert overview_projection(overview, is_admin=True) is overview
    assert overview["agent"]["configuration_issue"]["message"] == "private YAML"


def test_overview_keeps_valid_shared_memory_mode_and_optional_number():
    mode = next(iter(SHARED_MEMORY_MODES))
    settings = {
        CONF_SHARED_MEMORY_MODE: mode,
        CONF_ARCHIVE_ENABLED: "invalid",
        CONF_ARCHIVE_RETENTION_DAYS: None,
    }
    assert conversation_settings_projection(settings, is_admin=False) == {
        CONF_SHARED_MEMORY_MODE: mode,
        CONF_ARCHIVE_RETENTION_DAYS: None,
    }
    assert conversation_settings_projection(settings, is_admin=True) is settings
    assert overview_projection({"usage": {"today": 1}}, is_admin=False) == {
        "usage": {"restricted": True, "latest": None}
    }
