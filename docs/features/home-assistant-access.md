# Home Assistant access and permissions

Extended OpenAI uses several separate access checks. The simplest way to think about them is: **an entity must be available to Assist, the Home Assistant user must be allowed to control it, and any Extended OpenAI restrictions must also allow it.**

An entity being visible to Assist does not by itself mean that every user may control it.

To keep actions out of an entire conversation assistant, see [Read-only assistant](read-only-assistant.md). Review Home Assistant’s own local handling and sentence triggers before relying on that setting.

## 1. Assist exposure: which entities are available

Home Assistant's Assist exposure controls which normal entities are available to conversation agents. Extended OpenAI uses that exposure boundary for entity discovery and normal Home Assistant tool access.

The separate **Include exposed entity context** setting under **Assistant → Prompt & context** only decides whether exposed entity names and current states are automatically added to the model prompt. Turning that prompt option off does not revoke access to entities that remain available through Home Assistant tools.

## 2. Home Assistant permissions: what this user may control

When a request is associated with an authenticated Home Assistant user, model-driven entity actions are checked against that user's Home Assistant permissions. Being readable or exposed does not automatically mean the user may control it.

Entity context and discovery are also filtered by that user's read permissions. Voice or system requests without an authenticated Home Assistant user retain the Assist exposure boundary and the configured Extended OpenAI restrictions. A Voice Identity device assignment selects retained-data ownership; it does not turn that person into the Home Assistant caller or apply their account permissions to a userless request.

A permitted action runs as that same Home Assistant user. If Home Assistant denies the operation, Extended OpenAI does not bypass that decision merely because the model requested it.

Administrator-only management operations are also enforced by the backend, not just hidden in the interface.

## Camera inspection in Assist

Turn on **Enable camera inspection** under the assistant’s **General** settings. It is off by default. The assistant can then send one still from a camera exposed to Assist to OpenAI to answer a visual question such as “Is there a parcel at the front door?” If several cameras match, identify the one you want by name or area.

Assist exposure is the camera allowlist. Signed-in requests also require the Home Assistant caller’s current read permission. Unsigned Assist requests use exposure and the assistant’s restrictions. Guest Mode blocks camera inspection. The effective model and provider route, including any Request Rule overrides, must use direct OpenAI Responses at `api.openai.com` with `gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-6-luna`, `gpt-6.2-astra`, or `gpt-6.3-astra`.

Use [Preview effective request](request-debugging.md#preview-effective-request-vs-request-debugging) to check whether the camera tool is available to your account. The assistant checks that the camera it offered is still the same Home Assistant entity and that access still applies before retrieving and sending the image. If the camera is replaced or access changes during the request, review the camera and its exposure before asking again.

The assistant inspects the latest still that Home Assistant can retrieve and replies in the same turn. It can report when the still was retrieved. The exact capture time is usually unknown. Some integrations return cached frames, recordings, or thumbnails. A working dashboard stream can still lack a usable server-side still. If the view is unclear or unavailable, the assistant should report the limitation. Make inspection and device actions separate requests.

EOAI sends the prepared JPEG on one answer-only provider continuation with OpenAI Responses storage disabled. OpenAI’s provider-side data handling applies separately. EOAI keeps the image out of conversations, Usage, archives, backups, and later model requests. The answer text can still be archived under your normal settings. [Request debugging](request-debugging.md#camera-frames) has a separate, optional frame capture.

## 3. Extended OpenAI restrictions: additional limits

Extended OpenAI can make access narrower still. Examples include:

- Guest Mode entity, area, domain and label restrictions, including preserved legacy allow-lists
- Guest Mode control-only restrictions
- Guest Function Tool and Knowledge policies
- Function Tool enable/disable state
- Request Rules and other feature-specific validation

These layers cannot grant access that Home Assistant has denied. If several restrictions apply, all of them must allow the operation.

## Guest Mode and permissions together

Guest Mode is an extra restriction layer, not a replacement Home Assistant user account. A resource must be allowed by the relevant Home Assistant permissions **and** by Guest Mode before it can be controlled through that path.

A permissive Guest policy therefore cannot give a restricted Home Assistant user extra rights, while a restrictive Guest policy can still block something that user could normally control.

## Delayed actions

EOAI checks a [delayed Function Tool](delayed-function-tools.md) again when it becomes due. If that check denies access, EOAI discards the action before it starts. A later refusal during a multi-step workflow can leave earlier steps in effect. Check the result before trying again.

Pending delayed calls that survive a process restart keep the Home Assistant user context that originally scheduled them. If Home Assistant stopped at a point where an action may already have begun, Extended OpenAI will not automatically perform that uncertain action a second time after restart.

## Security guidance

For shared voice devices:

1. expose only entities that should be available to Assist;
2. use appropriate Home Assistant user permissions;
3. configure [Voice Identity](voice-identity.md) so retained personal data is scoped correctly;
4. use [Guest Mode](guest-mode.md) when visitors need an additional restriction policy.

Prompt instructions such as "do not control the alarm" can guide a model, but they are not a substitute for enforced access controls.

## Limits of permission checks

Passing a permission check does not guarantee that a Function Tool or Request Rule is safe. EOAI checks supported actions and the targets it can identify. An allowed script can trigger an automation that controls other devices. Templates can read Home Assistant state, and a custom tool can send data to an external service using its configured credentials. EOAI does not inspect every downstream effect or apply the caller’s entity permissions to everything that code can do.

Treat prompts, templates, tools and rules as trusted configuration. Before enabling them, review what they can read, change or send, including any scripts and automations they invoke. On a shared assistant, consider what someone without a signed-in account could trigger.

A named script action can run without an explicit entity selector. Its service name alone does not establish a checked target. The [energy example](../functions/recipes.md#estimate-energy) supplies an explicit target and asks you to verify that it identifies the same script. Check this again after renaming or replacing scripts.

Access is checked at specific points. Changing permissions, exposure or Guest Mode may block a later step, but it does not reliably stop an existing request or recall work already submitted to Home Assistant or another service.

Home Assistant action targets must resolve to explicit entities or supported area, device, floor or label selectors. `entity_id: all` is rejected because Home Assistant expands it after the integration's authorization check. Use an explicit target or selector instead.
