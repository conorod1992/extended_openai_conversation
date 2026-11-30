"""Tests for SqliteFunction using yaml definitions."""

import pytest

# Import Tools and test helpers
from custom_components.extended_openai_conversation_responses.functions import (
    SqliteFunction,
)
from tests.helpers import prepare_function_tool_from_yaml


class TestSqliteFunctionYaml:
    """Test SqliteFunction using yaml definitions."""

    @pytest.fixture
    def function(self):
        """Create TemplateFunction instance."""
        return SqliteFunction()

    async def test_execute_sqlite_from_yaml(
        self, hass, function, temp_db_path, exposed_entities, llm_context
    ):
        """Test SQLite query execution from yaml definition."""
        import sqlite3

        # Add sensor.living_room_temperature to exposed entities for this test
        exposed_entities = [
            *exposed_entities,
            {
                "entity_id": "sensor.living_room_temperature",
                "name": "Living Room Temperature",
                "state": "23.5",
                "aliases": [],
            },
        ]

        # Update the database schema to match the new query
        conn = sqlite3.connect(str(temp_db_path))
        cursor = conn.cursor()

        # Drop old table and create new one with last_updated_ts
        cursor.execute("DROP TABLE IF EXISTS states")
        cursor.execute("""
            CREATE TABLE states (
                entity_id TEXT,
                state TEXT,
                last_updated_ts INTEGER
            )
        """)

        # Insert test data with timestamps
        import time

        current_time = int(time.time())
        cursor.executemany(
            "INSERT INTO states VALUES (?, ?, ?)",
            [
                ("sensor.living_room_temperature", "22.5", current_time - 3600),
                ("sensor.living_room_temperature", "23.0", current_time - 1800),
                ("sensor.living_room_temperature", "23.5", current_time - 900),
            ],
        )
        conn.commit()
        conn.close()

        # Load function from yaml
        function_tool = prepare_function_tool_from_yaml("sqlite_example.yaml")
        function_config = function_tool["function"]

        # Add db_url to function_config
        function_config["db_url"] = f"file:{temp_db_path}"

        # Arguments based on yaml spec parameters
        arguments = {"sensor_name": "sensor.living_room_temperature", "hours": 24}

        result = await function.execute(
            hass, function_config, arguments, llm_context, exposed_entities
        )

        # Result should be a list of temperature records
        assert isinstance(result, list)
        assert len(result) > 0
        # Most recent record should be first (DESC order)
        assert result[0]["state"] == "23.5"


@pytest.mark.parametrize(
    ("limit", "value"),
    [
        ("timeout", float("nan")),
        ("timeout", float("inf")),
        ("timeout", True),
        ("max_rows", True),
        ("max_rows", 2.5),
        ("max_rows", 0),
        ("max_result_bytes", 1024.5),
    ],
)
async def test_resource_limits_are_validated_before_sqlite_io(
    hass, temp_db_path, limit, value
):
    import voluptuous as vol

    from homeassistant.exceptions import HomeAssistantError

    function = SqliteFunction()
    config = {
        "type": "sqlite",
        "db_url": f"file:{temp_db_path}",
        "query": "SELECT 1",
        limit: value,
    }
    with pytest.raises(vol.Invalid, match=limit):
        function.data_schema(config)
    with pytest.raises(HomeAssistantError, match=limit):
        await function.execute(hass, config, {}, None, [])
    hass.async_add_executor_job.assert_not_called()


async def test_integer_limits_keep_legacy_exact_numeric_values(hass, temp_db_path):
    function = SqliteFunction()
    config = {
        "type": "sqlite",
        "db_url": f"file:{temp_db_path}",
        "query": "SELECT 1 AS value",
        "max_rows": "1",
        "max_result_bytes": 2048.0,
        "timeout": "1.5",
    }
    function.validate_schema(config)
    assert await function.execute(hass, config, {}, None, []) == [{"value": 1}]
@pytest.mark.parametrize("literal", ["1e999", "-1e999"])
async def test_sqlite_rejects_nonfinite_result_instead_of_json_null(
    hass, temp_db_path, literal
):
    from homeassistant.exceptions import HomeAssistantError

    with pytest.raises(HomeAssistantError, match="non-finite"):
        await SqliteFunction().execute(
            hass,
            {"db_url": f"file:{temp_db_path}", "query": f"SELECT {literal} AS value"},
            {},
            None,
            [],
        )
