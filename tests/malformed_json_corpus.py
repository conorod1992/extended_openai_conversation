"""JSON admission cases shared by backups, recovery journals and provider output."""

DUPLICATE_JSON_KEYS = (
    '{"value":1,"value":2}',
    r'{"nested":[{"name":"first","\u006eame":"second"}]}',
)
NONFINITE_JSON_NUMBERS = (
    "NaN",
    "Infinity",
    "-Infinity",
    "1e9999",
    "-1e9999",
    "1e99999999999999999999999999999999",
)
