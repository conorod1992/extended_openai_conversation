# Guest Mode

Configure it from **Extended OpenAI → Capabilities → Guest Mode**.

Guest Mode is a backend-enforced, per-agent privacy and safety boundary for
visitors using a Home Assistant conversation agent. It can start now or later,
expire at a chosen time, or remain active indefinitely. The integration owns the
schedule; its sensor is for visibility and automations.

Guest Mode applies to requests that reach Extended OpenAI. Turn off Home
Assistant's **Prefer handling commands locally** on every Assist pipeline that relies on
Guest Mode. With the setting on, Home Assistant can act on a matching command
before it reaches the selected assistant. The Guest Mode page lists affected
pipelines when they can be detected. Home Assistant evaluates sentence triggers
separately, so review any triggers reachable from those pipelines as well.

## Configure the guest policy

Open **Extended OpenAI → Capabilities → Guest Mode**. Fresh version 2 policies
start with no exclusions. Guest entity access starts with Home Assistant's
normal Assist exposure and subtracts every matching entity, domain,
area, or label exclusion. A match in any category denies the entity from prompt
context, discovery, reads, history, controls, and entity-scoped native tools.

Label exclusions also cover entities on child devices when the parent device
has the excluded label. This does not extend legacy allow-lists.

Optional separate control restrictions add another exclusion layer. When they
are off, control exactly matches read access; when on, control can only become
narrower. Home Assistant entity, area, label, and option selectors are used so
friendly names are shown while stable IDs are stored.

Knowledge and Functions each have **Off**, **On**, and **Custom** modes. Custom
Knowledge access selects source IDs from source titles and descriptions. Custom
Functions lets you select individual tools or Function Groups. Selecting a group
includes its current eligible tools, including eligible members you add later.
Disabled tools remain disabled, and native functions that cannot be safely scoped
are always denied. Shared-household memory has **Off**, **Read only**,
and **Read & write** modes and defaults to Off. Personal memory is unavailable.

**Allow the assistant to activate Guest Mode** exposes the one-way
`guest_mode_restrict` model tool and defaults on for new agents. It controls only
the availability of that restriction tool. Existing agents with no saved value
omit the tool. Turning it off never cancels, shortens, deactivates, or weakens an
active or scheduled Guest restriction.

Enabling the tool checks provider compatibility for the default model and enabled
AI routing rules. You can still turn off the tool or tighten Guest restrictions
while repairing an incompatible configuration.

### Existing configurations

The former allow-list grants access only to entities that match its selectors.
Version 2 starts with Assist exposure and allows every entity that no exclusion
matches. That includes entities exposed to Assist in the future. The converted
draft considers current Assist exposure and registered entities, including
registered entities that are currently unexposed. Review the draft before
saving and use area, label, or domain exclusions for groups of future entities.
The saved allow-list stays in effect until an administrator saves a complete
replacement. A legacy write-only shared-memory grant converts to **Off**.

Choose **Review converted settings** to inspect a derived draft, or **Start
fresh** to build a replacement. Neither changes the saved policy. Review the
effect on current and future exposure before choosing **Save changes**.

### Repair a malformed policy

When Guest Mode applies and its saved exclusions are malformed, EOAI blocks
guest capabilities instead of treating the damaged settings as empty
exclusions. If **Guest policy needs repair** appears, choose **Review repair**.
The repair draft retains valid selectors that can be recovered, including valid
IDs that Home Assistant cannot currently resolve. Review the affected selectors,
replace damaged values, and choose **Save changes** to apply the complete policy.
Opening, reviewing or discarding the draft leaves the saved restrictions in
effect. If schedule storage itself is unavailable, the status is **Unavailable**
and requests use restricted handling until EOAI can verify the schedule. Follow
the reported storage recovery guidance instead of assuming Guest Mode is off.

## Start, schedule, or end Guest Mode

The **Guest Mode** page shows status, scheduling controls, and non-sensitive resolved
policy counts. While inactive or scheduled, administrators see a preview of the
saved restrictions as they would apply now. The preview does not activate Guest
Mode or include unsaved edits. Warnings identify saved exclusion IDs that Home
Assistant can no longer find. Unavailable entities that still exist and areas
or labels without matching entities remain valid exclusions.

Administrators can activate now, replace the interval, shorten or extend it,
make it indefinite, end it, or cancel a future schedule.

Automations and scripts can use:

- `extended_openai_conversation_responses.guest_mode_update`
- `extended_openai_conversation_responses.guest_mode_disable`

Both actions target a config entry and conversation agent. User-originated calls
require Home Assistant administrator permission. Trusted system automations can
also call these actions. Datetimes without an offset use the Home Assistant timezone.

The trusted `guest_mode_update` action replaces the entire interval:

- Omit `active_from` to start now.
- Omit `active_until` for no expiry, even when `indefinite` is `false` (the default).
- Set `indefinite: true` to ignore a supplied end time.
- Supply `active_until` with `indefinite: false` for a finite interval.

Replacing a finite interval without supplying an end removes its existing expiry.
Start-only automation calls remain supported. The management UI separately
requires an end when its finite-interval option is selected.

The model-facing restriction operation is deliberately one-way. It can enable
Guest Mode, move a start earlier, extend an end later, or make the interval
indefinite. It cannot disable, cancel, delay, or shorten Guest Mode.

## Enforced behavior

While active, Guest Mode filters prompt entity context, discovery, configured
tools and groups, Knowledge catalogs/search/direct retrieval, state and history
targets, control targets, and native function execution. Stale tool calls are
checked again against the live policy before execution. Denied calls return the
generic message `This capability is unavailable in Guest Mode.` without naming
hidden resources.

Personal memory, owner archive access and retention, temporary memory, and skills
are disabled. Hosted Web Search defaults to **Off** for guests. An administrator
can allow it when the assistant's provider, API mode, model, and Web Search
settings support it. Guest turns can resume recent Guest context
under the selected continuity mode and normal timeout, using a structurally
separate Guest namespace. Guest never resumes owner context, owner never resumes
Guest context, and Guest turns are not written to the owner archive.

EOAI resolves the context available to the model at the next user turn.
It also rechecks Guest Mode at several points during a request. Activating
Guest Mode may block a later step, but a Script or other workflow already
underway may continue. EOAI cannot withdraw context already sent to a provider
or undo earlier actions. Start a new turn after changing Guest Mode.

Scheduled Function Tools are authorized again when due, using the originating
Home Assistant user's current permissions, the current Function Tool and entity
settings, and the Guest status at execution time. An action scheduled before
Guest Mode may be denied while it is active. An action permitted when scheduled
during Guest Mode can still run after Guest Mode ends if it passes the current
checks. Starting or ending Guest Mode leaves pending actions scheduled.

If guest access changes while Extended OpenAI is preparing a model call, it can
stop the call before sending it. If you see **Guest access changed during this
request**, start a new turn so the assistant can use the current permissions.

## Status sensor

Each conversation agent has a `Guest Mode` sensor with `inactive`, `scheduled`,
`active`, and `active_indefinitely` states. Attributes include `active_from`,
`active_until`, `indefinite`, `currently_active`, and `scheduled`.

Schedule changes and storage recovery publish sensor updates. A Home Assistant
timer follows the next scheduled start or expiry while listeners are subscribed.
Starts are inclusive and ends exclusive. A five-minute check notices clock
corrections that cross a schedule boundary, including after the final expiry.
Replacing or disabling a schedule, losing authoritative storage state, or
removing the last listener cancels its timers. After recovery, timers follow the
authoritative schedule again. Uncertain persistence makes the sensor unavailable.
Guest Mode enforcement continues to evaluate the schedule live on every request;
it does not depend on the sensor or its timer.

## Trusted configuration and limitations {#current-limitations}

Native `add_automation`, `get_energy`, and `get_user_from_user_id` are unavailable
because their effects or results cannot be reliably reduced to the guest entity
set. Execution restrictions cannot retract model context already transmitted to
a provider; the next user turn receives the fully rebuilt Guest context.

Script Functions with templated variables or action data are unavailable in Guest Mode because those templates can read data outside their action targets. Static Script Functions remain eligible; owner execution is unchanged.


Guest Mode enforces access through EOAI's supported paths. Administrators remain
responsible for the behaviour of prompts, templates, tools, scripts and
automations they make available. System, datetime and exposed-entity templates
are trusted context. They may deliberately read excluded states with Home Assistant template
helpers. The integration-provided exposed-entity variable and
`extended_openai.exposed_entities()` are filtered for the active Guest policy.
Review custom templates before allowing Guest conversations.

Administrator-authored Request Rule `Only when` and native conditions may inspect
excluded entities. Rule eligibility and controlled responses can reveal that
state; review those rules accordingly. Guest authorization checks directly
requested effects before starting a local sequence and again at dispatch. It does
not recursively inspect the indirect effects of permitted scripts or automations,
and it cannot roll back effects after unrelated runtime failures.

The Guest schedule editor displays and interprets entered times in **Home
Assistant's configured timezone**, not the browser's timezone. Newly entered
nonexistent or ambiguous local times are rejected. Existing unchanged instants
retain their original offset and seconds, including during repeated
daylight-saving hours.

Home Assistant actions through EOAI require explicit entity IDs or area, device,
floor or label selectors. The `entity_id: all` sentinel is rejected before dispatch:
Home Assistant expands it too late for EOAI to authorize the actual targets.

These Home Assistant timezone rules apply to both display and conversion; an unchanged existing schedule keeps its original instant.

**Activate now** uses Home Assistant server time, even if the browser clock is
wrong or a future schedule is displayed. Explicit scheduled starts keep their
configured Home Assistant timezone and DST validation. A finite interval still
requires a valid end field; the server decides whether that end follows the
immediate start. A rejected interval leaves the saved schedule unchanged and
keeps the authored interval available for correction.
