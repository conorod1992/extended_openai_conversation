# Home Assistant LLM Tools

Home Assistant LLM Tools are capabilities supplied by Home Assistant or installed
integrations and services. A custom ExtendedOpenAI Function contains a definition
you own. An HA LLM Tool is a reference to a capability owned elsewhere: its current
description, input schema and implementation come from Home Assistant at runtime.
There is no editable YAML or duplicate-definition action for these cards.

## Use a Home Assistant tool

1. Select the conversation assistant and open **Capabilities → Function Tools**. Choose **+ Add**, then **Use a Home Assistant tool**.
2. Select **Preview device** if you need a specific satellite’s capabilities, such as timers. Previewing a device gives you a list for review. Each conversation uses its own device and permissions.
3. Search by name, description or source. You can select multiple **Sources** or leave them unselected to see all. Choose individual tools or **Select all shown**. Already-added tools are marked.
4. Review the selected count. Search and source filters can hide selections. **Clear filters** shows them again. **Clear selection** starts over.
5. Choose a Function Group or **No group**. Review the source and selected count before choosing the **Add** button. Guest Mode and [Read-only assistant](../features/read-only-assistant.md) keep these tools inactive.

## If something is missing

- **No results**. Clear filters, check the selected satellite and verify that the integration provides tools through a [Home Assistant LLM API](https://contributors.home-assistant.io/core/internals/llm-api/). An ordinary action may need a [Function Tool](index.md) instead.
- **Unavailable source**. Check the integration and its server. For MCP, review [MCP Client](https://www.home-assistant.io/integrations/mcp/) under **Settings → Devices & services**. Enable it only if you intend to use it. If Home Assistant denied access, check the account’s permissions.
- **Unavailable selection**. Choose an available device and group. Switch back to the original device or use **Remove unavailable selections** before adding the rest.
- **Invalid or ambiguous tool**. Check the original integration for updates or duplicate names. If **Send delayed actions to Function Tools** hides Home Assistant’s scheduling tool, review [delayed command routing](../features/local-handling.md#send-delayed-actions-to-function-tools).

Choose **Refresh tools** after correcting the source. A source may be unavailable without giving EOAI a specific reason. Check that the selected tools still match your intent before saving.

## What is saved

Bulk addition saves **only those individual tools selected at that time**. Tools
introduced by future updates are never automatically exposed. A source is not
necessarily an integration: it can be a contribution from an integration into the
Assist API, or a complete registered LLM API combining capabilities. MCP servers
appear through Home Assistant's registered MCP APIs; their availability depends on
that integration and its remote server. The picker shows the original tool name
alongside its source. If several servers offer the same tool, choose the intended
server. A change to the display prefix alone leaves the saved selection intact.

The card's Enabled switch controls exposure for this agent. Disabling retains the
reference and group membership. Removing deletes only this agent's reference; it
does not delete or change the Home Assistant capability or remote service.
Existing references from Request Rules or Guest settings must be removed first
when the normal Functions dependency checks require this.

Many always-visible schemas can increase provider input tokens. Function Groups
retain their existing token-saving behavior: an unloaded on-demand group's HA
schemas and associated source prompts are omitted. Loading a group makes its
available tools and relevant instructions visible. A source's instructions remain
intact even when only some of its tools are selected. The request preview and live
request footprint include the effective schemas and prompt contribution.

Discovery is an administrator preview, not a permission grant. Actual requests
resolve tools with the requesting user's Home Assistant context, device, language
and assistant surface. A tool can therefore be available in the picker but absent
from a particular request. Home Assistant and the source implementation enforce
their permissions with that context; selecting a tool never transfers the
administrator's identity. Only install and expose sources you trust to implement
their permission checks correctly. External HA tools are always unavailable while
Guest Mode is active, including tools in an otherwise guest-allowed Function Group.

External tools execute sequentially through ExtendedOpenAI's normal tool exchange
and Function Call budget. ExtendedOpenAI does not schedule them as delayed
Functions or retain request-owned tool/API objects for background execution. A
source can implement its own scheduling capability as part of its native behavior.
Both Responses and Chat Completions use the same live capability adapter.

If a dispatched tool raises or returns an error and its effect is uncertain,
ExtendedOpenAI ends the current provider turn and reports that the action may have
taken effect. A later turn in the same conversation cannot retry the action with
changed arguments until the unresolved exchange is acknowledged.
The same conservative guard applies after a failed provider continuation when
schema normalization changed the submitted arguments or uses validators whose
value preservation cannot be established. The native tool owns its own
normalization, so defaults or transformations may produce a different actual
invocation. This can also block a distinct follow-up call. A successful provider
response clears the recovery guard; starting a new conversation also provides a
fresh scope. Normal successful repetitions remain possible.

Unavailable or renamed tools remain saved. They are omitted from model requests,
and the management preview marks them unavailable. No similar-name replacement is
chosen. When the exact saved identity returns, the tool becomes usable again.
Normal save, duplication and private backup and restore retain these
references, including when the destination lacks their sources.

## Identity and Home Assistant compatibility

The integration retains its existing minimum Home Assistant version. Traditional
registered LLM APIs work on that API architecture. The newer `llm.py` contribution
platform requires Home Assistant 2026.8 or later; the installed Home Assistant
version determines which sources can appear. Schema conversion follows Core's
serializer, using `probatio` on newer Core versions and `voluptuous-openapi` on older
ones. Live schemas are never copied into saved Function definitions.

For Core's Assist contribution platform, references contain the API surface,
contributing domain and exact native tool name. Core currently exposes contributor
domains through its lazy platform registry but removes source/prompt boundaries
from the assembled API result. The adapter reads that registry in one compatibility
boundary; it does not patch Core or infer source identity from a display name.

Opaque registered APIs do not expose reliable contributor identity. Their references
conservatively pin API ID, native name and implementation module/class. Duplicate
native names within an opaque API or a single contribution are rejected as
ambiguous. Implementation moves/renames can make such references unavailable and
require explicit replacement. The adapter cannot promise an immutable identity if
a third-party source reuses its own identifiers for different behavior.

An upgrade that moves an older Assist API tool into a new contribution source can
therefore require removing the unavailable old reference and explicitly adding the
new one. This deliberately avoids granting access to a replacement automatically.
For a merged API whose tool names depend on display labels, choose each tool
through its original registered source. EOAI cannot use those labels to identify
a saved tool reliably.

Home Assistant’s own single-server MCP API can supply a namespaced or shortened
name. When EOAI can verify the active configuration entry and identify a unique
original tool, it keeps the original name and calls the live Home Assistant tool.
A server removal, replacement or refresh during a request can stop the call.
An older reference based on a reusable app name alone may need to be removed
and selected again. Review the external service and its permissions before doing so.

Provider names are deterministic local catalogue identifiers, separate from the
saved external reference. They avoid custom Function collisions and include a
short mapping in the model prompt so source instructions using native names remain
understandable. Group membership uses that local ID, not a mutable display label.

AI Tasks honor a caller-provided Home Assistant LLM API already assembled by Core,
including its context and custom serializer. These calls use the same sequential
exchange and budget. AI Tasks do not automatically receive the agent's custom
Functions or saved HA tool catalogue.

For the underlying API contract, see [Home Assistant's LLM developer documentation](https://developers.home-assistant.io/docs/core/llm/).
