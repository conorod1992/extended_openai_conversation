# First setup

When you first add the integration, choose your provider. **OpenAI** is the normal choice for most users; choose **Azure OpenAI** only if you already use an Azure OpenAI resource.

If you are using OpenAI and do not have an API key yet, see the [OpenAI API key guide](api-key.md). For global OpenAI, the API key is enough when Home Assistant has no [Base URL override](../reference/compatibility.md#base-url).

After the provider connection succeeds, connect the integration to a Home Assistant Voice Assistant and expose the entities you want it to use.

A fresh installation creates a Conversation agent and a separate AI Task agent. AI Task is optional and does not replace the conversation agent used by Assist. Provider credentials belong to the integration connection; multiple agents on that connection share them.

For an existing entry, see [Change or remove a provider connection](manage-connection.md).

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
    Expose only the entities you want conversation agents to access. Assist exposure makes an entity eligible for access, subject to the caller's permissions. In **Extended OpenAI → Assistant → Prompt & context**, **Include exposed devices** controls whether exposed names and current states are automatically added to model requests. It starts on for new assistants and may be off on an upgraded assistant. Ordinary control of an exposed entity can use Home Assistant's built-in tools.

## Test the provider and device control {#test-a-simple-request}

First, use [Run diagnostics](#use-test-agent-when-something-looks-wrong) to test the selected assistant’s provider. It can send a minimal model request without operating devices.

Then test device control with an exposed light. If the Assist pipeline has **Prefer handling commands locally** enabled, Home Assistant can handle a simple command before it reaches EOAI. Say the following and check the light:

> Turn on the kitchen light.

Then try a request that requires several entities:

> Turn off all the lights downstairs except the hallway light.

If the assistant cannot see an entity, confirm that it is exposed to Assist and that the caller has permission to control it.

## Choose a model and API mode

As a Home Assistant administrator, open **Extended OpenAI** from the sidebar and select your conversation agent. The conversation agent's native Home Assistant configuration screen points to this panel.

For your first conversation, start with these settings.

- In **Assistant → Model & provider**, choose a **Chat model** you can access and leave **Provider API format** on **Auto**.
- In **Assistant → General**, check **Maximum response length (tokens)**.
- Leave memory and Web search off until basic conversations work.
- Keep the included Functions configuration unless you want to customize tools.

Once the basic agent works, enable additional features one at a time.

Press **Save** to apply settings. Moving between settings sections preserves the draft, but changes do not affect requests until saved. Use **Assistant → Model & provider** for supported reasoning and sampling controls; use **Capabilities → Web search & Skills** and **Data & Memory → Memory settings** for optional features.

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
