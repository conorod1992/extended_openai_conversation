# Request Rules

Request Rules examine text received by Extended OpenAI Conversation before its normal provider request. They match requests locally and can run actions or route a request to AI.

On a [read-only assistant](read-only-assistant.md), rules can still shape AI input. Local action rules stop without executing their actions, including when a later step would have continued to AI. The conversation cannot create new shortcuts.

Before enabling a rule, review who can trigger it, how captured text is used and what its actions can do. A rule can start a script that affects other devices. [Permission checks](home-assistant-access.md#limits-of-permission-checks) cannot guarantee that every effect is safe.

Open **Extended OpenAI > Capabilities > Request Rules**. Rules, groups, matching defaults, and equivalent phrases are stored locally per conversation agent and included in that agent's backup.

Request Rules only see text that Home Assistant routes to this conversation agent. If a native intent or sentence-trigger automation handles a sentence first, the rule is not involved.

Rules are checked in the order shown. The first text match whose **Only when** conditions pass handles the request; a false condition skips that rule. An AI handoff, failed action, denied Guest Mode action, or rule evaluation error stops further matching. Put steps that should run together in one rule, and use **Continue to AI** for a handoff after eligible local completion. Older rules that used **Continue matching** may [require repair](#repairing-rules-that-used-continue-matching).

## Create a Request Rule in conversation

Open **Capabilities → Home Assistant & local handling → Request Rule creation** and choose a **Creation mode** for this assistant.

- **Disabled** is the default. The assistant cannot create rules in conversation. Existing rules still work.
- **On request** lets you ask the assistant to create a rule. Assistants that previously allowed creation keep their existing audience in this mode.
- **Proactive** also lets the assistant suggest a useful rule during conversation. A suggestion does not save a rule. Ask to save it in a separate request.

Under **Who can create Request Rules?**, choose **Administrators only**, **Selected signed-in users**, or **Anyone using this assistant**. Anyone includes people speaking through shared satellites without signing in. Guest Mode blocks creation unless you allow it here. Guest Mode tool and device restrictions still apply. Disabling creation keeps your audience settings for next time.

If the panel says **Save unconfirmed**, choose **Refresh settings**. This checks the current settings without sending the edit again. If you still see **Unsaved changes**, the audience on screen may be your draft. Review it before saving. **Discard changes** clears this assistant’s unsaved settings across sections. It cannot undo a change already saved.

If EOAI could not verify the save or its rollback, Home Assistant may load different permissions on restart. Check the audience and Guest Mode setting again after Home Assistant restarts.

Try “When I say movie night, turn off the hall light and set the lounge light to 20 percent.” The built-in creation tool saves an enabled Request Rule with an exact trigger phrase. The tool does not run the actions. Check the rule under **Capabilities → Request Rules**. If the assistant cannot confirm the save, check there before asking again. **Preview match** tests the trigger without running it.

- Use one to five immediate actions. Each action can turn one Assist-exposed light or media player on or off. For a dimmable light, you can also set brightness from 1 to 100 percent. If Home Assistant reports that a light only supports on/off, the assistant rejects a brightness setting when saving the rule. It checks again before starting the actions.
- Disable or delete a saved rule to stop it. When someone uses the phrase, the assistant checks current exposure, the caller's control permissions for signed-in requests, and Guest Mode restrictions. Unsigned requests have no signed-in user's permissions.
- If an action is denied or its outcome is uncertain, later steps stop. Earlier steps may already have run. Check the devices before repeating the phrase.
- Editing or duplicating a rule created in conversation keeps these action limits. For scripts, templates or an AI handoff, create a separate rule. Existing manually authored rules keep their normal script behavior.

If a configured Function Tool already uses `create_request_rule`, it keeps that name and the built-in creation tool stays unavailable. Rename the configured tool if you want to enable built-in creation.

### When Proactive can suggest a rule

For example, after dimming the lounge light and turning on the TV, the assistant might ask “Would you like to call that movie night?” To save it, say “Create a Request Rule for movie night with those actions.” If the conversation has changed, include the actions again.

The model decides when a rule would help. For example, you might describe your evening routine without asking the assistant to control anything. EOAI includes brief guidance in the normal model request whenever Proactive is enabled and you can create rules. Requests handled entirely locally stay local.

The guidance asks the model to suggest rules rarely, focus on recurring routines and avoid repeating suggestions or revisiting declined ideas. There is no fixed cooldown or guaranteed limit. Choose **On request** if you prefer to initiate rule creation yourself.

## Build a rule

The editor follows the way a command is usually designed:

1. Enter what you will say and choose how it matches.
2. Optionally add **Only when** conditions with Home Assistant's native condition editor.
3. Choose what should happen.
4. Choose what the assistant should say.
5. Open **Advanced matching settings** to customise text matching.

## Only when conditions

Rules with no conditions behave exactly as before. For a conditional rule, phrase or sentence-pattern matching runs first. Only if the text matches are its Home Assistant conditions evaluated. A false condition skips that rule and checks later text-matching rules in global priority order. The first text match whose conditions pass handles the request.

The **Only when** editor uses Home Assistant's condition selector. For example, an Equals rule for `good night` can require a state condition that `input_boolean.bedtime` is `on`. You can use native nested `and`/`or`/`not`, numeric state, time, template, device, and other conditions offered by Home Assistant. Saved condition structures remain intact when the rule is edited. A missing device does not prevent disabling a rule. Malformed conditions are still rejected; enabling a rule requires its condition dependencies to be available.

If a text-matching condition cannot be evaluated, Request Rules stop safely for that request. No lower-priority rule runs, and the user receives a rule error. Preview match reports the error. This avoids treating an uncertain higher-priority rule as false and executing another local action.

## Local commands

Choose **Run actions locally** to run one or more Home Assistant actions or enabled ExtendedOpenAI functions in order. By default it consumes the request locally and does not make an OpenAI/API call. Select an action by its `domain.action` name, then choose an entity, device, or area through Home Assistant's native selectors. Fields published by the selected service, such as brightness, temperature, media, or a select option, appear as friendly controls when Home Assistant provides selector metadata.

Existing `target` and `data` values are preserved when a rule is edited. Use Home Assistant's native action editor or its YAML mode for service data or target keys that are not represented by the friendly selectors.

If the native script fails or aborts, the remaining actions do not run and the configured failure response is returned. An action with `continue_on_error: true` may recover according to Home Assistant semantics; if the script then completes, the rule succeeds. While Guest Mode is active, the sequence is checked before the first action runs; an initial policy rejection prevents the sequence from starting. Relevant permissions and Guest policy are also checked as actions execute. A later denial, including a policy change during a delay or wait, stops remaining work without undoing earlier effects. Authorization denials cannot be bypassed with `continue_on_error`.

Turn on **Continue to AI** when the local sequence should run first and the provider should then answer. See [What should be sent to AI?](#what-should-be-sent-to-ai) for the input choices. Home Assistant evaluates the native sequence in this order.

1. A failed or aborted script, including **Stop** with `error: true` or a false top-level condition action, returns the rule's failure response. It never calls AI.
2. A final **Set conversation response** value returns that response, overriding the generic success response. It never calls AI. Home Assistant's latest effective setter wins; parallel setters can be timing dependent.
3. A successful **Stop** consumes the request locally. It returns a prior conversation response if one exists, otherwise the rule's success response.
4. After normal completion without a final conversation response or stop, **Continue to AI** enters normal AI handling for this user turn when enabled; tool continuations can require additional provider calls.
5. Otherwise, the rule returns its success response.

A condition inside `if`, `choose`, `repeat`, or another nested sequence halts only the scope Home Assistant halts. A fatal wait timeout (`continue_on_timeout: false`) follows the failure path; `continue_on_timeout: true` can complete normally. Earlier successful side effects are not rolled back if a later step fails. Use native `variables` and service `response_variable` values in later script actions, including **Set conversation response** for templated replies. The separate success and failure responses are static text with optional sentence-pattern captures such as `{device}`.

### A quick reply for one command

For a frequent command such as “Turn off the hall lamp”, use **Equals**, choose **Run actions locally**, select **Light: Turn off** (`light.turn_off`) and pick the lamp. Leave **Continue to AI** off. Use a short **Success response** such as “Home Assistant accepted the request.” For **Failure response**, use “Check the lamp before asking again.” Confirm the phrase with **Preview match** before trying it on a safe test light. A successful service call alone cannot verify the physical result.

**If you want an AI reply after the action**, consider what the model should receive. Sending the original command can lead to repeated actions. The editor offers three outcomes.

- Leave **Continue to AI** off to finish locally.
- Turn it on and keep **Function Tools → Skip · Answer only** for a reply without Function Tools. This is the default for a new local handoff.
- Select **Allow tools** only if the AI should be able to request another action. Your assistant’s normal tool permissions still apply.

Existing handoffs keep their saved tool choice. Local actions still run. To ask a separate question, send just the captured question or a custom request.

EOAI stops a narrow repeat when an **Equals** rule forwards the original request after one direct `turn_on`, `turn_off` or `toggle` command. It checks the current caller, one resolved entity and the prepared service data. A plain command through `homeassistant` can match its equivalent on the entity’s domain. This check applies to matching service calls EOAI dispatches during the same handoff. It cannot catch every route to a device, actions inside external tools or scripts, overlapping target groups, or a separately spoken request.

When AI fails to reply, check what the local rule already did before repeating anything. A rule can finish even if some steps were skipped or allowed to fail.

### Example: fast local script

- Phrase: `good night`
- Match: **Equals**
- Action: `script.turn_on` targeting the Goodnight script
- Response: `Good night`

## AI input and settings {#ai-routing}

Choose **Send request to AI** to send the original request, a captured value, or a custom request. Leave the AI settings blank to use the current conversation settings. This behaviour needs no local actions.

Choose **Change AI settings for this conversation** for a command such as “Use low reasoning.” Set the model or reasoning effort, or turn on **Reset AI settings to defaults**. The rule acknowledges the change locally. It applies the settings to later requests in that conversation.

When sending a request to AI, use **Apply settings to** if the rule changes any AI settings.

- **This request only** applies the changes through the current user turn, including tool continuations. The next request inherits the existing conversation settings.
- **This and subsequent requests in the conversation** applies the changes now and keeps them for the current conversation.

The provider uses request settings first, then conversation settings, then the agent defaults. Conversation overrides are tied to the conversation identity, expire after inactivity and are bounded in memory. Ending the conversation clears its overrides.

Use **Model** for ordinary providers and **Deployment name** for Azure. Leave the field blank to keep the current model. For a different Azure deployment with a custom name, enter its **Underlying Azure model**. An exact catalogued model name can supply its own identity. Routing to the configured deployment can use its saved binding. Reasoning effort is validated against the effective model, including an inherited model, and accepts model-specific values where supported.

**Reset AI settings to defaults** applies to the selected scope. A request-only reset uses the configured defaults for that turn and leaves any conversation override in place. A conversation reset clears that override. Both also restore the configured Azure deployment/model pair where applicable.

Previously saved routing rules keep their behaviour. Editing the trigger or match type does not change whether a saved rule calls AI. You can disable or edit a disabled rule even if its model is incompatible. Enabling a rule with a fixed model validates it against the current provider and tools.

### Skip context or tools for one request

For a general question like “Quick question, why is the sky blue?”, you can leave home details out of the automatic context. **Quick question** is an example trigger you create.

1. Choose **Sentence pattern** and enter `quick question {question}`.
2. Choose **Send request to AI**, then **Send only a captured value** and select `question`.
3. Under **Context and tools for this request only**, choose **Skip** for all four items and save. Try “Quick question why is the sky blue?” Then ask a normal question without the trigger.

**Use assistant default** leaves the usual settings and permission checks in place. **Skip** applies through later tool rounds of that request, even if a model choice lasts for the conversation. These controls are also available after local actions when you choose **Continue to AI**.

| Setting | What Skip does |
| --- | --- |
| Exposed device states | Omits the automatic list of exposed entities and their states. Camera inspection also needs that list. An allowed function can still look up a state. |
| Function Tools | EOAI will omit Function Tool definitions and reject requests from the model to run them during this request. Local rule actions are unaffected. |
| Saved memories | Omits automatic saved memory recall and saved memory tools. Temporary memories are separate. |
| Knowledge sources | Removes the assistant’s Knowledge Library search tools. |

For “Is the washing machine still running?”, leave exposed device states, Function Tools or both at **Use assistant default**, depending on how the assistant gets the current state.

#### Privacy and permissions

These settings do not change assistant permissions or remove information already shared in this conversation. For example, if the assistant mentioned your address earlier, it may still see that message even when you skip saved memories. Skipping a source does not delete its records. Start a fresh conversation to avoid carrying over earlier messages.

If the model asks to run a function it used earlier, choosing **Skip** for **Function Tools** still blocks execution for this request. This includes configured and built-in functions, Function Groups, imported Home Assistant tools, memory and knowledge tools, and camera inspection. Automatic context can still be included unless you skip it separately.

These controls do not disable provider Web Search or limit custom templates, rule conditions or local actions. A rule can run local actions before sending text to AI. The next request uses the usual settings unless it matches a rule with its own skips.

### Repair rules that captured a routing choice

Older rules that used a capture in **Model**, **Underlying Azure model**, or **Reasoning effort** retain their values when loaded or restored. An enabled affected rule that matches and passes its **Only when** conditions stops with a repair message before changing routes, trying lower-priority rules, or sending a request to AI.

Open the rule and replace the previous captures with fixed values. You can also explicitly choose **Reset AI settings to defaults**. Save and check **Preview match**. Captures in trigger phrases, acknowledgement text, and the selected AI input remain available. Disable the rule to let lower-priority rules handle the request while you repair it.

## Matching modes

### Text matching

**Equals**, **Starts with**, **Ends with**, and **Contains** are case-insensitive and normalize punctuation and whitespace. Trigger text must still contain searchable text after normalization. Use **Sentence pattern** to match literal symbols. Existing triggers that normalize to empty are skipped. Rules can inherit the defaults or customize:

- **Match singular and plural words** handles conservative English forms such as `light/lights`.
- **Recognise equivalent phrases** maps different ways of saying the same thing to a main phrase. The seeded alternatives preserve the previous built-in behavior, such as `switch on` to `turn on` and `television` to `tv`. Alternatives can be added, edited, and removed. Ambiguous duplicate phrases are rejected.

Deterministic rules are evaluated from top to bottom in the order shown on the Request Rules screen. The first eligible match handles the request, regardless of match type.

Optional fuzzy matching was retired in 7.0.0. Saved 6.8.3 rules and backups remain loadable: legacy `fuzzy` and `fuzzy_threshold` settings are accepted and discarded, while all other rule settings are preserved. Previously fuzzy-only phrases now follow the normal unmatched-request route. Add explicit trigger phrases or equivalent phrases for variations you want to accept. Newly saved configurations and exports omit the retired settings.

Eligibility is checked before a candidate runs: a candidate whose **Only when** conditions are false is skipped, while conditions are never evaluated for rules whose text did not match. Once a rule is eligible, its actions or routing determine how to handle the request.

For example, if an earlier **Contains** rule and a later **Equals** rule both match the same request, the earlier rule wins. Move the Equals rule above it when that more specific case should take priority.

### Sentence patterns {#extendedopenai-sentence-patterns}

Choose **Sentence pattern** when parts of a command can vary. The editor provides **Optional**, **Choice**, **Capture**, and **Number range** insertion helpers; they build the same raw syntax shown below, which remains fully editable. This is a small syntax owned by ExtendedOpenAI; it is not a promise of compatibility with Home Assistant/Hassil grammar. Patterns are parsed and compiled when rules are loaded or saved, then matched by a bounded finite-state matcher.

Sentence patterns are case-insensitive but otherwise use their own exact grammar path. The text-matching switches are hidden for sentence patterns.

Literal spelling and constrained choices use the same Unicode and whitespace normalization as the input. Sentence-ending punctuation (`.`, `!`, `?`, `。`, and `؟`, including fullwidth equivalents) may follow a complete command. Punctuation explicitly written in a pattern still has to match; punctuation in the middle of a command is literal.

Supported syntax:

| Syntax | Meaning | Example |
| --- | --- | --- |
| plain text | Required literal text | `turn the light off` |
| `[text]` | Optional text | `turn [the] light off` |
| `[one|two]` | Optional alternatives | `[please|kindly] turn it off` |
| `(one|two)` | Required alternatives | `(turn|switch) the light off` |
| `{name}` | Non-empty free-text capture | `remember {fact}` |
| `{name=one|two}` | Constrained capture | `set {room=kitchen|bedroom} lights on` |
| `{name=min..max}` | Integer capture in an inclusive range | `set brightness to {level=0..100}` |
| `\` | Escape a syntax character so it is literal | `say \(hello\)` |

Optional and alternative blocks may be embedded inside a word, for example `light[s]` matches both `light` and `lights`.

A constrained capture both validates and captures the selected value. For example:

```text
[please ](turn|switch) {room=kitchen|bedroom|office} light[s] on
```

`please switch bedroom lights on` captures `room = bedroom`. A value outside the listed choices does not match.

Matching is case-insensitive, but captures retain the input's display casing:
`set Home Office mode` with `set {room=home office|kitchen} mode` captures
`Home Office`. Captures are not canonical identifiers. In supported Home Assistant
action templates, normalize explicitly (`{{ room | lower }}`) or map to an entity
(`{{ {'home office': 'light.office', 'kitchen': 'light.kitchen'}[room | lower] }}`).
Simple `{room}` response substitution preserves the captured text without
executing Jinja. Home Assistant action templates can deliberately transform
captures, for example using `{{ room | lower }}`.

Escapes also work inside constrained choices: `{value=a\|b|c}` accepts the literal values `a|b` and `c`, not separate `a` and `b` choices. Choices that become identical after Unicode, whitespace, and case normalization are rejected.

Numeric captures accept integer digits (including a leading `+` or `-` where the configured range allows it) and validate the value without expanding the range into thousands of alternatives:

```text
set brightness to {level=0..100}
```

`set brightness to 73` captures `level = 73`; `set brightness to 173` does not match.

A number range **validates** an integer, but the captured value is still **text**: `73` is captured as `"73"`, not the integer `73`. The original spelling (including a permitted leading sign or leading zeros) is preserved. To use it in a Home Assistant template for numeric comparisons or arithmetic, convert it explicitly, for example `{{ level | int > 50 }}`.

Free-text captures may contain multiple words. The matcher chooses the shortest capture that still allows the complete pattern to succeed. For example:

```text
add {item} to {list_name}
```

`add semi skimmed milk to weekly shopping` captures `item = semi skimmed milk` and `list_name = weekly shopping`.

The matcher compares free-text lengths first, in capture order. In
`add [{count=1..20}] {item}`, “add 3 apples” gives a count of 3 and an item of
“apples”. “Add 25 apples” leaves the count empty and captures “25 apples” as
the item. Make the count mandatory if you need to enforce the range.

To exclude an optional comma separator, write `turn on {thing}[,] please`.
Both `turn on kitchen, please` and `turn on kitchen please` capture `kitchen`.
The explicit optional literal consumes the separator. Captures otherwise retain
meaningful edge/internal punctuation, including punctuation-only values; the
matcher does not trim punctuation globally. Broader automatic normalization is
a separate semantic feature and does not rewrite existing rules.

Free-text captures must be separated by required literal or constrained text. Ambiguous patterns such as `do {first} {second}` are rejected. A pattern also needs at least one required literal, constrained capture, or numeric capture, so a bare `{anything}` cannot intercept every request.

All phrase variants in one rule must expose the same capture names. Use captured values in supported Home Assistant action templates (for example `{{ room }}`) or insert them into the separate Request Rule response with simple `{name}` substitution. Response substitution is deterministic and does not execute Jinja.

Named expansion syntax such as `<device>`, Hassil permutations using `;`, predefined Hassil slot lists, arbitrary regular expressions, lookarounds, backreferences, and repetition operators are not part of the ExtendedOpenAI sentence-pattern language.

### Matching bounds

Sentence-pattern matching is deliberately bounded. The grammar is compiled to a finite-state representation instead of recursively backtracking through every optional/alternative combination, so repeated optional terms do not create exponential work.

The current safety limits are:

- 200 characters per saved phrase;
- 25 phrase variants per rule;
- 500 Request Rules per agent;
- 8 levels of sentence-pattern nesting;
- 8 captures per pattern, of which at most 4 may be free-text captures;
- 32 choices per constrained capture, with each choice limited to 80 characters;
- 512 compiled states per pattern;
- 50,000 enabled compiled sentence-pattern states per agent;
- 2,048 characters and 256 words in a live or Preview match input, checked before and (for sentence matching) after Unicode normalization and case folding; and
- a shared aggregate matcher-work budget across every sentence pattern considered for one request.

The same parser, compiled matcher, input bounds, winner-selection rules, and aggregate work budget are used by live requests and Preview match. Matching itself runs outside Home Assistant's main event loop. Each match reads one complete configuration snapshot, even if rules or defaults are being saved concurrently. Compiled patterns are immutable and reused through a bounded cache.

Deterministic candidates are evaluated in displayed rule order. Matching stops at the first eligible rule. An unresolved sentence-pattern candidate that could determine the next match causes evaluation to fail safely if it exceeds the work budget.

Requests outside the supported character or word limits skip Request Rules and follow normal Assist processing. If the matcher exhausts its work budget while determining the winning rule, Assist reports a local error before running actions or handing off to another handler. Preview match reports which limit prevented a match.

If an existing stored sentence pattern is no longer accepted by the documented grammar or its safety bounds, it is preserved rather than silently deleted. The Request Rules screen marks that rule inactive with an actionable diagnostic so it can be edited or removed.

Inactive legacy rules can be disabled and repaired individually without blocking unrelated changes. Backups preserve them too; restoring a backup applies the same activation limits and diagnostics as loading stored rules. New or re-enabled rules must satisfy the current grammar and limits.

If stored Request Rules data needs repair, the page reports that changes cannot be saved and whether Request Rule matching remains available. Restore a valid **Request Rules** section through **Backup & Restore**, then reload the page.

A saved rule with a valid trigger and an action sequence that fails current Home Assistant validation keeps its priority. Assist reports a repair error when the trigger matches and **Only when** conditions pass. You can move the rule or disable it while you repair the action sequence. An invalid trigger remains inactive.

## Function actions

A rule can call an enabled Function Tool directly without sending the request to the AI provider. In Home Assistant's native action editor, add **Call configured function**, supply the exact configured **Function tool** name and provide an **Arguments** object. Arguments may contain fixed values or supported templates for captured request values; use the native YAML editor when that is clearer. The tool does not open a schema-generated per-argument form.

Saving, enabling, or duplicating an enabled rule checks the Function Tools called by its active actions. An enabled on-demand group is available to a local rule without loading it for AI. To call a Function in a disabled group, place **Enable Function Groups** as an earlier top-level action with a fixed target for the same assistant and group. Conditional enables do not establish availability for later steps. Home Assistant still checks permissions and the current Function and group state when each action runs. You can disable a rule with broken dependencies and retain its actions for repair. Restoring a backup or editing other Functions preserves those inactive arguments. Repair the arguments before reactivating the rule or action.

For example, match `Show {entity_id} attributes`, add **Call configured function**, set **Function tool** to `get_attributes`, and set **Arguments** to `entity_id: "{{ entity_id }}"`. Direct execution uses the same implementation, argument validation, current enabled state, Guest Mode policy, and entity-access checks as a model-initiated call.

### Branch and reply using a Function result

Set a Home Assistant `response_variable` on **Call configured function**. The variable holds the service response, with the Function's return value under `result`. Use it in later actions and in **Set conversation response**. This example optionally turns on a charger, then speaks the battery level.

```yaml
- action: extended_openai_conversation_responses.call_function
  data:
    function: get_device_battery
    arguments:
      device: Kitchen tablet
  response_variable: battery
- if:
    - condition: template
      value_template: >-
        {{ battery.result.level < 20 }}
  then:
    - action: switch.turn_on
      target:
        entity_id: switch.tablet_charger
- set_conversation_response: >-
    The kitchen tablet is at {{ battery.result.level }}%.
```

Use the path that matches the Function's return value. For a scalar, use `battery.result`. A Function can return its own `result` field, which remains under `battery.result.result`. If a producing action can be skipped or its errors can be continued, check that the variable and expected fields are defined before using them. Native Home Assistant variable scope applies in nested sequences.

Execution success is independent of the return value. False, zero, empty text and null are valid. **Preview match** lists configured Functions without running them. **Run live request** can run them after confirmation. Continue to AI passes the selected AI input to the provider. It does not automatically pass Function results. A final **Set conversation response** consumes the request locally.

### Repair rules from earlier versions

If a 6.8.3 rule or Home Assistant script already used a native response
variable, check its templates. For a tool returning an object with a `level`
field, change `{{ (battery.result.result | from_json).level }}` to
`{{ battery.result.level }}`. The current `call_function` action puts the
Function value under a single `result` key and preserves its data type. When a
call is scheduled instead of executed, the response contains the scheduling
confirmation in `result`, with `action_id` and `scheduled_at` alongside it.

Rules that use retired Function result aliases or that captured a Function response before 7.0.0 retain their authored actions and responses when loaded or restored. An enabled affected rule that matches and passes its **Only when** conditions stops with a repair message before running its actions, trying lower-priority rules, or handing off to AI. Disable the rule if you want lower-priority rules to handle the request during repair.

1. Open the affected rule. Use the action YAML editor to remove `result_alias` and `step_id` from the Function action's service data. Give the action a `response_variable` if it needs one.
2. Update references in downstream actions and move result-dependent acknowledgements from the static success response into **Set conversation response**. For example, replace `{battery.level}` with `{{ battery.result.level }}` there. If the rule already uses a native response variable, remove only the extra wrapper that EOAI used to add to the Function value. Review each path against the Function's actual result.
3. Confirm the response-format review when prompted, then save and run **Preview match**. Use **Run live request** when it is safe to perform the actions.

Review separately stored Home Assistant scripts or custom actions that call the Function service on a rule's behalf. The rule editor can review service calls in its saved action tree. Templates in separate Home Assistant configurations need to be checked where they are defined.

### Example: targeted Broadcast

Use `tell the kitchen {message}` with **Sentence pattern** and **Run actions locally**. The native **Call configured function** action uses **Function tool:** `send_broadcast`, with **Arguments** `destination: kitchen` (fixed) and `message: "{{ message }}"` (captured). Leave **Continue to AI** off. The tool and any containing Function Group must be configured and enabled, and Broadcast must be globally enabled. See the [complete Broadcast example](broadcast.md#custom-phrase-tell-the-kitchen) for the current editor fields and YAML.

## Groups and priority

Use **Group** to show all rules, ungrouped rules, or one group. Filtering changes which rules you see. Every rule keeps its place in the global priority order.

To change priority, set **Group** to **All** and clear **Search rules**. Drag a card or use **Move up**, **Move down**, **Move to top**, and **Move to bottom**. Changing a rule's group or deleting a group preserves the global order; deleted-group rules become Ungrouped. Groups and order are included in backups. The server checks the current revision when saving a reorder, so an older tab cannot silently overwrite a newer order.

### Repairing rules that used Continue matching

Rules that already had **Continue to AI** enabled keep their behavior. Other rules that used **Continue matching** are preserved in storage and backups and flagged for repair. When an enabled affected rule matches and its **Only when** conditions pass, Assist reports that it needs repair before running any actions or calling AI. Disable it to allow lower-priority rules to handle the request while you work on the repair.

Put any steps that should run together in one local rule. For example, combine two action sequences in one rule, or use native **Choose** and conditions to decide which steps to run. Enable **Continue to AI** if the rule should send the selected input after running its actions. It uses the current conversation model. You can change that model with a separate **Change AI settings for this conversation** rule. Review the updated rule in Preview match before using it.

### Preview match {#match-preview}

Preview match uses the real matcher and current Only when conditions without running actions, action templates, Function Tools or the provider. It recognizes an enabled, unconditional top-level Stop and a final literal conversation response (including empty text) as terminal. Disabled actions are skipped, and an explicit null response clears an earlier response. A Stop message is literal HA text; a templated action-enabled flag is not evaluated by preview.

**Execution readiness** identifies known repair blockers and currently unavailable services or named Function Tools referenced by direct actions. These checks use current registrations and settings. The live request still determines branch outcomes, permissions, template results, and inherited conversation settings.

Preview does not interpret nested branches, loops, parallel actions, service outcomes or action templates. When those actions could stop the script or set a final response, the AI handoff is marked **conditional**. Use **Run live request** (with confirmation) or Assist to observe execution.

Neither Management test reproduces the identity or device context of an
unsigned Assist satellite. **Run live request** uses the signed-in Management
user and calls the selected assistant directly. To check satellite-specific
tools, Memory ownership, or whether the Assist pipeline handles the request
before it reaches EOAI, test on the affected satellite and
[capture that turn](request-debugging.md).

### What should be sent to AI?

The following choices apply to **Send request to AI** and to local rules with **Continue to AI** enabled.

- **Original request** sends the spoken request.
- **Send only a captured value** sends one named capture from a **Sentence pattern**. With `deep think {question}`, saying “deep think why is the sky blue?” sends `why is the sky blue?`.
- **Send a custom request** sends the text you enter. It can be fixed or use captures in `{name}` form.

| Trigger | Custom request |
| --- | --- |
| `Morning briefing` | `Summarise today's weather, appointments, reminders and unusual household conditions.` |
| `Explain simply {topic}` | `Explain {topic} using accessible language and practical examples.` |
| `Research {topic}` | `Research {topic} using reliable sources and provide a balanced assessment.` |

Each referenced capture must be available on every possible match of every trigger. The custom request must contain text and can have up to 2,048 characters before substitution and 4,096 after substitution. Text inserted from a capture stays literal. Custom input uses plain text without Jinja, and the resulting text goes directly to AI without matching it against other rules.

**Preview match** shows the resolved input. It marks the handoff as conditional when native actions can stop the rule before the provider call. The provider, memory retrieval and conversation history use the resolved input. Conversation Archive records the spoken request.

### Moving Request Rules between installations

Use **Usage & Maintenance → Backup & Restore** to export a **Custom (private)** backup with **Request Rules** selected. On the destination, restore the Request Rules section to replace the assistant's saved rules, groups, priority order, matching settings, and equivalent phrases. The restore preserves each rule's saved enabled state, subject to validation. Review enabled rules before restoring and check their Home Assistant entities, scripts, and services. Restore configuration too if you need the matching Function Tools. See [Backup & Restore](backup-restore.md).

If stored matching defaults or equivalent phrases are malformed, Request Rules routing stops and the original data is preserved. Restore a valid Request Rules section to recover.

## Request Rules compared with native automations

Use a Request Rule when:

- the phrase belongs specifically to this Extended OpenAI conversation agent;
- a stable command should bypass the AI/API call;
- the phrase should change model or reasoning routing; or
- you want the rule and its response managed with the agent.

Use a native Home Assistant sentence-trigger automation when:

- the command should work independently of this integration or conversation agent;
- it needs automation triggers, conditions, templates, variables, traces, or modes;
- it should be owned alongside the rest of your Home Assistant automations; or
- native Assist handling should take priority before text reaches an AI agent.

The two approaches can coexist, but their sentence-pattern languages are separate. Avoid giving both the same effective phrase unless their routing priority is intentional.

## Security and limits

Request Rules are not semantic understanding and do not learn from history. They do not use embeddings, a general thesaurus, automatic suggestions, or speaker authentication. Use Equals or a narrow sentence pattern for locks, alarms, garage-style covers, and other sensitive actions. The editor warns about obvious sensitive action domains when tolerant text matching is active.

Home Assistant service validation still applies. Guest Mode uses backend authorization checks before the sequence starts and at the relevant execution boundaries. These checks prevent unauthorized work; they do not make a multi-step rule atomic or roll back actions that already succeeded.
