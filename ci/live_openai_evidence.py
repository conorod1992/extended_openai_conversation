"""Names and schema shared by the standalone live runner and release gate."""

LIVE_OPENAI_WORKFLOW = "live-openai-release-models.yml"
LIVE_OPENAI_MODELS = ("gpt-6.2-sol", "gpt-6.2-astra")
LIVE_OPENAI_JOURNEYS = (
    "device_state",
    "function_tool",
    "persistent_memory",
    "knowledge_library",
    "hosted_web_search",
)
LIVE_OPENAI_REPORT = "live-openai-full-e2e-report.json"
LIVE_OPENAI_SCHEMA = 1
CACHE_JOURNEY = "prompt_cache"


def live_openai_journeys(profile: str) -> tuple[str, ...]:
    if profile == "release":
        return (*LIVE_OPENAI_JOURNEYS, CACHE_JOURNEY)
    if profile == "cache":
        return (CACHE_JOURNEY,)
    if profile == "standard":
        return LIVE_OPENAI_JOURNEYS
    raise ValueError(f"Unknown live OpenAI profile: {profile}")


def live_openai_artifact_name(source_sha: str, attempt: int, model: str) -> str:
    return f"live-openai-full-e2e-{source_sha}-attempt-{attempt}-{model}"
