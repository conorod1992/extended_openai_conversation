# Custom functions

Custom functions extend the conversation agent with tools beyond its included Home Assistant capabilities.

You do **not** need to define a custom function just to control an ordinary exposed Home Assistant entity. Start by exposing entities to Assist and using the included Functions configuration.

Custom functions are for cases where the model needs a new action or data source.

Try [five examples with preview enabled](recipes.md) for script fields and results, shopping lists, Music Assistant by area, calendar events and a daily weather Skill. A [read-only assistant](../features/read-only-assistant.md) excludes these script tools.

Before enabling a Function Tool, review its templates, credentials and any scripts or external services it calls. [Permission checks](../features/home-assistant-access.md#limits-of-permission-checks) cannot guarantee that every effect is safe, especially on shared voice devices.

## When to create one

Examples include:

- wrapping a Home Assistant script as a natural-language tool
- returning calculated or templated data
- calling an external REST API
- scraping a web page
- chaining several operations together
- performing a carefully constrained database query

REST and Scrape follow redirects within the configured URL's origin. If a site redirects to a different scheme, host or port, configure the final URL directly so headers and request bodies stay with the intended origin.

## How a function is structured

A function entry has two main parts:

1. **`spec`** — the tool schema given to the model: its name, description, parameters, and required fields.
2. **`function`** — how Home Assistant should implement the tool call.

In **Extended OpenAI → Capabilities → Function Tools → + Add → Function Tool**, paste one object with `spec:` and `function:` at the top level. The single-tool editor does not accept a surrounding YAML list.

A minimal template example:

```yaml
spec:
  name: describe_room
  description: Get a short description of a room from Home Assistant data.
  parameters:
    type: object
    properties:
      room:
        type: string
        description: The Home Assistant area name.
    required:
      - room
function:
  type: template
  value_template: >-
    The requested room is {{ room }}.
```

The schema should describe only inputs the model genuinely needs to choose.

Argument names such as `pattern`, `type` and `items` remain ordinary field names.
Regex constraints apply at schema nodes; keys inside literal `const`, `enum`,
default and example values are preserved. Configured regex matching uses the
bounded regex worker after other argument validation and normalization.

Advanced JSON Schema vocabulary is preserved for the provider and produces a
warning when EOAI does not enforce its value assertions locally. In particular,
`patternProperties` key matches are recognized when applying `additionalProperties`,
so a matching key is not rejected as unknown. This key classification uses the
same bounded regex worker; it does not add local validation or coercion of the
patterned value schemas. Declared `properties`, unmatched additional keys and
other supported constraints retain their existing local validation.

If a Function Tool is edited, disabled, deleted, or removed from an available Function Group while a provider request is outstanding, a call from that old request is rejected. EOAI does not bind arguments generated for the old definition to a new implementation with the same name. The next request advertises the current definition. HA-owned tools keep their request-round schema and still pass through Home Assistant's live permission and schema checks before execution.

## Optional function groups

Large function collections can be organized into **Always available** and **Load when needed** groups from **Capabilities → Function Tools**. On-demand groups initially send only a compact name and description; the model loads their complete schemas through the existing tool loop when a task needs them. Function YAML remains unchanged, and ungrouped functions keep the previous always-available behaviour.

See [Function groups](../features/function-groups.md) for lifecycle, compatibility, UI, diagnostics, and token-use details.

## Tool-call limits and error correction

When the model requests several Function Tools in one response, Extended OpenAI
runs the calls one at a time in the order requested. It sends the results
together in the next model request. This applies to built-in retrieval tools,
custom Function Tools, and tools supplied by Home Assistant.

**Assistant → General → Advanced request settings → Tool-call limit per request** limits executable tool calls during one conversation turn. The allowance resets on the next turn. A Function Group load has its own bound and does not use this allowance; reading a Skill file does.

Chat Completions requests to OpenAI and Azure OpenAI can advertise up to 128 Function Tools, including built-in tools. Other OpenAI-compatible endpoints enforce their own limits. Function Groups can keep larger catalogues available on demand when the tools loaded for any one request fit within the endpoint's limit.

Eligible calls use the allowance one at a time, after availability and
configured-tool argument validation. Once the allowance is exhausted, each
otherwise eligible call receives a `not executed: request Function Tool limit reached`
result. These refusals consume no error-correction attempts and create no effect
receipts. The provider loop can continue so the model can acknowledge completed
results, subject to the hard provider-round limit. A provider failure after
completed effects retains replay protection until acknowledgement cleanup succeeds.
HA-owned tools use Home Assistant's validation and permission checks.

**Correct safe tool-call errors automatically** is off by default. When enabled, unparseable JSON or invalid configured-tool arguments can be returned to the model for correction only before dispatch, when that tool call has not started. This includes arguments that exceed the JSON decoder's integer or nesting limits. There are at most two such corrections per request. Rejected arguments do not consume the execution allowance, but a corrected execution does, and extra model exchanges may increase latency and provider usage. Permission denials, changed or unavailable tools, and failures after dispatch do not qualify for this recovery. An action that may already have run is not automatically repeated.

With automatic correction enabled, a refused device action ends the tool exchange. EOAI gives local guidance about availability and access without naming a hidden device or asking the model to try another action. If an action may already have run, check its result in Home Assistant before repeating it.

Both provider APIs reject duplicate JSON argument keys at any nesting level. Malformed JSON in the Function Group loader or conversation finalizer stops the provider round before either can act.

Whitespace-only queries to the Knowledge Library, Persistent Memory, and Conversation Archive search tools also qualify for correction before a search runs.

## Model tool-result budget

Model-facing tool results have a separate **32,000-character content budget**. Ordinary text is measured by its character length and is truncated with a marker when oversized. Structured results are measured as compact JSON, including their JSON escaping, and oversized structured values return `output_overflow`. Additional result metadata shares the budget and can also cause overflow; the provider's outer JSON encoding is not counted again. A tool can successfully produce data within its own file, database or HTTP limits but exceed this model-delivery budget. Keep results small, select only relevant fields, or use explicit pagination where supported. See [File Function Tools](file-tools.md#reading-large-files-in-pages) and [SQLite Function Tool](sqlite.md).

## Function types

The integration supports several implementation types:

- **native** — built-in functionality implemented by the integration
- **script** — runs a Home Assistant action sequence
- **template** — returns a templated value
- **rest** — requests data from an HTTP endpoint
- **scrape** — extracts data from a web page
- **composite** — chains multiple function implementations
- **sqlite** — performs a database query
- **bash** — runs explicitly enabled shell commands with Home Assistant privileges
- **read_file**, **write_file**, **edit_file** — access bounded files under allowed directories

See [Function types and examples](function-types.md), [Native Function Tools](native-details.md), [File Function Tools](file-tools.md), [Bash Function Tool](bash.md), [SQLite Function Tool](sqlite.md), and [Scrape Function Tool](scrape.md) for details.

Use **+ Add**, then **Use a Home Assistant tool** to select capabilities supplied by Home Assistant or installed
services, including registered MCP APIs. These are live references, with the same
enabled controls and Function Groups, rather than editable Function YAML. Bulk
addition saves only the individual tools selected now; future source tools are not
automatically exposed. See [Home Assistant LLM Tools](home-assistant-llm-tools.md).

## Prefer ordinary Home Assistant features where possible

Before writing a large custom function, consider whether the cleanest solution is:

1. create a Home Assistant script with normal UI/YAML tools
2. expose that script or wrap it with a small function definition
3. let the assistant supply only the parameters that need natural-language interpretation

This usually keeps the Home Assistant logic easier to test and avoids embedding too much automation logic inside an LLM tool schema.

## Security

Treat function definitions as permissions granted to the model.

- expose only actions and data that are necessary
- validate model-provided values before using them in sensitive operations
- avoid giving a model unrestricted database or network access when a constrained tool will work
- use Home Assistant's existing permission/exposure mechanisms where possible

SQLite deserves particular care: read-only access prevents writes, but unrestricted generated queries can still read more information than intended. Prefer fixed or constrained queries when privacy matters.

Administrator-authored Home Assistant templates can also read data directly. Entity-input checks do not turn an arbitrary Jinja template into a privacy sandbox. Review the template and the information it returns, not just the tool's name and input schema.

## Reserved delay parameter

Function specifications can use an object-shaped `delay` parameter containing numeric `hours`, `minutes`, or `seconds` to schedule execution after a model-supplied delay. Other fields literally named `delay`, such as a string or number, remain ordinary tool arguments.

Use this only for tools where delayed execution is appropriate and understandable to the user. See [Delayed Function Tools](../features/delayed-function-tools.md) for the schema, restart behavior, and authorization checks.

## Existing examples

The repository's [`examples`](https://github.com/conorod1992/extended_openai_conversation/tree/develop/examples) directory contains additional working patterns. Treat examples as starting points and adapt entity IDs, services, validation, and permissions to your own Home Assistant installation.
