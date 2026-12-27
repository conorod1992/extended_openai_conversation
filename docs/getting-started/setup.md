# First setup

Choose **OpenAI** for direct OpenAI access, **OpenAI-compatible or local** for another server, or **Azure OpenAI** for an Azure resource and deployment.

If you are using OpenAI and do not have an API key yet, see the [OpenAI API key guide](api-key.md). For global OpenAI, the API key is enough when Home Assistant has no [Base URL override](../reference/compatibility.md#base-url).

After connecting, try a short text question before you configure home control.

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

## Expose entities

Home Assistant controls which entities are available to conversation agents through Assist exposure.

1. Open **Settings > Voice assistants**.
2. Open **Expose**.
3. Select the entities you want the assistant to know about or control.

Examples might include lights, switches, climate entities, media players, covers, or sensors whose state is useful in conversation.

!!! important
    Expose only the entities you want conversation agents to access. Assist exposure makes an entity eligible for access, subject to the caller's permissions. In **Extended OpenAI → Assistant → Prompt & context**, **Include exposed devices** controls whether exposed names and current states are automatically added to model requests. It starts on for new direct OpenAI assistants and off in the compatible and Azure setup above. Check the saved choice after an upgrade. Ordinary control of an exposed entity can use Home Assistant's built-in tools.

## Test the provider and device control {#test-a-simple-request}

First, use [Run diagnostics](#use-test-agent-when-something-looks-wrong) to test the selected assistant’s provider. It can send a minimal model request without operating devices.

Only test device control after enabling it. Choose an exposed light that is safe to operate. If the Assist pipeline has **Prefer handling commands locally** enabled, Home Assistant can handle a simple command before it reaches EOAI. Say the following and check the light:

> Turn on the kitchen light.

Then try a request that requires several entities:

> Turn off all the lights downstairs except the hallway light.

If the assistant cannot see an entity, confirm that it is exposed to Assist and that the caller has permission to control it.

## Choose a model and API mode

As a Home Assistant administrator, open **Extended OpenAI** from the sidebar, select your conversation agent, and open **Assistant → General**. The conversation agent's native Home Assistant configuration screen points to this panel.

For a first setup, it is usually best to:

- choose the model you want to use
- for direct OpenAI, leave **Provider API format** on **Auto** under **Advanced request settings**
- leave memory and Web search off until basic conversations work
- leave tools off for unfamiliar models

Once the basic agent works, enable additional features one at a time.

Press **Save** to apply settings. Moving between settings sections preserves the draft, but changes do not affect requests until saved. Use **Assistant → Model & responses** for supported reasoning and sampling controls; use **Capabilities → Web search & Skills** and **Data & Memory → Memory settings** for optional features.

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

The **Listen for a follow-up** option in **Assistant → General** controls whether a compatible voice client listens for an immediate reply after the assistant responds.

- **HA Default** preserves Home Assistant behavior.
- **Always** requests a follow-up after successful responses, except Home Assistant's recognised never-mind command.
- **Conditional** lets the model indicate whether an immediate reply is expected.

See [Voice follow-ups](../features/voice-followups.md).

## Use Test agent when something looks wrong

Open **Extended OpenAI → Usage & Maintenance → Diagnostics** for the selected agent. In **Test assistant**, choose **Run diagnostics**. The integration's **Configure > Test agent** flow under **Settings > Devices & services** also remains available.

The test checks the agent configuration and performs at most one minimal model request. It does not execute Home Assistant device or service actions.

For common setup problems, see [Troubleshooting](../troubleshooting.md).
