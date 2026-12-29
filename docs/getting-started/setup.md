# First setup

Choose **OpenAI** for direct OpenAI access, **OpenAI-compatible or local** for another server, or **Azure OpenAI** for an Azure resource and deployment.

If you are using OpenAI and do not have an API key yet, see the [OpenAI API key guide](api-key.md). For global OpenAI, the API key is enough when Home Assistant has no [Base URL override](../reference/compatibility.md#base-url).

After connecting, [get your first answer](#first-answer) before you configure home control.

A fresh installation creates a Conversation agent and a separate AI Task agent. AI Task is optional and does not replace the conversation agent used by Assist. Provider credentials belong to the integration connection; multiple agents on that connection share them.

For an existing entry, see [Change or remove a provider connection](manage-connection.md).

## Connect a compatible model

1. Choose **OpenAI-compatible or local** and enter the base URL reachable from Home Assistant, including the API path. For example, a server might use `http://server.local:11434/v1`. Omit individual resources such as `/chat/completions`. HTTP sends keys and content without encryption.
2. Check the destination. Enter a key for that server. A blank field sends the placeholder `local-no-key` to servers that accept requests without a real key.
3. **List available models** requests `/models` on setup and load. The request has a 10-second limit. Turn listing off if your server cannot return a usable list. With listing off and both checks off, EOAI makes no setup request. **Use complete replies** waits for each full answer and handles servers that require an empty text field with Chat tool calls. Turn it off to allow streaming.
4. Type the exact model ID or choose a suggestion. The first 200 list entries are considered. A single valid ID is suggested. The list alone cannot confirm which models accept chat requests. Choose **Chat Completions** unless your server supports **Responses** and you want to use it.
5. Choose the optional checks. **Each request can cost money.** A short reply takes one request. The simulated tool exchange uses up to two, asking the model to look up a fictional lamp colour and return the answer. Each request allows up to 128 output tokens. These checks use complete replies, no real tools and no home data. They happen before the assistant exists and are outside its usage counters.
6. Review the model, destination and results. A failed check stops setup. Correct the settings and select the check again to retry, or leave it off to proceed unverified. Saving creates two text-only agents. The same choice is used when adding an agent to this connection.

Azure setup uses your deployment and offers the same optional checks. See [installation](installation.md#azure-openai) for the endpoint fields.

Try **What is seven plus five?** in Assist with this agent. Device lists, the date and time block and function calling start off on these connections. To enable home control later, check [model support](../reference/compatibility.md#model-ids-and-api-selection), review the prompt and choose the tools, exposed entities and call limit you want to allow. A successful simulated exchange never grants permissions. Home Assistant can still handle local commands before the agent sees them.

## Select the conversation agent

1. Open **Settings > Voice assistants**.
2. Edit the assistant you want to use.
3. Open the **Conversation agent** setting.
4. Select **Extended OpenAI Conversation (Responses)**.
5. Save the assistant.

If you have several conversation-agent entries, select the one whose configuration you want this assistant to use.

## Get your first answer {#first-answer}

Before sending a request, check the selected assistant and destination. Model calls can cost money. A normal Assist turn can include instructions, entity context or retained data even if your question is simple. Review **Assistant → Prompt & context** and **Preview effective request** first.

1. Open **Extended OpenAI** in the sidebar. On a phone, choose **Navigate**. Check **Editing assistant**. Use **Assistant → Model & provider** to check **Chat model**, **Azure underlying model** if applicable, and **Provider API format**. For direct OpenAI, start with **Auto**. For a compatible server or Azure, keep the format you tested.
2. Open **Assistant → General** to name the assistant and check the response limit. Under **Advanced request settings**, keep **Tool-call limit per request** at zero for a text-only provider test. Review **Capabilities → Function Tools** before allowing calls. Home Assistant and local rules can still act independently.
3. If you made changes, choose **Save changes**. On a phone, **Review changes** jumps to the save bar. **Save changes** applies the shared draft across sections. If the connection drops, **Refresh settings** reads back the saved values without submitting your changes again.
4. Open **Usage & Maintenance → Diagnostics**. In **Test assistant**, choose **Run diagnostics**. This can send one minimal model request. A successful **Model access** check means the configured model answered that probe. Listing models or reaching the server alone does not establish access. Check the URL and network for a connection failure, the key for an authentication error, and the model ID or Azure deployment for a model error.
5. In Assist, select the voice assistant you configured and type **What is seven plus five?** Look for **12**. A correct answer alone does not tell you which system handled it. Check **Usage & Maintenance → Usage → Recent runs** for a matching request if you retain detailed usage. If there is no corresponding run, check the selected conversation agent, local handling and Request Rules before changing your provider settings.

For a reply that is cut short, [check the model’s reply limits](../configuration.md#reply-limits). For a connection or model error, use the [troubleshooting guide](../troubleshooting.md).

## Expose entities

Home Assistant controls which entities are available to conversation agents through Assist exposure.

1. Open **Settings > Voice assistants**.
2. Open **Expose**.
3. Select the entities you want the assistant to know about or control.

Examples might include lights, switches, climate entities, media players, covers, or sensors whose state is useful in conversation.

!!! important
    Expose only the entities you want conversation agents to access. Assist exposure makes an entity eligible for access, subject to the caller's permissions. In **Extended OpenAI → Assistant → Prompt & context**, **Include exposed entity context** controls whether exposed names and current states are automatically added to model requests. It starts on for new direct OpenAI assistants and off in the compatible and Azure setup above. Check the saved choice after an upgrade. Ordinary control of an exposed entity can use Home Assistant's built-in tools.

## Test one device {#test-a-simple-request}

Only test control after you have enabled it. Choose one exposed light that is safe to operate and check its current state. Confirm the selected assistant and caller have access. Under **Assistant → General → Advanced request settings**, allow the required tool calls. Check the configured tools and any local rules first.

If the light is off, ask Assist to turn on that specific light by name. Check the actual light or its state in Home Assistant before trying again, especially if the reply was interrupted. Restore the original state afterwards. If **Prefer handling commands locally** is enabled, Home Assistant can act before a request reaches EOAI. A working light proves the control path you used, which may have been local.

## Choose a model and API mode

As an administrator, use **Assistant → Model & provider** for the model, deployment, API format and supported reasoning and sampling controls. In **Assistant → General**, check **Maximum response length (tokens)**. Changing sections preserves the assistant draft. Select **Save changes** to apply it.

Once the basic agent works, enable optional features one at a time in **Capabilities → Web search & Skills** and **Data & Memory → Memory settings**.

## Optional: enable Web Search

With direct OpenAI and a compatible Responses model, enable **Web Search** if you want the assistant to retrieve current public information.

Try:

> What's the latest Home Assistant release?

See [Web Search](../features/web-search.md) for limitations and cost considerations.

## Optional: enable persistent memory

Under **Data & Memory → Memory settings**, set **Long-term memory** to **Manual** for an introduction to persistent memory. Test as an authenticated Home Assistant user, or deliberately configure the satellite's retained-data scope under **Assistant → Voice & identity**. Unidentified voice requests are unretained by default and cannot save or retrieve persistent memories. For household scope, enable Shared Memory and choose an appropriate shared-memory mode. See [Voice Identity](../features/voice-identity.md). Save, then say:

> Remember that I prefer temperatures in Celsius.

Start a separate conversation later and ask:

> What temperature units do I prefer?

See [Persistent memory](../features/persistent-memory.md) for storage, privacy, and Automatic mode behavior.

## Optional: configure voice follow-ups

The **Listen for a follow-up** option in **Assistant → Spoken response** controls whether a compatible voice client listens for an immediate reply after the assistant responds.

- **HA Default** preserves Home Assistant behavior.
- **Always** requests a follow-up after successful responses, except Home Assistant's recognised never-mind command.
- **Conditional** lets the model indicate whether an immediate reply is expected.

See [Voice follow-ups](../features/voice-followups.md).

## Use Test agent when something looks wrong

Open **Extended OpenAI → Usage & Maintenance → Diagnostics** for the selected agent. In **Test assistant**, choose **Run diagnostics**. The integration's **Configure > Test agent** flow under **Settings > Devices & services** also remains available.

The test checks the agent configuration and performs at most one minimal model request. It does not execute Home Assistant device or service actions.

For common setup problems, see [Troubleshooting](../troubleshooting.md).
