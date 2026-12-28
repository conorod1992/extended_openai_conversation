# Function types and examples

This page is a reference for the custom-function implementations supported by the integration.

For an introduction, start with [Custom functions](index.md).

Complete examples use the single-object format accepted by the Function Tool editor. Fragments containing only `function:` show the implementation block to combine with your tool's `spec:`.

## `native`

Native functions are implemented by the integration itself.

Built-in native capabilities include service execution, automation creation, and entity-history retrieval. Inspect the current presets and configured tools in **Extended OpenAI → Capabilities → Function Tools**.

A native implementation names the integration function to execute:

```yaml
function:
  type: native
  name: execute_service
```

Use native functions when the integration already provides the operation you need rather than rebuilding it as a script or REST function. See [Native Function Tools](native-details.md).

## `script`

A script function executes a Home Assistant action sequence and can interpolate model-provided arguments. Its service calls, including inline nested sequences, check the authenticated caller's CONTROL permission and EOAI entity exposure before dispatch. Home Assistant service response variables remain available.

Device actions are rejected because they can bypass those service checks. Use a service action with an entity, device, or area target instead. Home Assistant script entities called by a Function Tool retain their own behavior and responsibilities; review their contents as part of granting the tool access.

Script Functions use independent runners for each invocation. The `mode`, `max`
and `max_exceeded` controls are rejected because they require a shared runner.
For single, queued, restart or bounded parallel execution, configure a Home
Assistant script entity and invoke that entity from the Function.

Example: add an item to Home Assistant's shopping list.

```yaml
spec:
  name: add_shopping_item
  description: Add an item to the Home Assistant shopping list.
  parameters:
    type: object
    properties:
      item:
        type: string
        description: Item to add.
    required:
      - item
function:
  type: script
  sequence:
    - service: shopping_list.add_item
      data:
        name: "{{ item }}"
```

This is a good pattern when Home Assistant already exposes the underlying action and the model only needs a friendly tool interface.

### Returning action response data

When a Home Assistant action supports response data, store it in `_function_result` so the result can be returned to the model.

For example, a calendar function can call `calendar.get_events`, put the service response in `_function_result`, and let the model summarize the returned events.

## `template`

Template functions return a value produced by a Home Assistant template.

```yaml
spec:
  name: get_house_mode
  description: Get the current household mode.
  parameters:
    type: object
    properties: {}
function:
  type: template
  value_template: >-
    The house mode is {{ states('input_select.house_mode') }}.
```

Template functions are useful for small calculated or combined values that do not require executing an action.

## `rest`

REST functions request an HTTP endpoint and can process the response with templates. A successful HTTP status acknowledges the request even if reading or processing the response fails. If the connection ends before acknowledgement or the server returns an error, the request may already have taken effect. Check the endpoint state before repeating an action.

Use this when the assistant needs data from an API that Home Assistant does not already expose cleanly.

```yaml
spec:
  name: get_example_data
  description: Get data from an example API.
  parameters:
    type: object
    properties: {}
function:
  type: rest
  resource: https://example.com/api/status
  value_template: "{{ value_json }}"
```

### Security considerations

Prefer fixed trusted endpoints. Be cautious about allowing the model to construct arbitrary URLs, headers, credentials, or request bodies.

## `scrape`

Scrape functions retrieve a web page and extract selected elements.

They are appropriate for stable pages that do not provide a usable API, but they are inherently more fragile than an API because page markup can change.

```yaml
spec:
  name: get_site_status
  description: Read the public status displayed on a website.
  parameters:
    type: object
    properties: {}
function:
  type: scrape
  resource: https://example.com/status
  sensor:
    - name: status
      select: ".status"
  value_template: "{{ status }}"
```

Do not use scraping for private pages that require credentials unless you fully understand how those credentials and responses are handled.

## `composite`

Composite functions chain multiple function implementations.

This is useful when one operation must collect data, transform it, and return a model-friendly result.

A composite can, for example:

1. run a Home Assistant action
2. store the response
3. use a template to reduce the response to the fields the model actually needs

Keeping returned data small can reduce token usage and improve model reliability.

## `sqlite`

SQLite functions query Home Assistant's SQLite database in read-only mode.

They are powerful but advanced.

### Prefer constrained queries

The safest pattern is a query that you define yourself, with the model supplying only bounded parameters such as an entity ID.

Conceptually:

```yaml
spec:
  name: get_last_recorded_update
  description: Get the most recent stored update for an exposed entity.
  parameters:
    type: object
    properties:
      entity_id:
        type: string
    required:
      - entity_id
function:
  type: sqlite
  query: >-
    SELECT datetime(s.last_updated_ts, 'unixepoch', 'localtime') AS last_updated
    FROM states s
    INNER JOIN states_meta sm ON s.metadata_id = sm.metadata_id
    WHERE sm.entity_id = :entity_id
    ORDER BY s.last_updated_ts DESC
    LIMIT 1
  parameters:
    entity_id: "{{ entity_id if is_exposed(entity_id) else raise('Entity must be exposed') }}"
  string_parameters: [entity_id]
```

The value is bound separately from SQL rather than inserted into the query text. The exact Recorder schema can change between Home Assistant versions, so database queries should be tested against your installation. This example reads the most recent stored update, which is not necessarily the last time the state value changed.

### Model-generated SQL

Allowing the model to generate an unrestricted SQL query is flexible but should not be treated as a secure way to restrict data access.

A read-only database connection prevents modification, but it does not guarantee that a generated query reads only exposed entities or only information you intended to disclose.

Use generated SQL only when you accept that trade-off. For ordinary history questions, prefer the integration's built-in history function.

## Scheduling a Function Tool

The new **Execute services** preset accepts immediate actions, relative delays and Home Assistant local clock times. To opt in on an existing compatible card, add `action_timing: true` alongside `spec` and `function`. Use the [Scheduled Actions walkthrough](../features/delayed-function-tools.md) to set routing and test the saved action.

## `delay`

### Legacy relative-delay input

An object-shaped `delay` parameter with numeric `hours`, `minutes`, or `seconds` can defer execution. A parameter named `delay` with another schema remains an ordinary argument.

A function schema can expose hours, minutes, and seconds as non-negative integers. The integration can then execute the function after the requested delay.

For normal reminders or time-based automation, consider whether a Home Assistant automation, timer, calendar event, or dedicated reminder system is a better fit before relying on delayed tool execution.

See the [legacy schema example](../features/delayed-function-tools.md#legacy-relative-delay-input) and [restart behaviour](../features/delayed-function-tools.md#what-happens-if-home-assistant-restarts).

For file permissions and safe configuration, see [File Function Tools](file-tools.md). Bash execution requires an explicit unsafe-shell opt-in; see [Bash Function Tool](bash.md). For query limits and privacy considerations, see [SQLite Function Tool](sqlite.md).
