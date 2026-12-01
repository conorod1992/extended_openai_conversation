"""Measure Knowledge process RSS and responsiveness using native HA Stores."""

import argparse
import asyncio
from dataclasses import asdict
import gc
from importlib.metadata import version
import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread

from benchmark_knowledge import measure
import psutil

from custom_components.extended_openai_conversation_responses.knowledge import (
    MAX_CONTENT_LENGTH,
    MAX_SOURCES_PER_AGENT,
    HomeAssistantKnowledgeStorage,
    KnowledgeLibrary,
    KnowledgeSource,
)
from homeassistant.core import HomeAssistant

_TIMESTAMP = "2026-01-01T00:00:00+00:00"
_TERMS_PER_SOURCE = MAX_CONTENT_LENGTH // 9
_SAMPLE_INTERVAL = 0.01


def build_sources(count: int, prefix: str) -> list[KnowledgeSource]:
    """Build deterministic documents with distinct eight-character terms."""
    return [
        KnowledgeSource(
            source_id=str(index),
            title=f"Reference {index}",
            description="",
            content=" ".join(
                f"{prefix}{term:07x}"
                for term in range(
                    index * _TERMS_PER_SOURCE, (index + 1) * _TERMS_PER_SOURCE
                )
            ),
            created_at=_TIMESTAMP,
            updated_at=_TIMESTAMP,
        )
        for index in range(count)
    ]


def as_mib(size: int) -> float:
    return round(size / 1024**2, 1)


async def measure_phase(process: psutil.Process, operation) -> dict[str, int | float]:
    gc.collect()
    before = peak = process.memory_info().rss
    samples = 0
    stop = Event()

    def sample_rss() -> None:
        nonlocal peak, samples
        while not stop.wait(_SAMPLE_INTERVAL):
            peak = max(peak, process.memory_info().rss)
            samples += 1

    sampler = Thread(target=sample_rss)
    sampler.start()
    try:
        _, timing = await measure(operation)
    finally:
        stop.set()
        sampler.join()
    after = process.memory_info().rss
    return {
        "before_rss_mib": as_mib(before),
        "peak_rss_mib": as_mib(max(peak, after)),
        "after_rss_mib": as_mib(after),
        "rss_samples": samples + 2,
        **{name: round(value, 1) for name, value in timing.items()},
    }


async def run(count: int) -> dict:
    process = psutil.Process()
    with TemporaryDirectory(prefix="eoai-knowledge-memory-") as directory:
        hass = HomeAssistant(directory)
        first = HomeAssistantKnowledgeStorage(hass, "benchmark", "first")
        second = HomeAssistantKnowledgeStorage(hass, "benchmark", "second")
        baseline = as_mib(process.memory_info().rss)
        base = build_sources(count, "w")
        replacement = build_sources(count, "q")
        phases = {}
        phases["native_store_write"] = await measure_phase(
            process,
            lambda: first.async_save({"sources": [asdict(item) for item in base]}),
        )
        await second.async_save({"sources": [asdict(item) for item in replacement]})
        store_size = Path(first._store.path).stat().st_size
        library = KnowledgeLibrary(first)
        phases["first_cold_load"] = await measure_phase(
            process, library.async_initialize
        )
        indexed_terms = len(library._token_index)
        phases["single_source_edit"] = await measure_phase(
            process,
            lambda: library.async_update(
                "0", content=base[0].content.replace("w", "z")
            ),
        )
        second_library = KnowledgeLibrary(second)
        phases["second_cold_load"] = await measure_phase(
            process, second_library.async_initialize
        )
        phases["backup_replacement"] = await measure_phase(
            process, lambda: library.async_replace_backup(replacement)
        )
        if library.source_count != count or second_library.source_count != count:
            raise RuntimeError("The benchmark did not retain both complete libraries")
        if (await library.async_get("0")).content != replacement[0].content:
            raise RuntimeError(
                "The benchmark replacement did not publish its new content"
            )

    return {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "home_assistant": version("homeassistant"),
        "psutil": version("psutil"),
        "assistants": 2,
        "sources_per_assistant": count,
        "characters_per_source": len(base[0].content),
        "terms_per_source": _TERMS_PER_SOURCE,
        "indexed_terms_first_assistant": indexed_terms,
        "native_store_bytes_first_assistant": store_size,
        "baseline_rss_mib": baseline,
        "peak_rss_mib": max(phase["peak_rss_mib"] for phase in phases.values()),
        "rss_sampling_interval_ms": _SAMPLE_INTERVAL * 1000,
        "heartbeat_interval_ms": 5,
        "phases": phases,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sources", type=int, default=125, help="Sources per assistant"
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.sources <= MAX_SOURCES_PER_AGENT:
        parser.error(f"--sources must be between 1 and {MAX_SOURCES_PER_AGENT}")
    report = json.dumps(asyncio.run(run(args.sources)), indent=2)
    print(report)
    if args.output:
        args.output.write_text(report + "\n", encoding="utf-8")
