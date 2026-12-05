"""Initialize the integration-owned workspace before File or Bash execution."""

from pathlib import Path

from homeassistant.core import HomeAssistant


async def async_ensure_workspace(
    hass: HomeAssistant, path: Path, *, target: Path
) -> None:
    """Create the default workspace only when the operation uses it."""
    await hass.async_add_executor_job(ensure_workspace, path, target)


def ensure_workspace(path: Path, target: Path) -> None:
    """Resolve the default workspace and create it when needed."""
    if target.is_relative_to(path.resolve()):
        path.mkdir(parents=True, exist_ok=True)
