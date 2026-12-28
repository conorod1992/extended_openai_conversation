# AI Task

The integration can provide Home Assistant AI Task agents in addition to conversation agents.

AI Task is intended for model-backed tasks that do not need the full interactive conversation feature set.

## Configuration

Open **Settings → Devices & services → Extended OpenAI Conversation
(Responses)** and add or reconfigure an **AI Task agent**. In an automation or
script, use Home Assistant's **Generate data** action and select the task entity.
The action can return text or named fields to a response variable for later
steps. See the [Home Assistant action reference](https://www.home-assistant.io/actions/ai_task.generate_data/).

AI Task agents have a smaller options screen focused on:

- completion model
- API mode
- maximum output tokens
- **Task reply limit**, initially 600 seconds
- optional Web Search
- supported advanced model settings

Conversation-only features are not shown for AI Task agents.

If someone saves the same task while your form is open, your next save is blocked even if you edited different fields. Note your draft values, reopen the task and compare the latest settings before trying again.

Use **Task reply limit** to allow 5 to 3600 seconds across model replies
and tools for this AI Task agent. A running tool can finish after the limit.
The calling automation or Home Assistant may stop waiting earlier. Check
the automation trace and any completed actions before running the task again.

## Evaluate state or images

Use **Evaluate** on Home Assistant 2026.11 or later with a native OpenAI
AI Task agent set to `gpt-6-luna`. The installed OpenAI library must support
[Decisions](https://developers.openai.com/api/docs/guides/decisions).
Your account also needs access to the model and endpoint. Other task agents
keep their existing Generate data capabilities.

OpenAI receives the questions and the state or images you supply. Evaluation
uses the task reply limit and a separate Decisions request without conversation
history, function tools or Web Search. Supply text, JSON state, JPEG, PNG,
GIF or WebP attachments, or a combination. For example, replace the entity ID
in this automation action with your task entity.

```yaml
- action: ai_task.evaluate
  data:
    entity_id: ai_task.delivery
    task_name: Check delivery
    state: "The courier left a parcel by the front door."
    questions:
      delivered:
        type: noul
        instructions: Has a parcel arrived?
  response_variable: evaluation
```

Read `evaluation.answers.delivered.noul` for the estimated probability of
yes, from 0 to 1. For a `choice` question, supply `criteria` as a mapping
of names to descriptions. The answer contains `choice` and a probability
for each name in `probabilities`. For `score`, supply an ordered list of
descriptions. The answer contains the expected zero-based index in `score`
and a list of probabilities in the same order.

Treat probabilities as estimates. A refusal, missing answer or invalid
distribution fails the task. EOAI checks that the task still exists before
sending the request and before returning the answer. Removing the task
cannot recall data already sent to OpenAI. Handle errors before using the
result in a later automation step.

## Web Search

For Generate data, AI Task agents can optionally use OpenAI's native Web Search tool. Enable **Web search** in the AI Task agent's normal Home Assistant configuration dialog.

Web Search uses the same provider path as conversation agents and remains disabled by default. It requires the direct OpenAI Responses API, including the recognised regional endpoints listed in [Compatibility](../reference/compatibility.md#web-search). Azure, third-party endpoints or proxies, and Chat Completions do not support the hosted tool in this integration.

If the selected model has no Web Search support, choose a compatible model or turn off **Web search** on the Basic form. If switching reasoning effort can enable it, choose a supported effort in **Advanced**.

This works with both free-text and structured AI Task output, so an automation can ask for current information and still receive its normal requested result shape.

## Structured output requirements

Structured output requires objects with named fields. A free-form object selector that accepts arbitrary keys is rejected before contacting the provider, because strict Structured Outputs cannot preserve that contract. The integration does not silently discard arbitrary keys by closing the object schema.

Strict output also requires an object at the root, without root-level `anyOf`, and does not support `allOf` intersections. These caller schemas are rejected before contacting the provider; nested `anyOf` alternatives inside named fields remain supported. See [OpenAI’s Structured Outputs schema contract](https://developers.openai.com/api/docs/guides/structured-outputs).

Strict structured outputs normalize nested `oneOf` only when alternatives have
disjoint types or a required discriminator with disjoint values. Ambiguous
alternatives are rejected before submission. Caller validation remains
authoritative when removing optional null placeholders from a task result.

## Features not available in AI Task options

The AI Task configuration does not expose conversation-specific controls such as:

- voice follow-ups
- persistent memory
- skills
- custom Functions

This keeps AI Task configuration focused on generating task output rather than maintaining an interactive assistant session.

AI Task does not load a conversation agent's custom Function Tools or Function Groups. If Home Assistant supplies tools with the task's own LLM context, the integration can use those caller-supplied tools. They remain subject to the task's permissions and tool-call budget; a task with tools may perform actions rather than only generate text.

## API mode

Like conversation agents, AI Task agents can use the configured Chat Completions or Responses path according to the selected mode and provider compatibility.

For provider limitations, see [Compatibility](../reference/compatibility.md).
## Azure deployments and structured output

For an Azure deployment with a custom name, keep the deployment name in **Model**
and enter its actual model ID in **Azure underlying model**. For example, use
`ha-production` and `gpt-4.1`. Requests use the deployment name; capability checks
use the underlying model. For conversation agents, find this setting in
**Assistant → Model & provider**. Other providers do not use the Azure binding.


Azure's strict schema subset does not accept numeric bounds or several string
and array constraints. Those constraints are omitted from the schema sent to
Azure, while Home Assistant's original selectors still validate the returned
result. Direct OpenAI requests retain their supported constraints.
