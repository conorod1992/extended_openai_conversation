# Extended OpenAI Conversation (Responses)

> [!NOTE]
> **Development documentation — 7.0.0 is in preparation.** This README describes the `develop` branch, including its requirements and unreleased changes. The latest published release is [6.8.3](https://github.com/conorod1992/extended_openai_conversation/releases/tag/6.8.3); use the [6.8.3 README](https://github.com/conorod1992/extended_openai_conversation/blob/6.8.3/README.md) for that version. A normal HACS release installation does not include all development features described below.

Bring a more capable AI conversation agent to Home Assistant.

Extended OpenAI Conversation connects Home Assistant Assist to the OpenAI API, or a compatible provider, and adds richer Home Assistant control, memory, web search, local request handling, custom tools, voice features, privacy controls, diagnostics, and more.

It is designed to work well with a simple setup first, while keeping advanced features available when you need them.

> [!IMPORTANT]
> **ChatGPT and API usage are accounted for separately.**
>
> This integration requires an API key for OpenAI or another configured provider. Eligible ChatGPT subscriptions may offer [claimable OpenAI API credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits); these must be activated. Other API usage may be billed separately.

This project began as a fork of [jekalmin/extended_openai_conversation](https://github.com/jekalmin/extended_openai_conversation), but has since diverged substantially in features, architecture, configuration, testing, and user interface.

## Highlights

- **Home Assistant control** — work with entities exposed to Assist and call supported Home Assistant capabilities.
- **Responses API + Chat Completions** — use automatic API selection or choose a compatible mode explicitly.
- **Web Search** — let supported OpenAI models retrieve current public information when needed.
- **Conversation continuity & context management** — preserve useful conversational context while keeping long conversations bounded.
- **Temporary & Persistent Memory** — retain short-lived context with expiry or longer-term useful facts and preferences.
- **Knowledge Library** — give agents larger local reference material that can be searched on demand.
- **Request Rules & local handling** — handle familiar phrases locally, run Home Assistant actions and Function Tools, send original, captured or custom text to AI, or change model and reasoning settings for a turn or conversation. See [Request Rules](https://conorod1992.github.io/extended_openai_conversation/features/request-rules/).
- **Function Tools & Function Groups** — add custom capabilities and load large tool collections only when needed.
- **Scheduled Actions & delayed Function Tools** — schedule supported device actions, then review or cancel the pending queue in **Capabilities → Scheduled Actions**.
- **Voice Identity** — assign retained-data ownership to Assist devices/satellites; device assignments do not identify the person speaking.
- **Voice follow-ups, speech cleanup & Quiet Hours** — improve spoken conversations and manage satellite behaviour overnight.
- **Broadcast** — send one-way spoken announcements to selected Assist satellites or the whole home.
- **Guest Mode** — restrict visitor access for requests that reach EOAI. Turn off Home Assistant’s **Prefer handling commands locally** on every Assist pipeline that relies on Guest Mode and review applicable sentence triggers.
- **Conversation archive** — optionally retain searchable conversation history locally.
- **Skills** — load reusable instruction sets for an agent when needed.
- **AI Task support** — create model-backed AI Task agents.
- **Usage, request debugging, diagnostics & backups** — inspect operation and maintain or migrate individual agents.

You do **not** need to configure all of these features. A basic conversation agent can be set up with mostly default settings.

## Requests to try after setup

These examples need the linked features and access to the relevant devices or data. If the pipeline prefers local handling, Home Assistant can handle simple device commands before they reach EOAI.

| Say… | Configure… |
| --- | --- |
| “Turn off the kitchen light in twenty minutes.” | [One Execute services card for immediate, delayed and clock-time actions](https://conorod1992.github.io/extended_openai_conversation/features/delayed-function-tools/) |
| “Broadcast dinner is ready.” | [Broadcast and its built-in voice command](https://conorod1992.github.io/extended_openai_conversation/features/broadcast/) |
| “Where are the spare batteries kept?” | [A Knowledge source for household supplies](https://conorod1992.github.io/extended_openai_conversation/features/knowledge-library/) |

## Before you install

You will need:

- **Home Assistant 2026.7.0 or newer**
- an OpenAI API key, or credentials for a compatible provider
- a Home Assistant Assist pipeline if you want to use Extended OpenAI as a conversation agent

For normal Home Assistant entity knowledge and control, expose the entities you want the assistant to use under **Settings → Voice assistants → Expose**.

> [!NOTE]
> Assist exposure is not an authorization bypass. The requesting Home Assistant user's permissions still apply, and Extended OpenAI policies such as Guest Mode can further restrict access.

## Installation

### HACS

1. Open **HACS** in Home Assistant.
2. Choose **Custom repositories**.
3. Add:

   `https://github.com/conorod1992/extended_openai_conversation`

4. Select **Integration** as the repository type.
5. Install **Extended OpenAI Conversation (Responses)**.
6. Restart Home Assistant.

### Manual

Copy:

`custom_components/extended_openai_conversation_responses`

into:

`<config>/custom_components/extended_openai_conversation_responses`

and restart Home Assistant.

See the [installation guide](https://conorod1992.github.io/extended_openai_conversation/getting-started/installation/) for the full walkthrough.

## First setup

After restarting Home Assistant:

1. Open **Settings → Devices & services → Add Integration**.
2. Add **Extended OpenAI Conversation (Responses)** and configure your provider credentials.
3. Open **Extended OpenAI** from the Home Assistant sidebar and select the conversation agent you want to configure.
4. Open **Settings → Voice assistants**, edit the Assist pipeline you want to use, and select **Extended OpenAI Conversation (Responses)** as its conversation agent.
5. Under **Settings → Voice assistants → Expose**, expose a small set of entities for an initial test.
6. To test the selected provider, open **Extended OpenAI → Usage & Maintenance → Diagnostics → Test assistant → Run diagnostics**. This can send a minimal model request without operating devices.
7. Test device control separately. When **Prefer handling commands locally** is on for the Assist pipeline, Home Assistant can handle a simple command before it reaches EOAI. Try turning on an exposed light and verify that it turns on.

   > Turn on the kitchen light.

Once basic operation works, enable optional features one at a time.

For a fuller walkthrough, see [First setup](https://conorod1992.github.io/extended_openai_conversation/getting-started/setup/).

## Where configuration lives

Provider connection details are managed through Home Assistant's integration configuration. Conversation-agent behaviour is managed from the **Extended OpenAI** sidebar panel.

The management interface is organised around:

- **Assistant** — models, API behaviour, prompt/context, conversation, voice and speech
- **Capabilities** — Home Assistant access/local handling, Web search & Skills, Request Rules, Scheduled Actions, Function Tools/Groups, Quiet Hours and Guest Mode
- **Data & Memory** — memory settings, memories, Knowledge Library and conversation history
- **Usage & Maintenance** — usage, request debugging, backups, diagnostics and retention

The built-in **Guide** provides concise in-app orientation. The [full documentation](https://conorod1992.github.io/extended_openai_conversation/) is the canonical reference for feature behaviour and edge cases.

Conversation settings require a Home Assistant administrator. When you move to a page such as Memories with unsaved Assistant settings, the banner lets you save or discard that shared draft. Collections such as Function Tools and Knowledge sources have their own save controls.

## Preparing for the upcoming 7.0.0 upgrade

Back up Home Assistant before updating, and check the [release notes](https://conorod1992.github.io/extended_openai_conversation/release-notes/) and [upgrade notes](https://conorod1992.github.io/extended_openai_conversation/migration/#upgrading-this-fork-to-700). Conversation settings live in the **Extended OpenAI** sidebar panel, with reorganised sections for memory, Web search & Skills, and local handling. Saved model choices and custom prompts are preserved; untouched historical stock prompts adopt the current default. Restart Home Assistant after replacing the integration and reload the browser if it still shows the previous interface.

## Documentation

Browse the [documentation site](https://conorod1992.github.io/extended_openai_conversation/) or choose a task below.

| If you want to… | Read |
| --- | --- |
| Install the integration | [Installation](https://conorod1992.github.io/extended_openai_conversation/getting-started/installation/) |
| Connect and test a provider and exposed light | [First setup](https://conorod1992.github.io/extended_openai_conversation/getting-started/setup/) |
| Understand the main settings | [Configuration](https://conorod1992.github.io/extended_openai_conversation/configuration/) |
| Use Responses API features or a compatible provider | [Responses API](https://conorod1992.github.io/extended_openai_conversation/features/responses-api/) |
| Let the model search the web | [Web Search](https://conorod1992.github.io/extended_openai_conversation/features/web-search/) |
| Manage long conversations | [Conversation continuity](https://conorod1992.github.io/extended_openai_conversation/features/conversation-continuity/) and [Context management](https://conorod1992.github.io/extended_openai_conversation/features/context-management/) |
| Store durable facts/preferences | [Persistent Memory](https://conorod1992.github.io/extended_openai_conversation/features/persistent-memory/) |
| Store short-lived facts that expire | [Temporary Memory](https://conorod1992.github.io/extended_openai_conversation/features/temporary-memory/) |
| Give the agent larger reference material | [Knowledge Library](https://conorod1992.github.io/extended_openai_conversation/features/knowledge-library/) |
| Keep/search previous conversations | [Conversation Archive](https://conorod1992.github.io/extended_openai_conversation/features/conversation-archive/) |
| Handle predictable requests specially | [Request Rules](https://conorod1992.github.io/extended_openai_conversation/features/request-rules/) |
| Add or organise model-callable tools | [Functions](https://conorod1992.github.io/extended_openai_conversation/functions/) and [Function Groups](https://conorod1992.github.io/extended_openai_conversation/features/function-groups/) |
| Add reusable instructions for a task | [Skills](https://conorod1992.github.io/extended_openai_conversation/features/skills/) and [Manual installation](https://conorod1992.github.io/extended_openai_conversation/skills/discover-skills/) |
| Schedule, review or cancel a delayed Function Tool | [Scheduled Actions & delayed Function Tools](https://conorod1992.github.io/extended_openai_conversation/features/delayed-function-tools/) |
| Send a spoken announcement around the home | [Broadcast](https://conorod1992.github.io/extended_openai_conversation/features/broadcast/) |
| Understand entity exposure and permissions | [Home Assistant access](https://conorod1992.github.io/extended_openai_conversation/features/home-assistant-access/) |
| Choose whose saved data Assist devices can use | [Voice Identity](https://conorod1992.github.io/extended_openai_conversation/features/voice-identity/) |
| Keep Assist listening for follow-up speech | [Voice follow-ups](https://conorod1992.github.io/extended_openai_conversation/features/voice-followups/) |
| Clean spoken output | [Speech processing](https://conorod1992.github.io/extended_openai_conversation/features/speech-processing/) |
| Reduce satellite volume overnight | [Quiet Hours](https://conorod1992.github.io/extended_openai_conversation/features/quiet-hours/) |
| Restrict visitor access | [Guest Mode](https://conorod1992.github.io/extended_openai_conversation/features/guest-mode/) |
| Inspect provider usage | [Usage statistics](https://conorod1992.github.io/extended_openai_conversation/features/usage-statistics/) |
| Inspect an individual request | [Request debugging](https://conorod1992.github.io/extended_openai_conversation/features/request-debugging/) |
| Refresh model capability metadata | [Model data](https://conorod1992.github.io/extended_openai_conversation/features/model-data/) |
| Back up or restore an agent | [Backup & Restore](https://conorod1992.github.io/extended_openai_conversation/features/backup-restore/) |
| Use AI Task | [AI Task](https://conorod1992.github.io/extended_openai_conversation/features/ai-task/) |
| Migrate from the original integration | [Migration](https://conorod1992.github.io/extended_openai_conversation/migration/) |
| Diagnose a problem | [Troubleshooting](https://conorod1992.github.io/extended_openai_conversation/troubleshooting/) |

## Permissions, privacy and data

Extended OpenAI combines local Home Assistant processing/storage with requests to the AI provider you configure.

Home Assistant Assist exposure defines the normal entity set available to the assistant, but authenticated Home Assistant user permissions still apply to protected actions. Extended OpenAI policy layers such as Guest Mode can make access more restrictive; they cannot grant permissions that Home Assistant denied.

When model processing is needed, instructions, request text, available tool definitions, recent Short-term memories, and retrieved Memory or Knowledge content may be sent to the configured provider. Eligible Short-term memories can be included automatically even if they are unrelated to the question. Provider-side retention and processing are governed by that provider's policies.

Optional **Keyword + meaning** memory retrieval also sends eligible memory text and search queries to the configured embedding provider and may incur API usage. **Keyword matching** performs retrieval locally.

Memories, Knowledge Library content, Request Rules, optional archived conversations, usage data, and related integration state are stored locally in Home Assistant. Features that complete a request locally can avoid a provider request for that request.

Memory accepts sensitive content and does not filter out secrets. Keep secrets in a dedicated vault. Saved memories can appear in model requests, private backups and opt-in request debugging.

Private backups can include retained data and credentials. They are unencrypted. **Custom (private)** transfers selected sections. Agent backups exclude Scheduled Actions, global Broadcast and Quiet Hours settings, installed Skill files and external dependencies. See [Backup & Restore](https://conorod1992.github.io/extended_openai_conversation/features/backup-restore/).

## Provider compatibility

The integration supports both **Responses API** and **Chat Completions**. For most users, leave **Provider API format** on **Auto**.

Hosted Web Search requires a recognised direct OpenAI Responses endpoint and a supported model. Image, PDF and reasoning support depend on the selected model and API. Check whether your provider implements `/v1/responses` if you need Responses features.

Model capability metadata can be refreshed independently of an integration release, with bundled metadata retained as the fallback. See [Model data](https://conorod1992.github.io/extended_openai_conversation/features/model-data/).

## Reliability and testing

When changing user-visible behaviour, review the affected README, in-app Guide
and GitHub Pages articles in the same PR. Check whether setup, troubleshooting
or migration guidance also needs to change. Run `python scripts/check_docs.py`
and `mkdocs build --strict`. If you change the Guide, run the frontend checks
and rebuild the shipped assets with `node scripts/finish-frontend.mjs`.

Contributors and coding agents should run `python scripts/fix.py` before final tests or hand-off. CI checks the committed source with `ruff check custom_components/` and `ruff format --check custom_components/`; it does not apply fixes.

The integration is exercised through unit/integration tests plus genuine Home Assistant acceptance tests. Selected critical flows are also tested through a real browser against Home Assistant, including upgrade-from-a-previous-release scenarios and cross-browser smoke coverage.

Green CI cannot prove that every provider, Home Assistant installation, entity combination, or custom Function Tool will behave identically, but the test suite is designed to cover the real runtime boundaries rather than only isolated helpers.

## Debug logging

If troubleshooting requires integration debug logs, add:

```yaml
logger:
  logs:
    custom_components.extended_openai_conversation_responses: debug
```

> [!CAUTION]
> Debug logs can be verbose and may contain information you do not want to retain. Avoid leaving debug logging enabled permanently.

## Credits

Extended OpenAI Conversation (Responses) was originally forked from [jekalmin/extended_openai_conversation](https://github.com/jekalmin/extended_openai_conversation).

The upstream project's custom-function architecture and earlier Home Assistant/OpenAI integration work formed the foundation of this project.

AI-assisted development: OpenAI Codex is used in the development of this project.

Thanks to the upstream author and contributors, and to everyone contributing to Home Assistant, HACS, and the OpenAI ecosystem.
