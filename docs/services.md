# Home Assistant actions and services

Extended OpenAI exposes Home Assistant actions for explicit automations and integrations. They are separate from model-facing Function Tools. Find the current field selectors in **Developer Tools → Actions**; action schemas can evolve with the integration.

| Action | Purpose |
|---|---|
| `process` | Send text through an agent's normal request pipeline without routing through `conversation.process` again. |
| `query_image` | Send images and a prompt to a configured provider/model. |
| `change_config` | Validate and update provider connection settings for an integration entry. |
| `broadcast` | Queue a spoken announcement for selected Assist Satellites. |
| `call_function` | Invoke an enabled configured Function Tool from a Request Rule action sequence. |
| `reload_skills` | Rescan installed Skill files. |
| `memory_list`, `memory_delete`, `memory_clear` | Inspect and manage persistent memories in the caller's scope. For `memory_list`, choose a `limit` from 1 to 100 (default 50). A legacy value of 0 returns at most one record. Clearing memories requires `confirm: true`. These actions require an active Home Assistant user. Administrators can manage Legacy anonymous memories through Management. |
| `enable_function_tools`, `disable_function_tools` | Change individual Function Tool availability for an agent. |
| `enable_function_groups`, `disable_function_groups` | Change Function Group availability without changing member tool state. |
| `guest_mode_update`, `guest_mode_disable` | Schedule or end Guest Mode for an agent. |
| `enable_quiet_hours`, `disable_quiet_hours` | Enable or disable the saved Quiet Hours schedule. |

## Process a request

`process` sends text through the selected Extended OpenAI agent's normal processing pipeline. It does not bypass Request Rules, Guest Mode, memory, continuity, model routing, tools, or response cleanup. It can perform real Home Assistant actions; it is not a dry run.

```yaml
action: extended_openai_conversation_responses.process
data:
  text: "Turn off the kitchen light"
  agent_id: conversation.example_agent
response_variable: result
```

The action also accepts `conversation_id`, `device_id`, `satellite_id`, and `language` where relevant. `agent_id` can be omitted when only one integration agent is available.

The response includes `response`, `conversation_id` and `handled_locally`. A locally matched intent also returns `matched_intent` (for example, `HassTurnOn` or `ExtendedBroadcast`). A Request Rule match returns `matched_rule` and `captured_values`. When no intent matched, the `matched_intent` key is absent. It also returns `successful`, `error_code`, `error_message`, `continue_conversation`, and the structured `intent_response`. Automations can check `successful` before using the answer and honor `continue_conversation` for follow-up turns.

## Update provider settings

For interactive changes use [Reconfigure](getting-started/manage-connection.md#change-provider-or-endpoint).
The action below is intended for automations. It merges the fields you supply
with the existing connection.

!!! warning "Check provider-switching automations before upgrading"
    Search automations, scripts and templates for `extended_openai_conversation_responses.change_config`.
    A change of scheme, host or effective port now stops before contacting the
    new destination unless you supply a different key or explicitly approve
    reuse. **Skip model-list validation** does not bypass this check.

    EOAI 7.0.0 and 7.0.2 reject the `reuse_saved_key_for` field. If you use
    either version to switch provider origins, follow these steps in order.

    1. Pause the affected automations and scripts.
    2. Upgrade EOAI and restart Home Assistant.
    3. Remove any saved [custom HTTP headers](getting-started/manage-connection.md#custom-http-headers)
       and save the connection. Approving key reuse does not transfer headers.
    4. Update each call to supply a different API key or set `reuse_saved_key_for`
       to the exact trusted origin.
    5. Test the action before you re-enable the automations and scripts.

If you keep the same origin and an authentication header overrides the provider
key, update that header in **Configure** or remove it before supplying an API
key through this action.

To reuse the key, enter the exact trusted origin in **Reuse saved key for**.
For example, for `https://gateway.example:8443/v1` enter
`https://gateway.example:8443`. Use lowercase, omit a default port, and leave
out paths, trailing slashes, credentials and query parameters. Use a fixed
trusted value independent of the address template. The approval applies to
that call only. A path change on the same origin can still route to another
application. Use a different key when the receiving service changes.

For a new origin the action isolates account headers and clears the previous
organization unless you supply it again. A blank base URL can select the SDK
environment address. Prefer an explicit HTTPS URL. HTTP sends data unencrypted.

`change_config` accepts the config entry and any connection fields to update, such as `api_key`, `base_url`, `api_version`, `organization`, `skip_authentication`, or `api_provider`. EOAI checks the candidate configuration before updating the entry. If `skip_authentication` is enabled, it skips the model list probe. Select the config entry from the action UI to avoid copying an ID.

A successful update retries setup for an enabled entry whose previous setup failed. Successfully validating an unchanged key also retries setup, allowing recovery after provider-side access is repaired. Disabled entries remain disabled; a changed, loaded entry uses its normal update-listener reload.

Home Assistant can log the original action arguments when a background `change_config` call fails. For API key updates, use [Change API key](getting-started/manage-connection.md#change-just-the-key) or Home Assistant's reauthentication flow to keep the key out of the action arguments.

## Request image analysis

Renaming or reloading the same connection while the provider processes an
image can still return the completed answer. EOAI checks administrator access
again before returning it. If the connection is removed, disabled or its
credentials change, EOAI withholds the answer. The provider may already have
charged for the request.

`query_image` takes a `config_entry`, `prompt`, and an `images` array of objects with a `url` field. It calls that provider connection directly; it does not run a conversation agent's Request Rules, memory, or custom Function Tools. With `model` omitted, the native OpenAI connection uses `gpt-6-luna`. Other connections retain `gpt-4.1-mini` as the fallback. Set `model` to the provider model ID or Azure deployment name when needed. EOAI trims surrounding whitespace before choosing the API and sending the model name. If the value is blank, including when a template renders an empty string, the action fails before reading images or calling the provider. Omit the field to use the default.

EOAI checks the provider connection before sending images and again before returning the result. For signed-in callers, it also rechecks administrator access. If the connection reloads or access is revoked during the request, the action can fail even if the provider has already received the images.

The optional `api_mode` defaults to `auto`. Omit `max_tokens` to use a model-aware output budget: 300 for non-reasoning models, or up to 8192 (bounded by the model limit) for reasoning models. Explicit limits, including 300 or lower values, are respected. Supported reasoning-effort defaults come from the model catalogue for the selected provider and API. Reasoning shares the output budget with the visible answer.

```yaml
action: extended_openai_conversation_responses.query_image
data:
  config_entry: YOUR_CONFIG_ENTRY_ID
  model: gpt-6-luna
  prompt: "Describe this camera image."
  images:
    - url: /config/www/camera.jpg
response_variable: image_result
```

Use a provider and model that support vision, and replace the example entry ID and file path. Local paths must be allowed by Home Assistant's `allowlist_external_dirs`; remote URLs must be accessible to the provider. For a named Azure deployment, `model` is the deployment name and `azure_model` identifies its underlying model for capability checks. Successful calls return the raw provider response dictionary, so its shape depends on the selected API. Incomplete Responses results and token-truncated Chat Completions raise an error; increase `max_tokens` if the budget was exhausted. The service does not automatically retry billable requests or request reauthentication for token exhaustion.

## Broadcast

`broadcast` admits a TTS announcement for announcement-capable Assist Satellites. Choose targets by entity, device, area, floor, or label, or set the Boolean `whole_home` flag. Busy satellites wait until idle or the configured queue TTL expires. Broadcast must be enabled in the Extended OpenAI management UI. The action response confirms queue admission. Overview shows subsequent service outcomes.

Home Assistant scripts can pass a text message or a template that renders a number or Boolean. Broadcast converts those scalar results to spoken text. The optional queue TTL accepts whole seconds from 5 through 3,600.

## Reload skills

Run the action after adding, editing, moving, or removing Skill files. It returns a response, so scripts and automations must supply a response variable:

```yaml
action: extended_openai_conversation_responses.reload_skills
response_variable: skills_result
```

In Developer Tools → Actions, select **Reload skills** to run it interactively and view the returned response.

## Administrative actions

Provider changes, image queries, Skill reloads, Function Tool/Group state changes, Guest Mode changes, and Quiet Hours changes require administrator permission for user-originated calls; trusted system automations can also call them. Memory actions instead use the calling user's data scope. These actions are not automatically exposed to the model as Function Tools. `call_function` requires an active Request Rule execution and cannot be used as a standalone arbitrary tool runner.

For available fields and required confirmations, use each action's selector and description in Developer Tools → Actions. Avoid wiring destructive memory actions to an untrusted automation trigger.
