# Native Function Tools

Native Function Tools are implemented by Extended OpenAI. Open **Extended OpenAI → Capabilities → Function Tools → + Add → Function Tool**, then choose **Insert Built-in Function** to insert the current editable preset into the YAML editor. The catalogue, labels, and schemas in that UI are authoritative; presets may evolve.

## Built-in operations

| Function name | Purpose |
|---|---|
| `execute_service` | Run one or more Home Assistant service calls on Assist-exposed targets. The built-in schema caps each invocation at 20 calls. |
| `send_broadcast` | Queue a spoken message for a destination or, with `whole_home`, all eligible Assist Satellites except the origin. |
| `add_automation` | Register an automation from a complete YAML configuration. Review this permission carefully and monitor the integration's automation-registration event. |
| `get_history` | Retrieve history for Assist-exposed entities over an optional ISO 8601 time range. |
| `get_time_in_state` | Measure observed elapsed time in a raw state for one entity. |
| `get_last_state_change` | Find the latest confirmed raw-state transition, optionally into a particular state. |
| `state_occurred_within_range` | Check whether one entity was in a raw state at any point in a window. |
| `count_state_entries` | Count confirmed transitions into a raw state for one entity. |
| `get_energy` | Read Home Assistant energy dashboard configuration and preferences. |
| `get_statistics` | Read statistics for a required time range. Entity-backed IDs require Assist exposure. Integration-owned IDs such as `energy:meter` are also supported. |
| `get_user_from_user_id` | Return the current authenticated Home Assistant user's display name; no user ID is supplied by the model. |

## Service execution

For new configurations, insert **Execute services**. Use a one-item list for a single action. Each item has `domain`, `service`, and `service_data`:

```yaml
spec:
  name: execute_service
  description: Execute Home Assistant services on exposed targets.
  strict: false
  parameters:
    type: object
    properties:
      list:
        type: array
        maxItems: 20
        items:
          type: object
          properties:
            domain: {type: string}
            service: {type: string}
            service_data: {type: object, additionalProperties: true}
          required: [domain, service, service_data]
    required: [list]
function:
  type: native
  name: execute_service
```

Include an authorized target such as `entity_id`, `device_id`, `area_id`, `floor_id`, or `label_id` in `service_data`, together with fields required by the selected Home Assistant service. The schema explicitly allows service-specific keys because valid data varies by service. Keep `strict: false` to preserve this open-ended object with Responses. Each invocation accepts at most 20 actions. Home Assistant exposure and permission checks still apply. Do not assume the model may control every entity or call every service.

For `light.turn_on` and `light.toggle`, use `color_temp_kelvin` with a value inside the lamp's supported range. EOAI rejects the [retired light fields](https://developers.home-assistant.io/blog/2024/12/14/kelvin-preferred-color-temperature-unit/) `kelvin` and `color_temp` before dispatch or scheduling, even alongside a Kelvin value. A `color_temp` number is in mireds. Convert it to kelvin before changing the field name. Check [Home Assistant's light actions](https://www.home-assistant.io/integrations/light/) for other options.

If you enable **Correct safe tool-call errors automatically** in **Assistant → General**, EOAI can ask the model to correct these fields before dispatch. The same setting applies to invalid statistics units. It is off by default. [Check how corrections affect limits and cost](index.md).

If EOAI cannot finish validating a custom native action, it stops that call before dispatch. A local validation failure does not ask the model for another action. Check the Function Tool definition and Home Assistant logs for a validation failure. If the host is busy, also check system load. Check the device or **Scheduled Actions** before repeating a request that contained several actions.

On Linux, EOAI allows an isolated schema checker up to two seconds to start and import its library. It then sends the schema and arguments for a check with a one-second limit. A slow start can delay the response. The check runs before a native action is admitted.

### Legacy and advanced single-service implementation

`execute_service_single` remains supported in existing tools and custom YAML. It uses top-level `domain`, `service`, and `service_data` arguments and returns a single result object. It applies the same Home Assistant checks as **Execute services**.

```yaml
function:
  type: native
  name: execute_service_single
```

Keep the existing schema and tool name when editing, importing, or restoring one of these tools. A pending action runs only if its current tool definition still matches the one used to schedule it. Check [Scheduled Actions](../features/delayed-function-tools.md#review-and-cancel-pending-actions) after changing a tool and reschedule affected actions if needed.

## Read prices or recipes without an entity target

Only enable these tools on an agent you trust with the selected account.
The tool schema includes the integration entry ID, and the provider can
receive the lookup results. Use a separate Function Tool for each service
and connection. The standard Execute services preset does not grant this access.

Choose one of these Home Assistant actions and pin the domain, service and
entry ID with single-value `enum` lists. Replace the example ID with the
ID of your Mealie configuration entry.

```yaml
spec:
  name: find_recipes
  description: Search my Mealie recipes by name.
  strict: false
  parameters:
    type: object
    required: [domain, service, service_data]
    properties:
      domain: {type: string, enum: [mealie]}
      service: {type: string, enum: [get_recipes]}
      service_data:
        type: object
        additionalProperties: false
        required: [config_entry_id]
        properties:
          config_entry_id: {type: string, enum: ["REPLACE_WITH_ENTRY_ID"]}
          search_terms: {type: string}
          result_limit: {type: integer, minimum: 1, maximum: 100}
function:
  type: native
  name: execute_service_single
```

| Home Assistant action | Pinned field in `service_data` | Other fields |
|---|---|---|
| `mealie.get_recipes` | `config_entry_id` | Optional `search_terms` (up to 256 characters) and `result_limit` (1–100) |
| `mealie.get_recipe` | `config_entry_id` | Required `recipe_id` (letters, digits, underscores and hyphens, up to 128 characters) |
| `nordpool.get_prices_for_date` | `config_entry` | Required `date` and optional `areas` and `currency` |
| `nordpool.get_price_indices_for_date` | `config_entry` | The same price fields plus optional `resolution` |

The conversation must have an active Home Assistant administrator as its
caller and Guest Mode must be off. A voice request without a user ID cannot
use these tools. Each lookup must run immediately on its own. For
`execute_service`, put the same restrictions on the list item schema and
send exactly one item. Scheduled actions and generic targetless calls are blocked.

## History and statistics

`get_history` requires `entity_ids` and accepts optional `start_time`, `end_time`, `include_start_time_state`, `significant_changes_only`, `minimal_response`, and `no_attributes`. Defaults and maximum entity counts are defined by the active preset/runtime. Only request data needed for the answer.

### Get statistics with units

Choose **Insert Built-in Function → Get statistics with units** for a new tool. Supply `statistic_ids`, `start_time` and `end_time` with time zone offsets. Inspect the returned `window` before answering. It gives the actual local start, exclusive end, time zone and period. Each series has its own unit, including after a conversion.

- **Yesterday** runs from yesterday's local midnight up to today's local midnight. Use `period: day` and leave `end_mode` at `exclusive`. This also works across clock changes.
- **Calendar periods** include whole local days, weeks starting Monday, months or years that overlap the requested window. An end at noon includes that whole day for daily statistics. Use `end_mode: include_period` only to include the period beginning exactly at the end as well.
- **Hourly or five-minute readings** use `hour` or `5minute`. A row qualifies when its start is at or after the requested start and before the end. Use these periods for a shorter interval. Availability depends on Recorder retention.
- **Values and units** default to `change` for cumulative statistics and `mean` for measurements, in Home Assistant display units. To request temperatures in Fahrenheit, pass `units: {temperature: "°F"}`. Use `types: [mean, min, max]` to select specific values. `last_reset` is a timestamp. An unsupported unit or type name fails validation.

For example, read `result.series['sensor.study_temperature'].rows` and `result.series['sensor.study_temperature'].unit` together. Check `status` and `unavailable_types` before using a value. A series can have missing metadata, no rows for the period, a row with no value or an unsupported selection. Treat missing values as unknown. Zero is a valid measurement. `unit_status: unitless` marks a known unitless series.

#### Updating an existing statistics tool

Saved tools without `statistics_format` keep their row lists at `result[statistic_id]`, default to `change` and include the calendar period containing the end. Leave this format in place if a template, composite or rule depends on it. For an exclusive end alone, allow `end_mode` in the tool's `spec.parameters.properties` and pass `end_mode: exclusive` in the request.

To adopt measurements, check every consumer first. In **Capabilities → Function Tools**, edit the existing tool. Keep its callable name, update the description and parameter help to match the units and date rules above, and set its implementation as shown below. Update dependent result paths and test a familiar reading before relying on the answer. Remove the format option or set it to `rows` to restore the previous format and defaults.

```yaml
function:
  type: native
  name: get_statistics
  statistics_format: measurements
```

Entity-backed series are checked against the caller's current read access before and after the Recorder query. Integration-owned statistic IDs use Home Assistant's separate `domain:statistic` namespace and do not have an Assist entity switch. Only enable the tool for assistants that should be able to request those statistics.

### Recorder limits

History and hourly/5-minute Statistics reads allow 1,000 database rows, including helper reads. Daily, weekly, monthly and yearly Statistics allow up to 25,000 underlying database rows across the whole request, so hourly inputs can be reduced by Home Assistant into a small aggregate result. All Statistics results remain limited to 1,000 aggregate records. The shared byte limits remain 256,000 raw text bytes, 8,000 characters per state/attribute cell, and 24,000 UTF-8 bytes in the serialized result.

Oversized requests fail explicitly without returning a partial series. Reduce the number of IDs or the number of requested calendar periods. Home Assistant expands coarse-period dates to calendar boundaries: shortening dates within the same year does not reduce an annual query's work. A coarser period can reduce the output, but not the underlying hourly work. Queries, Home Assistant aggregation/conversion and size checking run in Recorder's executor. SQL limits bound raw reads before conversion; final record and byte limits apply after aggregation.

### Targeted state history

Add the four targeted tools from **Insert Built-in Function** as needed. They use the same Assist exposure, Home Assistant read permission, and Guest Mode rules as `get_history`. Use `get_history` when you need a timeline or historical attributes.

| Assist question | Function Tool | Result |
|---|---|---|
| “How long was the garage door open yesterday?” | `get_time_in_state` | `observed_seconds_in_state` includes trustworthy time carried into the window. Qualify a partial result as observed duration. |
| “When did the bedroom window last open?” | `get_last_state_change` | `change` includes the timestamp and both raw states. `change_status` is `confirmed`, `latest_observed`, `none`, or `unknown`. A later gap can hide a newer transition. |
| “Was the garage door open at any point yesterday?” | `state_occurred_within_range` | `occurred` is JSON `true` for positive evidence, `false` for a covered window with no match, or `null` for unknown. |
| “How many times did the garage door open yesterday?” | `count_state_entries` | `observed_count` includes changes from a different known state. A carried-in state contributes zero entries. A partial count can miss entries. |

Each tool takes one resolved `entity_id`, a case-sensitive raw `state` such as `on` for a door binary sensor, and ISO 8601 `start_time` and `end_time`. The built-in device context can show `on (Open)` to help identify the correct raw value. In `get_last_state_change`, omit `state` to match any confirmed transition. Supply both timestamps or omit both to search the preceding seven elapsed days. Every result reports the effective UTC window and flags a defaulted window.

The start is inclusive and the end is exclusive. A transition at the start needs a trustworthy previous state. Attribute-only updates and repeated writes of the same state contribute zero entries. An unchanged, recorded open state can cover a whole day with zero entries. Elapsed time follows absolute timestamps, so a local day can span 23 or 25 hours.

`coverage.status` is `complete`, `partial`, or `failed`. `coverage.observed_seconds` is the duration supported by known states. `coverage.issues` gives reasons when coverage is incomplete. `unknown`, `unavailable`, and entity removal interrupt known-state coverage and transition counting. An explicit `unknown` or `unavailable` query can still report recorded presence or elapsed time for that literal HA status. A failed query returns JSON `null` for duration, count, or presence, and an `unknown` change status.

Recorder stores writes. EOAI can carry a starting observation through a quiet period inside a supported Recorder run. It uses run boundaries, confirmed changes to Recorder enablement, and linked state rows to identify interruptions. EOAI saves a bounded set of observed pause and resume boundaries in Home Assistant storage so they survive a restart. Service-call events describe attempts and provide no outcome evidence. If pause evidence is unreadable or has been discarded, affected coverage is partial. The first known observation after an interruption can establish presence and start a new interval. Retention and manual purges can remove baselines or rows. A crash leaves the tail of its run unverified beyond the last linked observations. EOAI waits briefly for a Recorder commit barrier and qualifies recent intervals when that barrier cannot complete. Answers use committed history.

Recorder cannot certify the physical device state between reports. Its stored data also cannot expose every silent loss of events, such as an unlogged recording pause, dropped writes, or an out-and-back change while the device is disconnected. A complete result means EOAI could account for the full window using retained Recorder evidence with no detected gap.

Explicit windows are limited to 31 elapsed days. A query reads up to 4,096 in-window state rows plus boundary observations. If it hits the row limit, the results cover the observed prefix and report `row_limit`. A query also bounds Recorder run and pause metadata. Shorter windows can help when a rapidly changing entity reaches these limits.

## Automation creation and Broadcast

`add_automation` can create real Home Assistant automations, but **requires an active, authenticated Home Assistant administrator** as the request's user. A userless request (including a typical satellite request without a linked HA user), an unauthenticated request or a non-administrator cannot use this function, even when the tool is configured. Restrict access to a trusted agent, use a complete valid configuration, and review what was registered. Do not grant this capability casually.

In the built-in Function Tool picker, choose how to handle automation YAML.
An existing tool keeps its current mode. To change it, edit the tool YAML,
set `automation_mode` under `function` and review the description before saving.

- **Propose an automation for review** (`propose`) validates the YAML and returns
  the proposal as a tool result. It does not write or reload automations. Use
  this when another editor manages the file. Check triggers, conditions and
  actions before applying the proposal yourself. Tool results may reach the
  provider. Keep secrets out of the request.
- **Create an automation in eoai_automations.yaml** (`managed`) uses a dedicated
  file. Back up your configuration. Create a regular file named
  `eoai_automations.yaml` containing `[]` beside `configuration.yaml`. Add
  `automation eoai: !include eoai_automations.yaml` as a separate top-level
  entry in `configuration.yaml`. Keep your existing automation include.
  Check the configuration and restart Home Assistant. Reserve this file for
  EOAI. It rejects symlinks and files with multiple hard links. If EOAI
  detects a replacement during reload, even one with identical contents,
  it keeps the recovery file and stops before confirming success or rolling
  back the change. No existing automations are moved.
- **Create an automation in shared automations.yaml** (`shared`, also used
  when the field is omitted) retains the original write behaviour.

Home Assistant resolves `!secret` references for validation. Written YAML and the automation-registration event retain the references.

**Before enabling Add automation**, make sure one editor can own the file while the assistant saves and Home Assistant reloads. Avoid simultaneous edits in Home Assistant, scripts and file editors. EOAI serializes its own writes, checks for intervening edits and refuses to replace a file another writer just created. Its lock does not cover an independent program that renames a file over the same path. A replacement at the final instant can still be lost.

EOAI uses hard links in the destination directory to protect an existing revision through reload. If the filesystem cannot do this, use Home Assistant's automation editor. On a conflict or interrupted reload, check the automation list and the saved YAML before retrying. The new automation may already be present.

1. Pause edits. Check for hidden `.eoai-recovery-*` files beside the actual YAML file, including at the target of a symbolic link.
2. Keep private copies of both the live file and any recovery files. A recovery file may still be linked to the active file, so leave the originals untouched while comparing copies. They can contain sensitive configuration.
3. Reconcile the intended entries by ID, preserving other people's edits. Check the configuration, reload automations in Home Assistant and confirm the intended automation appears once. Only then remove any unneeded recovery files.

`send_broadcast` takes a text `message` and requires either a named `destination` or `whole_home: true`. Broadcast excludes the originating satellite. A direct call confirms queue admission. A delayed call confirms scheduling and resolves and authorizes destinations when it runs. Overview shows subsequent delivery outcomes. The built-in shortcut passes the composed message literally, including a leading word such as `that`. Broadcast is also available as a Home Assistant action. [Services and actions](../services.md)

Custom schemas may supply `null` for an optional `destination` or `whole_home` field. Broadcast treats the field as omitted and still requires one destination mode.

## Availability

A Function Tool must be individually enabled and reachable through its Function Group to be offered for a request. **Load when needed** groups make their full schemas available after the model loads the group. Native tools do not bypass Home Assistant's Assist exposure or authorization checks. See [Function groups](../features/function-groups.md) and [Request debugging](../features/request-debugging.md).

### Service batch failure behavior

Provider-prepared `execute_service` batches validate every row before dispatch. If preflight refuses a row because of its inputs, targets, or permissions, the batch has no effects. Once dispatch starts, EOAI submits the rows sequentially and a failure can leave earlier effects in place. Inspect the returned results for partial or uncertain completion before retrying. When **Correct safe tool-call errors automatically** is enabled, or when a caller such as a Request Rule requires backend failures to propagate, an execution failure raises and stops later rows.
