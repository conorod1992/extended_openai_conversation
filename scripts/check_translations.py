"""Check Home Assistant's shipped locale files against the integration strings."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re

COMPONENT = (
    Path(__file__).resolve().parents[1]
    / "custom_components/extended_openai_conversation_responses"
)
LANGUAGES = frozenset("de el en fr hu it ko nl pl pt pt-BR".split())
PLACEHOLDER = re.compile(r"\{[a-zA-Z_]\w*\}")
# The source uses HA references for these common values. Packaged custom
# components must contain the resolved text, even in English.
COMMON = re.compile(r"\[%key:common::config_flow::(?:error|data)::\w+%\]")
MARKUP = re.compile(r"\[.*?\]\(([^)]+)\)")
# Hassfest rejects literal URLs even when the source and all locales agree.
# Include local addresses as well, since server setup often uses one.
INLINE_URL = re.compile(
    r"(?:\b(?:https?|ftps?|scp|mqtts?|socket|socks5)://|\bwww\.)[\w\[]",
    re.IGNORECASE,
)
LITERAL = re.compile(
    r"\x60[^\x60]+\x60|(?a:\b(?:AZURE_OPENAI_AD_TOKEN|OPENAI_API_VERSION|OPENAI_BASE_URL|gpt-[\w.-]+)\b)"
)


def _unique(items: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate key {key}")
        result[key] = value
    return result


def entries(path: Path) -> dict[str, str]:
    """Read without silently accepting duplicate properties or empty leaves."""
    result = {}

    def visit(value: object, parts: tuple[str, ...]) -> None:
        if isinstance(value, dict) and value:
            for name, child in value.items():
                if not name or "." in name:
                    raise ValueError(f"invalid path segment {name!r}")
                visit(child, (*parts, name))
            return
        key = ".".join(parts)
        if not parts or not isinstance(value, str) or not value.strip():
            raise ValueError(f"expected nonempty text at {key}")
        result[key] = value

    visit(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique), ())
    return result


def differences(
    source: dict[str, str], translated: dict[str, str], *, english: bool = False
) -> list[str]:
    """Compare keys, substitution counts, URLs and examples without prescribing word order."""
    errors = [f"missing {key}" for key in sorted(source.keys() - translated.keys())]
    errors.extend(f"stale {key}" for key in sorted(translated.keys() - source.keys()))
    for key in sorted(source.keys() & translated.keys()):
        original = source[key]
        text = translated[key]
        if "[%key:" in text:
            errors.append(f"unresolved reference {key}")
        if english and not COMMON.fullmatch(original) and text != original:
            errors.append(f"English differs from source {key}")
        if Counter(PLACEHOLDER.findall(original)) != Counter(
            PLACEHOLDER.findall(text)
        ) or set(PLACEHOLDER.sub("", text)) & {"{", "}"}:
            errors.append(f"placeholders {key}")
        if Counter(MARKUP.findall(original)) != Counter(MARKUP.findall(text)):
            errors.append(f"link target {key}")
        if Counter(LITERAL.findall(original)) != Counter(LITERAL.findall(text)):
            errors.append(f"literal {key}")
        if text.count("**") != original.count("**") or text.count(
            chr(96)
        ) != original.count(chr(96)):
            errors.append(f"formatting {key}")
    return errors


def _inline_urls(strings: dict[str, str]) -> list[str]:
    """Keep links in placeholders except in HA's preview feature descriptions."""
    return [
        f"inline URL {key}"
        for key, text in sorted(strings.items())
        if INLINE_URL.search(text)
        and not re.fullmatch(r"preview_features\.[^.]+\.description", key)
    ]


def audit(component: Path = COMPONENT) -> dict[str, list[str]]:
    """Include new languages automatically and report an accidentally deleted locale."""
    locales = {path.stem: path for path in (component / "translations").glob("*.json")}
    source = entries(component / "strings.json")
    results = {lang: ["missing locale"] for lang in sorted(LANGUAGES - locales.keys())}
    if problems := _inline_urls(source):
        results["strings.json"] = problems
    for lang, path in sorted(locales.items()):
        try:
            translated = entries(path)
        except ValueError as err:
            results[lang] = [str(err)]
            continue
        results[lang] = differences(source, translated, english=lang == "en")
        results[lang].extend(_inline_urls(translated))
    return results


if __name__ == "__main__":
    report = audit()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    raise SystemExit(int(any(report.values())))
