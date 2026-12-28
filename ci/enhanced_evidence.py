"""Small, privacy-preserving envelope for enhanced nightly evidence."""

from __future__ import annotations

import base64
from contextlib import suppress
from functools import lru_cache
import hashlib
from importlib.metadata import PackageNotFoundError, distribution, version
from io import BytesIO
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from typing import Any
from zipfile import ZipFile

SCHEMA = "eoai-enhanced-evidence/v1"
PRIVATE_KEYS = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|credential|secret|password|authorization|"
    r"private[_-]?content|knowledge[_-]?content|prompt(?:[_-]?(?:content|text))?|"
    r"user[_-]?text|message[_-]?content|raw[_-]?body|access[_-]?token)$",
    re.I,
)
SECRET_VALUES = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b|Bearer\s+[^\s\"']+", re.I)
CANARIES = (
    "sk-certification-canary-credential-8274",
    "PRIVATE-MEMORY-CANARY-8274",
    "PRIVATE-KNOWLEDGE-CANARY-8274",
    "SENSITIVE-PROMPT-CANARY-8274",
)


def fresh_privacy_canaries(seed: str) -> tuple[str, ...]:
    """Deterministic probes that are never added to the sanitizer's literal list."""
    suffix = hashlib.sha256(f"artifact-privacy:{seed}".encode()).hexdigest()[:24]
    return (
        f"sk-probe-{suffix}",
        f"Bearer probe-{suffix}",
        f"private-memory-{suffix}",
        f"private-prompt-{suffix}",
    )


def final_pytest_outcome(reports: dict[str, Any]) -> str:
    """Classify a test only after pytest has reported its teardown phase."""
    if not {"setup", "teardown"} <= reports.keys():
        return "incomplete"
    if any(report.failed for report in reports.values()):
        return "failed"
    if any(
        report.skipped and hasattr(report, "wasxfail") for report in reports.values()
    ):
        return "xfailed"
    if any(report.skipped for report in reports.values()):
        return "skipped"
    call = reports.get("call")
    if call is None:
        return "incomplete"
    if hasattr(call, "wasxfail"):
        return "xpassed"
    return "passed" if call.passed else "incomplete"


def evidence_filename(nodeid: str) -> str:
    """Bound fixture filenames while distinguishing every parametrized test."""
    test_name = nodeid.split("[", 1)[0]
    readable = re.sub(r"[^A-Za-z0-9_.-]+", "_", test_name).strip("._-")
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:16]
    return f"{readable[:160]}-{digest}.json"


def redact_text(value: str) -> str:
    """Remove explicit canaries and credential-shaped strings from diagnostics."""
    for canary in CANARIES:
        value = value.replace(canary, "[REDACTED]")
    return SECRET_VALUES.sub("[REDACTED]", value)


def safe(value: Any, key: str = "") -> Any:
    """Retain structural diagnostics while suppressing private payload fields."""
    if PRIVATE_KEYS.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): safe(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)[:2000]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value))[:2000]


@lru_cache
def _version(package: str) -> str | None:
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def checkout_sha() -> str:
    """Read the exercised checkout; invocation metadata cannot substitute for it."""
    root = Path(__file__).resolve().parents[1]
    try:
        return subprocess.check_output(
            [
                "git",
                "-c",
                f"safe.directory={root}",
                "-C",
                str(root),
                "rev-parse",
                "HEAD",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (
        OSError,
        subprocess.CalledProcessError,
    ):  # fmt: skip - standalone gates also run on Python 3.12
        return "unknown"


def environment_fingerprint(identity: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def prebuilt_ha_source(identity_path: Path, source_path: Path) -> str | None:
    """Read wheel provenance from independently recorded, consistent image inputs."""
    try:
        built = json.loads(identity_path.read_text(encoding="utf-8"))
        if not isinstance(built, dict):
            return None
        source = source_path.read_text(encoding="utf-8").strip()
        digest = built.pop("sha256")
        canonical = json.dumps(built, sort_keys=True, separators=(",", ":")).encode()
        if (
            re.fullmatch(r"[0-9a-f]{40}", source)
            and hashlib.sha256(canonical).hexdigest() == digest
            and f"ha_core_sha={source}" in built.get("extra", [])
            and f"homeassistant=={_version('homeassistant')}" in built.get("installed_python_packages", [])
            and built.get("python_version") == sys.version.split()[0]
        ):
            return source
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def environment_identity() -> dict[str, Any]:
    """Compact dependency identity, without installation URLs or local paths."""
    ha_source = None
    try:
        direct = distribution("homeassistant").read_text("direct_url.json")
        commit = json.loads(direct or "{}").get("vcs_info", {}).get("commit_id")
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
            ha_source = commit
    except (
        PackageNotFoundError,
        ValueError,
    ):  # fmt: skip - standalone gates also run on Python 3.12
        pass
    if ha_source is None:
        # Wheels have no pip vcs_info. The runtime launcher verifies these image
        # inputs before executing tests; never fall back to an invocation env var.
        ha_source = prebuilt_ha_source(
            Path("/opt/eoai-ci/environment.identity.json"),
            Path("/opt/eoai-ci/ha-core-sha"),
        )
    built_environment = Path("/opt/eoai-ci/environment.sha256")
    built_digest = None
    if built_environment.is_file():
        candidate = built_environment.read_text(encoding="utf-8").strip().split()[0]
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            built_digest = candidate
    image_digest = os.environ.get("EOAI_CONTAINER_DIGEST")
    if not image_digest or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
        image_digest = None
    return {
        "python": sys.version.split()[0],
        "platform": platform.system(),
        "architecture": platform.machine(),
        "packages": {
            package: _version(package)
            for package in (
                "homeassistant",
                "home-assistant-frontend",
                "openai",
                "httpx",
                "aiohttp",
                "pytest-homeassistant-custom-component",
                "pytest-homeassistant",
                "pytest-home-assistant",
            )
        },
        "homeassistant_source_commit": ha_source,
        "container_image": os.environ.get("EOAI_CONTAINER_IMAGE"),
        "container_digest": image_digest,
        "container_environment_sha256": built_digest,
    }


def envelope(**specific: Any) -> dict[str, Any]:
    """Describe exactly the checkout and environment exercised by one job."""
    sha = checkout_sha()
    identity = environment_identity()
    manifest = Path(
        "custom_components/extended_openai_conversation_responses/manifest.json"
    )
    target_version = (
        json.loads(manifest.read_text(encoding="utf-8")).get("version")
        if manifest.exists()
        else None
    )
    return {
        "schema": SCHEMA,
        "eoai_sha": sha,
        "environment": identity,
        "environment_fingerprint": environment_fingerprint(identity),
        "campaign": os.environ.get("STRESS_CAMPAIGN", "unknown"),
        "intensity": os.environ.get("STRESS_INTENSITY", "normal"),
        "seed": os.environ.get("STRESS_SEED", "unknown"),
        "ha_point": os.environ.get("HA_POINT"),
        "ha_version": _version("homeassistant"),
        "python_version": sys.version.split()[0],
        "source_version": os.environ.get("EOAI_SOURCE_VERSION"),
        "target_version": os.environ.get("EOAI_TARGET_VERSION") or target_version,
        **specific,
    }


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(safe(data), indent=2, default=str) + "\n", encoding="utf-8"
    )


def sanitize_log(source: Path, target: Path) -> None:
    """Never expose raw pytest output to the Actions log or artifact upload."""
    lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "\n".join(redact_text(line)[:2000] for line in lines[-600:]) + "\n",
        encoding="utf-8",
    )


def sanitize_directory(root: Path) -> None:
    """Normalise existing browser and Python JSON traces before upload."""
    if not root.exists():
        return
    for path in root.rglob("*.json"):
        write_json(path, json.loads(path.read_text(encoding="utf-8")))


def sanitize_browser_artifacts(root: Path) -> None:
    """Redact credential-shaped diagnostics inside retained Playwright ZIPs.

    Preserve trace structure and screenshots. User-visible UI content is not
    removed; this is the same credential-string policy as nightly logs.
    """
    if not root.exists():
        return

    def sanitized_zip(content: bytes) -> bytes:
        output = BytesIO()
        with ZipFile(BytesIO(content)) as source, ZipFile(output, "w") as target:
            for info in source.infolist():
                body = source.read(info.filename)
                # Playwright's attachment names can be extensionless hashes.
                with suppress(UnicodeDecodeError):
                    body = redact_text(body.decode("utf-8")).encode("utf-8")
                target.writestr(info, body)
        return output.getvalue()

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix == ".zip":
            path.write_bytes(sanitized_zip(path.read_bytes()))
        elif path.suffix in {".md", ".txt", ".log", ".json"}:
            path.write_text(
                redact_text(path.read_text(encoding="utf-8")), encoding="utf-8"
            )
        elif path.suffix == ".html":
            html = path.read_text(encoding="utf-8")
            # Playwright embeds report JSON in a base64 ZIP in its HTML report.
            html = re.sub(
                r'(<template id="playwrightReportBase64">data:application/zip;base64,)([^<]+)',
                lambda match: (
                    match[1]
                    + base64.b64encode(
                        sanitized_zip(base64.b64decode(match[2]))
                    ).decode()
                ),
                html,
            )
            path.write_text(redact_text(html), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "sanitize-log":
        sanitize_log(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) == 3 and sys.argv[1] == "sanitize-dir":
        sanitize_directory(Path(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] == "sanitize-browser":
        sanitize_browser_artifacts(Path(sys.argv[2]))
    else:
        raise SystemExit(
            "usage: enhanced_evidence.py sanitize-log SOURCE TARGET | sanitize-dir ROOT"
        )
