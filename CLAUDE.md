# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Extended OpenAI Conversation (Responses) is a Home Assistant custom component that extends the built-in OpenAI Conversation integration. It adds a skills system, template functions, bash execution, file operations, AI Task entities, vision support, and multi-provider support (OpenAI, Azure OpenAI, compatible servers).

## Commands

### Lint & Format
```bash
# Mandatory before final testing or handing off changes. This normalizes
# repository text hygiene, applies Ruff autofixes, and formats Python:
python scripts/fix.py

# CI-equivalent, non-mutating verification:
ruff check custom_components/
ruff format --check custom_components/
```

### Frontend generated assets
```bash
# One finishing command for frontend source and test changes. It checks shipped
# JS, runs standalone tests, typecheck and Vitest, then rebuilds tracked dist/:
npm --prefix frontend ci --no-audit --no-fund
node scripts/finish-frontend.mjs
```

Files under `custom_components/extended_openai_conversation_responses/frontend/dist/` are generated build output. Never edit them manually; change frontend source and rebuild instead.

### Type Check
```bash
mypy custom_components/extended_openai_conversation_responses
```

### Tests
```bash
# All tests with coverage
pytest tests/ -v --timeout=30 --cov=custom_components/extended_openai_conversation_responses --cov-report=term-missing

# Single test file
pytest tests/functions/test_native.py -v

# Single test
pytest tests/functions/test_native.py::test_function_name -v
```

### Dev Setup
```bash
pip install -e ".[dev]"
pip install -r requirements_test.txt
```

CI dynamically fetches dependency versions from HA core's dev branch (openai, hassil, beautifulsoup4, etc.) and tests against both stable and dev Home Assistant.

## Architecture

All source lives under `custom_components/extended_openai_conversation_responses/`.

### Entry Point & Platforms
`__init__.py` sets up the OpenAI API clients and registers three platforms:
- **conversation** (`conversation.py`, `entity.py`) — `ExtendedOpenAIAgentEntity` handles user messages via `async_process()`: builds the prompt with exposed entities + skills, calls the provider with configured tools, executes permitted tool calls and iterates until completion.
- **sensor** (`sensor.py`) — per-conversation-agent Usage and Guest Mode sensors. Quiet Hours publishes a separate integration-wide binary sensor.
- **ai_task** (`ai_task.py`) — `ExtendedOpenAITaskEntity` handles AI tasks, including structured output, and can use caller-supplied Home Assistant LLM tools. Conversation custom Function Tools are not automatically available to AI Task.

### Functions (`functions/`)
Abstract `Function` base class (`functions/base.py`) with implementations in separate files: `native` (HA services), `template` (Jinja2), `script` (HA scripts), `web` (REST/scrape), `bash`, `file` (read/write/edit), `sqlite`, `composite` (chains multiple). Each is registered by type string and resolved at tool-call time.

### Skills System (`skills.py`)
`SkillManager` (singleton) discovers and loads skills from `config/extended_openai_conversation_responses/skills/`. Each skill is a directory with a `SKILL.md` file (YAML frontmatter + markdown content). `SkillMdParser` handles parsing. Skills are lazy-loaded — only metadata is kept in memory until content is requested.

### Config Flow (`config_flow.py`)
`ConfigFlow` handles initial provider setup (API key, base URL and provider). Conversation assistants use the Extended OpenAI sidebar panel for detailed model, prompt, Functions, Skills and other settings; their native Home Assistant reconfiguration flow points to that panel. AI Task retains its native subentry configuration flow.

### Services (`services.py`)
`query_image` (vision API), `change_config` (runtime config updates), `reload_skills` (rescan local Skill files).

### Security
- Workspace restriction for file operations (default: `extended_openai_conversation_responses/`)
- Shell command deny patterns (rm -rf, format, etc.)
- File size limits (1 MB), bash timeout (300s), shell output limit (10,000 chars)

## Test Structure

Tests use `pytest` with `pytest-asyncio` and `pytest-homeassistant-custom-component`. All tests are async (`asyncio_mode = "auto"` in pyproject.toml).

```
tests/
├── conftest.py              # Fixtures: hass mock, llm_context, exposed_entities, temp_db_path
├── helpers.py               # Test utilities
├── fixtures/                # Test data (functions YAML, mock responses)
└── functions/               # One test file per function type
```

## Key Conventions

- Python 3.14+, supported HA minimum 2026.7.0 (see `hacs.json` and the README)
- Ruff rules: E, W, F, I, UP, RUF, B, SIM (E501 and B008 ignored)
- Import aliases enforced: `voluptuous` → `vol`, `homeassistant.helpers.config_validation` → `cv`
- All I/O is async; use `async_add_executor_job()` for sync code
- Validate complete Memory generations before persisting a format upgrade.
  Temporary Memory housekeeping does not create model mutation receipts. Local
  Temporary Memory search uses the verified request owner and checks expiry.
- Persistent Memory embedding requests use the active provider binding, readable
  scopes and preparation deadline. The embedding cache is derived and cannot
  authorize a fact read or change the authoritative generation.
- Custom exceptions in `exceptions.py` (EntityNotFound, CallServiceError, TokenLengthExceededError, etc.)
- System prompt uses Jinja2 templates with context: `ha_name`, `exposed_entities`, `current_device_id`, `user_input`, `skills`
