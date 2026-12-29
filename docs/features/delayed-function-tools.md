# Scheduled Actions and Delayed Function Tools

Use one **Execute services** Function Tool to turn off a light now, in 20 minutes, or at 11 pm. Extended OpenAI (EOAI) runs immediate requests directly and saves future requests in **Scheduled Actions**. You can also use the same tool to start a short timer on a compatible voice satellite for a one-off wake-up alarm.

## Set up one Execute services card

1. Open **Extended OpenAI → Capabilities → Function Tools** and select your assistant.
2. If you already have an **Execute services** card, open **Edit** on that card. Add `action_timing: true` on its own line at the same indentation as `spec` and `function`. Select **Validate**, then **Save**.
3. If you are adding the tool, select **Add Function Tool → Insert Built-in Function → Execute services**. The preset already opts in. You can also paste this complete card into the YAML editor. Use **Validate** and **Save** and make sure the card is enabled.

```yaml
action_timing: true
spec:
  name: execute_service
  description: Execute one or more Home Assistant services on exposed targets.
  strict: false
  parameters:
    type: object
    properties:
      list:
        type: array
        minItems: 1
        maxItems: 20
        items:
          type: object
          properties:
            domain: {type: string}
            service: {type: string}
            service_data:
              type: object
              description: Home Assistant service data, including the target and any service-specific fields.
              additionalProperties: true
          required: [domain, service, service_data]
    required: [list]
function:
  type: native
  name: execute_service
```

In the requests below, replace **kitchen lights** with the Assist name of an exposed test light. To expose it, open **Settings → Voice assistants → Expose** and enable **Assist** for that entity.

Open **Extended OpenAI → Capabilities → Home Assistant & local handling**, turn on **Send delayed actions to Function Tools**, and save. This routes delayed commands that reach EOAI to its Function Tools. To isolate the Function Tool path during this test, switch off general EOAI local handling and use a phrase that does not match a Request Rule. In Home Assistant, open **Settings → Voice assistants**, select the Assist assistant that uses EOAI as its conversation agent, and turn off **Prefer handling commands locally**. With that setting on, Home Assistant's built-in agent can handle the phrase before EOAI sees it. Restore your usual local-handling settings after the test if appropriate. Leave the pipeline setting off wherever EOAI must receive the command, including pipelines that rely on Guest Mode. [Home Assistant Assist settings](https://www.home-assistant.io/voice_control/)

Try these using the same card:

1. Turn the light on, then say **“Turn off the kitchen lights now.”** The light should turn off during the request.
2. Say **“Turn off the kitchen lights in 20 minutes.”** Check that the assistant confirms the saved time and that **Capabilities → Scheduled Actions** shows the target and time. Cancel the entry after checking it.
3. Before 11 pm, say **“Turn off the kitchen lights at 11 pm.”** Check the saved time again. After 11 pm, include the day if you mean a future 11 pm. If you leave the day unclear, the model should ask. **“Turn off the kitchen lights tomorrow at 7 am”** supplies the day explicitly.

To confirm which path handled a request, check **Settings → Voice assistants → your assistant → ⋮ → Debug** for the conversation run. In EOAI, **Usage & Maintenance → Request debugging** can show the provider request and its tool call if capture is enabled. A saved action ID and a matching **Scheduled Actions** entry identify a queued EOAI action. [Home Assistant Assist troubleshooting](https://www.home-assistant.io/voice_control/troubleshooting/)

## Set a one-off wake-up alarm on one satellite

Use the same **Execute services** card with **Home Assistant Core 2026.12** and a compatible ESPHome voice satellite, such as a Home Assistant Voice Preview Edition that can already ring for an Assist timer. Open **Settings → Devices & services → ESPHome → Devices → your satellite**, open its **Timer list** entity, and copy the entity ID from the entity settings. You can also find it under **Developer tools → States** by filtering for `timer_list.`. Expose the timer list entity to Assist and use its full ID in the test. [Home Assistant 2026.12 timer-list action definition](https://github.com/home-assistant/core/blob/2026.12.0b5/homeassistant/components/timer_list/services.yaml)

The queue entry starts a five-second timer named **Wake-up** at the requested time. The satellite should play its native timer ring about five seconds later. The following **Developer tools → Actions → YAML mode** example shows the same Home Assistant action and lets you check the timer separately. Replace **`timer_list.bedroom_voice_timers`** with your satellite's entity ID before selecting **Perform action**. [ESPHome timer event forwarding](https://github.com/home-assistant/core/blob/2026.12.0b5/homeassistant/components/esphome/timer_list.py)

```yaml
action: timer_list.create_timer
target:
  entity_id: timer_list.bedroom_voice_timers
data:
  name: Wake-up
  duration: "00:00:05"
```

1. While awake, choose a local time one or two minutes ahead. Say **“At [time] today, start a five-second timer named Wake-up on timer_list.bedroom_voice_timers using Execute services.”** Replace the time and entity ID. Change **today** if your test crosses midnight.
2. Open **Scheduled Actions**. Check the saved local time and that only your intended timer list is the target. Listen for the ring after the timer finishes, then dismiss it using your satellite's usual timer control. On Voice Preview Edition, press the center button. [Voice Preview Edition firmware](https://github.com/esphome/home-assistant-voice-pe/blob/dev/home-assistant-voice.yaml)
3. Schedule a second test alarm, select its **Cancel** control in **Scheduled Actions** before it is due, and refresh to confirm the pending entry is gone.

A pending EOAI job can survive a restart and, by default, expires 15 minutes after its due time. Successful dispatch means Home Assistant accepted the timer action. The satellite must still play the ring. A disconnected satellite can miss it, and Quiet Hours may affect audibility if it controls the output used by your device. Check playback and dismissal on the physical satellite at the volume you expect to use. [Quiet Hours controls](quiet-hours.md) Schedule each alarm individually and cancel a pending one before creating a replacement.

## Existing tools and Request Rules

Upgrading leaves each card's timing opt-in as saved, including stock cards. The existing historical stock schema migration still applies to its original matches. Enabling `action_timing: true` changes the model-facing inputs only. The saved name, group, enabled state, Guest permissions, and authored action schema stay in place. Pending jobs with a matching authored fingerprint retain their original due time. Request Rules keep using the authored arguments.

An optional legacy duration field on the card can coexist with the opt-in. The model sees `timing` in place of that legacy field. A custom top-level input called `timing` occupies the reserved name. If validation reports a collision or an incompatible schema, leave the opt-in off until you can update that custom schema and its callers deliberately. Home Assistant LLM Tool references use their own contracts.

### Legacy relative-delay input

Add an optional `delay` property to the tool's `spec.parameters.properties`, alongside its normal inputs:

```yaml
delay:
  type: object
  properties:
    hours: {type: integer, minimum: 0}
    minutes: {type: integer, minimum: 0}
    seconds: {type: integer, minimum: 0}
  additionalProperties: false
```

For example, `"delay": {"minutes": 10}` schedules the configured operation for later. EOAI removes the legacy scheduling object before the action runs. Omission and zero mean immediate execution for ordinary requests. If the schema allows `null`, EOAI treats it as omitted. Requests routed to EOAI as delayed commands require a future time or positive delay.

The legacy scheduling schema must declare an object with at least one of `hours`, `minutes`, or `seconds` as a numeric property and no other named properties. Other arguments named `delay` keep their authored meaning.

## Scheduling a custom Composite

Open the Composite in **Capabilities → Function Tools** and select **Validate**.
The scheduling preview checks the YAML locally and explains which contract the
sequence can use. It leaves the draft and the queue untouched.

Choose **prepared** scheduling when declared inputs and Template aliases can
produce the native action records before the workflow runs. For example, this
Composite turns off an exposed light selected by the request.

```yaml
action_timing: true
spec:
  name: turn_off_selected_light
  description: Turn off the selected light.
  parameters:
    type: object
    properties:
      light_id: {type: string}
    required: [light_id]
function:
  type: composite
  scheduling: {mode: prepared, targets: fixed}
  sequence:
    - type: template
      value_template: "{{ [{'domain': 'light', 'service': 'turn_off', 'service_data': {'entity_id': light_id}}] }}"
      parse_result: true
      response_variable: list
    - type: native
      name: execute_service
```

Prepared sequences end in one native service step. That step can take multiple
actions. The preceding steps can use declared inputs, earlier aliases, container
literals, bracket lookups, conditionals, `default`, and `list`. There can be up
to eight preparation templates, each up to 2,048 characters and 128 syntax
nodes. Preparation data is limited to 8,192 UTF-8 bytes, 1,024 values, and 24
levels of nesting. For a future request, Home Assistant renders the steps once
when the request is admitted. EOAI validates and saves the resulting service
records with their fixed targets. If the target set or comparable HA service
arguments change before dispatch, EOAI settles the job without sending it to
the service. Services whose effect scope cannot be proven are treated
conservatively when ordering calls.

Fixed native plans and prepared Composites require individual targets when
Home Assistant would otherwise forward the action through a group. Group
handlers choose their members when they run, so a group target is refused at
admission. An existing fixed plan targeting a group settles without dispatch.

Use **deferred** scheduling for workflows that read current state, run scripts,
or depend on other child results. Place
`scheduling: {mode: deferred, targets: dynamic}` under the Composite's
`function`. The scheduled time is when EOAI starts the workflow. The authored
sequence chooses targets and makes decisions at that time, under current HA
permissions. For example, a workflow can wait until 11 pm and then choose a
light based on occupancy. Any effects within that workflow follow its authored
logic. EOAI checks the originating account before later steps and again before
submitting an effect after asynchronous preparation, including when an inline
Script Function fires a Home Assistant event.

The top-level model-facing `timing` envelope and supported legacy duration
argument belong to EOAI. Template variables and aliases contain the authored
business data. A custom native tool can also require named inputs such as a
confirmation flag. EOAI applies the tool's configured validation and sends
the native action fields to HA. Service-specific parameters belong under
`service_data`. Adding only the scheduling contract preserves matching pending
calls and their original workflow behavior. Edits to the authored inputs or
sequence are still subject to the existing pending-job definition check.

## What happens if Home Assistant restarts?

Pending delayed calls are saved. If Home Assistant or the integration restarts before a call is due, an eligible pending action can be restored and dispatched using the original Home Assistant caller’s context. An existing provider entry can load its local runtime after a temporary connection error or timeout during the startup probe. Saved actions can then dispatch while model-backed requests still need the provider to recover. Invalid credentials can still prevent the entry from loading.

If a write fails and its stored outcome cannot be read, the scheduler pauses.
After storage is repaired, successful setup in the same Home Assistant process
reloads verified pending calls and resumes their timers. Calls that crossed the
durable execution boundary are excluded from recovery.

If Home Assistant stops at a point where the action may already have begun, Extended OpenAI does **not** automatically run it again after restart. This avoids accidentally performing the same real-world action twice when the earlier result is uncertain. In technical terms, delayed execution follows an at-most-once restart boundary.

## Overdue actions and clock changes

New delayed calls expire 15 minutes after their scheduled UTC time. Calls still
pending at or after that deadline are cancelled without execution, including
after downtime, agent retries, or maintenance waits. If storage cannot persist
the cancellation, it is retried; expired work is never executed as a fallback.
The deadline is saved with each job and does not change on restart or tool edits.

For actions that should still be attempted after a long outage, set
`delay_catch_up: true` at the top level of that Function Tool's YAML, alongside
`spec`, `function`, and `enabled`. This administrator-controlled option applies
to new jobs only and removes the expiry deadline. Normal tool and agent
availability, bounded reload retries, and authorization checks still apply.
Omitting the setting or setting it to false uses the default 15-minute deadline.
Existing saved jobs keep their original deadline, if any.

Waiters resample the wall clock at least every 30 seconds and recheck it after
maintenance and authorization waits, immediately before persisting execution.
Backward clock corrections postpone execution; forward corrections make due or
expired work eligible for processing within the bounded polling interval.

## Permission is checked again when the action is due

Scheduling a delayed call does not permanently reserve permission to perform it. When the action becomes due, Extended OpenAI checks the current Home Assistant user and current control permissions again, together with the current relevant Extended OpenAI restrictions.

If the due-time check denies access, EOAI discards the action before it starts.
Restoring access does not replay that rejected action.

Some workflows check access again between steps. A later refusal can leave
earlier steps in effect. Changing permissions or starting Guest Mode does not
reliably stop work already underway, including work passed to Home Assistant
or an external service. Check the affected devices or service before scheduling
a replacement.

Guest Mode and other current restrictions can therefore make a previously scheduled action unavailable by the time it is due.

## What if the tool or configuration changes?

Extended OpenAI checks the tool when the action is due. If the tool is still
missing, disabled, or has a different schema or implementation, the action is
discarded without running. A saved fingerprint identifies the definition used
when it was scheduled. Until the action expires or reaches this check, it can
still appear in **Scheduled Actions** and be cancelled there.

The current fingerprint preserves authored value and key types and mapping
order. Pending calls saved with the earlier fingerprint, or without a
fingerprint, remain in the queue until their normal expiry or due-time
validation. They are discarded before execution because their original
definitions cannot be verified. Schedule any still-needed actions again after
upgrading. Once EOAI writes the version 2 queue, restore a complete pre-upgrade
Home Assistant backup to return to 6.8.3. See the [rollback guide](../migration.md#recovery-and-rollback).

Delayed execution is also coordinated with maintenance operations such as full Backup & Restore, so a due action is not deliberately run while the agent's configuration or policy is only partly restored.

Agent backups omit the delayed-call queue. After restoring an agent on another installation, schedule any actions you still need on the destination.

## Review and cancel pending actions

Open **Extended OpenAI → Capabilities → Scheduled Actions**, then select an assistant. Administrators can review and cancel its pending EOAI actions even during a conversation entity reload. Times use Home Assistant's configured time zone. Refresh to see recent changes. If a cancellation could not be confirmed, refresh before retrying. A missing entry means the action is no longer pending, not that it never ran. Check the target device or the action's effect before scheduling a replacement. An action that has already started is no longer eligible for cancellation.

You can also ask the assistant “What actions are scheduled?” or “Cancel the scheduled command for the living room lights.” The assistant can use an exact action ID from the list or an earlier result. If several actions match, it should ask which one you mean. A successful scheduling result includes the saved ID and execution time. EOAI reserves the tool names `list_scheduled_actions` and `cancel_scheduled_action`. If a custom Function Tool used either name, rename it through the Functions repair view.

Signed-in callers can manage their own actions for the current assistant. Unsigned voice requests can manage unsigned jobs from the same identifiable Assist satellite or device. For a registered satellite, EOAI records its identity when the request starts. Renaming it while the assistant waits for a reply keeps the action with that satellite. Anyone using that same voice origin shares this access. Voice Identity assignments for memory and archives do not change it. Unsigned requests without an identifiable origin and Guest Mode conversations cannot list or cancel actions through Assist. The model needs tool support, room for the scheduling tools and an available tool call. Administrators can use **Scheduled Actions** to review or cancel pending actions when voice management is unavailable.

The page and the assistant use the same summaries. Native service calls can show service and visible entity identifiers, permitted area, device, floor, or label names, and selected values such as brightness or target temperature. Summaries flag omitted targets. Other tools use their names. Assistant duplication starts with an empty queue. Deleting an assistant removes its queued work.

## Choose how delayed commands are routed

Home Assistant handles ordinary timers such as “set a 20-minute timer” and can also schedule native delayed conversation commands such as “turn off the lights in 20 minutes.” EOAI scheduled actions belong to its Function Tool queue. The Scheduled Actions page and conversation tools manage only that queue.

Under **Capabilities → Home Assistant & local handling**, enable **Send delayed actions to Function Tools** to route delayed commands that reach EOAI to its Function Tools. An ordinary timer still uses Home Assistant. If both Home Assistant's pipeline local handling and EOAI local handling are off, ordinary timers handled by the model need an available native Home Assistant timer tool. On the AI path, the delayed-action preference blocks the native timer's delayed-command argument and Home Assistant's dedicated Schedule command tool on versions that provide it. This applies even when EOAI local handling is off. The setting retains its previous saved value and defaults to off for new assistants. Changing it does not change any already queued jobs.

When Home Assistant recognises a request as a delayed command, EOAI requires a future time or positive delay before the action can execute. Clock-time phrasing, indirect wording, and follow-ups can depend on the model's interpretation. EOAI gives the model the current Home Assistant clock and time zone when an opted-in tool is available. Exact times must be in the future and unambiguous in that zone. A clock skipped or repeated during a daylight-saving transition requires a different time. Once saved, the job is pinned to its UTC instant. A later time zone change affects the local time displayed in the list. Existing Request Rules still run first.

If a model call needs correction, keep the same timing for that action. If the timing is missing or contradictory, clarify when you want the action to happen.

### Capacity limits

The scheduler accepts at most 256 persisted calls globally and 32 per agent, including calls already executing. Arguments must be JSON and fit within 16,384 encoded UTF-8 bytes. Rejected requests are neither saved nor armed. Completed or removed calls release capacity; a Home Assistant restart retains pending reservations.

If an older persisted queue exceeds the call-count or argument-size limits, EOAI and Management still start, but the delayed Function Tool scheduler stays disabled. Saved jobs remain unchanged, no jobs are armed, and new delayed requests are rejected. Home Assistant logs the reason and recovery instructions.

To resolve this, remove affected agents through Management (which removes only their saved jobs), or reduce the saved queue while Home Assistant is stopped. Restart Home Assistant after the remaining queue fits all limits to retry recovery. Removing jobs never automatically resumes the scheduler in the same process. Existing jobs are never silently discarded to satisfy capacity limits.
