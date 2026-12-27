# Installation

!!! note "Choose the documentation for your version"
    This page follows the development version. If your installer shows only two providers, use the instructions for [7.0.2](https://github.com/conorod1992/extended_openai_conversation/blob/7.0.2/docs/getting-started/installation.md). Earlier releases have different requirements. [6.8.3 README](https://github.com/conorod1992/extended_openai_conversation/blob/6.8.3/README.md)

This guide gets the integration installed and visible in Home Assistant. Configuration comes next in [First setup](setup.md).

## Before you begin

You need:

- **Home Assistant 2026.7.0 or newer**; see [Compatibility](../reference/compatibility.md)
- an API key if your provider requires one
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

1. Download the integration from [GitHub Releases](https://github.com/conorod1992/extended_openai_conversation/releases). The [`develop` branch](https://github.com/conorod1992/extended_openai_conversation/tree/develop) is available for testing development builds.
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
4. Give the connection a name you will recognize. Choose where Extended OpenAI should send requests.

### OpenAI

Enter the key for OpenAI. Leave **Show advanced provider settings** off for global OpenAI unless the Home Assistant process sets `OPENAI_BASE_URL`. In that case enable advanced settings and enter `https://api.openai.com/v1` to select the global endpoint explicitly.

### OpenAI-compatible or local

Choose **OpenAI-compatible or local** for another provider, a local model or a unified model gateway. Follow [Connect a compatible model](setup.md#connect-a-compatible-model) to select the server, model and API format. You can finish without sending a model request.

For an Azure API Management unified model endpoint on `azure-api.net` ending in `/llm/v1`, use this option and select **Chat Completions** and the gateway's model alias. If using an API Management subscription key as the API key, enable bearer subscription-key recognition on the gateway. [Microsoft's unified model setup](https://learn.microsoft.com/en-us/azure/api-management/unified-model-api#call-the-api-from-a-client-application) describes this setting.

### Azure OpenAI

Enter your Azure endpoint and key. For endpoints ending in `/openai/v1/`, leave **API version** blank. For a dated endpoint, set the version here or in `OPENAI_API_VERSION`. If your gateway exposes only deployments, enable **Skip the model list check**. Your requests still use the key.

Enter the **Deployment name** and, if known, the **Underlying Azure model**. The deployment name goes to the endpoint. The underlying model helps EOAI choose supported settings. Follow the [optional checks](setup.md#connect-a-compatible-model) before saving.

### Gateway parameters

If the gateway base URL includes query parameters, give each parameter a unique name and a non-empty value. For legacy Azure endpoints, set the API version in the **API version** field or in `OPENAI_API_VERSION`. The configured version takes precedence over an `api-version` parameter in the base URL.

The integration is now installed. Continue with [First setup](setup.md) to try a text reply and select the conversation agent.

## Installing alongside the original project

This fork uses the integration domain:

```text
extended_openai_conversation_responses
```

The original project uses a different domain, so both integrations can be installed side by side. Their config entries, agents, services, events, and workspace directories are separate.

If you are moving from the original project, see [Migration](../migration.md).

## Updating

Save or copy unsaved edits before updating. An open tab may recover a draft
when Home Assistant reconnects. If a recovery dialog appears, copy the edits
before refreshing or closing the tab. The Function editor keeps its
unsaved draft in the current page's memory.

When installed through HACS, update the integration through HACS in the normal way and restart Home Assistant when required.

For a manual installation, replace the integration folder with the new version while preserving your Home Assistant configuration, then restart Home Assistant.

Before upgrading to 7.0.0, read [Upgrading this fork](../migration.md#upgrading-this-fork-to-700). Use a complete Home Assistant backup for rollback. An agent backup does not replace a backup of the integration installation and its external dependencies.
