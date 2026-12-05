# Installation

!!! note "Choose the documentation for your version"
    The requirements and setup below describe the development branch for the upcoming 7.0.0 release. Normal HACS release installation currently provides [6.8.3](https://github.com/conorod1992/extended_openai_conversation/releases/tag/6.8.3); follow the [6.8.3 README](https://github.com/conorod1992/extended_openai_conversation/blob/6.8.3/README.md) for its setup and features. A manual installation from `develop` includes the unreleased changes covered by this site.

This guide gets the integration installed and visible in Home Assistant. Configuration comes next in [First setup](setup.md).

## Before you begin

You need:

- **Home Assistant 2026.7.0 or newer**; see [Compatibility](../reference/compatibility.md)
- an API key for OpenAI or another compatible provider
- HACS if you want the recommended installation method

!!! note "ChatGPT and the OpenAI API are separate"
    API usage is accounted for separately from ChatGPT subscriptions, and an API key is required. Eligible subscriptions may offer [claimable OpenAI API credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits); activate them before use. Other API requests are billed according to the configured provider's account and pricing.

## Install with HACS

HACS is the recommended option for published releases because it makes installation and updates easier. Check the selected version before downloading.

1. Open **HACS** in Home Assistant.
2. In the top-right three-dot menu, select **Custom repositories**.
3. Enter this repository URL:

   ```text
   https://github.com/conorod1992/extended_openai_conversation
   ```

4. Choose **Integration** as the repository type and add the repository.
5. Find **Extended OpenAI Conversation (Responses)** and download it.
6. Restart Home Assistant when prompted.

## Manual installation

1. Download the version you intend to install: a [published release](https://github.com/conorod1992/extended_openai_conversation/releases), or the [`develop` branch](https://github.com/conorod1992/extended_openai_conversation/tree/develop) for the upcoming 7.0.0 behaviour described here.
2. Copy:

   ```text
   custom_components/extended_openai_conversation_responses
   ```

   into:

   ```text
   <your Home Assistant config>/custom_components/
   ```

3. Confirm the final path is:

   ```text
   <config>/custom_components/extended_openai_conversation_responses/
   ```

4. Restart Home Assistant.

## Add the integration

After Home Assistant restarts:

1. Open **Settings > Devices & services**.
2. Select **Add Integration**.
3. Search for **Extended OpenAI Conversation (Responses)**.
4. Choose **OpenAI** or **Azure OpenAI**, then enter the requested credentials.
5. For the global OpenAI endpoint, leave **Show advanced provider settings** off if Home Assistant has no `OPENAI_BASE_URL` environment override. A blank **Base URL** inherits that override when it is set. To use global OpenAI explicitly, enable advanced settings and enter `https://api.openai.com/v1` as the **Base URL**. For a compatible third-party endpoint, choose OpenAI with advanced settings enabled and enter that provider's URL.
6. Set **Base URL** only when your provider requires one. For Azure, enter the endpoint. Leave **API version** blank for an endpoint ending in `/openai/v1/`. For a legacy Azure endpoint, set the dated version here or in the Home Assistant process environment with `OPENAI_API_VERSION`.
7. If your Azure gateway only exposes model deployments, enable **Skip authentication** to skip the model-list check. Requests still use the supplied API key.

For an Azure API Management unified model endpoint on `azure-api.net` ending in `/llm/v1`, choose **OpenAI**, use that gateway URL under advanced provider settings, and select **Chat Completions** and the gateway's model alias in the assistant. If using an API Management subscription key as the API key, enable bearer subscription-key recognition on the gateway. [Microsoft's unified model setup](https://learn.microsoft.com/en-us/azure/api-management/unified-model-api#call-the-api-from-a-client-application) describes this setting.

For aliases EOAI does not recognize, such as `gpt` or `claude-sonnet`, configure
the assistant for text-only use. In **Assistant → Basics → Advanced request
settings**, set **Tool-call limit per request** to `0`. Leave **Conditional**
voice follow-ups off and do not select Skills or enable Web Search for that
assistant. A positive tool-call limit requires recognized tool support even
when no custom Function Tools are configured. [Model and API compatibility](../reference/compatibility.md#model-ids-and-api-selection)

If the gateway base URL includes query parameters, give each parameter a unique name and a non-empty value. For legacy Azure endpoints, set the API version in the **API version** field or in `OPENAI_API_VERSION`. The configured version takes precedence over an `api-version` parameter in the base URL.

The integration is now installed. Continue with [First setup](setup.md) to select the conversation agent and expose Home Assistant entities.

## Installing alongside the original project

This fork uses the integration domain:

```text
extended_openai_conversation_responses
```

The original project uses a different domain, so both integrations can be installed side by side. Their config entries, agents, services, events, and workspace directories are separate.

If you are moving from the original project, see [Migration](../migration.md).

## Updating

When installed through HACS, update the integration through HACS in the normal way and restart Home Assistant when required.

For a manual installation, replace the integration folder with the new version while preserving your Home Assistant configuration, then restart Home Assistant.

Before installing the upcoming 7.0.0 version or its development build, read [Upgrading this fork](../migration.md#upgrading-this-fork-to-700). Use a complete Home Assistant backup for rollback. An agent backup does not replace a backup of the integration installation and its external dependencies.
