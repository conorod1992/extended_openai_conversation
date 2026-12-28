# Quiet Hours

Configure Quiet Hours from **Extended OpenAI → Capabilities → Quiet Hours**.

Quiet Hours gives Assist satellites a daily night-time schedule. When that period starts, Extended OpenAI can lower louder satellites' speaker volumes to a starting limit and optionally change their wake-word sound where Home Assistant exposes a compatible switch.

## Volume behaviour

The configured volume is a **starting volume limit**. When Quiet Hours starts, a louder satellite is turned down and an already quieter satellite is left alone. Satellites that become available later can also be adjusted.

When Extended OpenAI changes a speaker, it remembers the earlier volume. If the device reports a different volume after you or an automation adjusts it, Quiet Hours leaves it alone for the rest of that period, including after a schedule edit, discovery check or restart. The earlier volume is restored at the end only when the quiet setting is still in effect.

**No adjustment needed** means the device already met the setting when checked. A tighter limit can still lower an untouched speaker. **Left unchanged for this period** means Quiet Hours has released control or cannot verify that the starting value is unchanged. This can happen during the first active period after an upgrade. A new period or explicitly disabling and enabling the schedule starts a fresh check.

A speaker that advertises Home Assistant volume features must support absolute volume setting. Devices can round the requested limit to a supported step. Saving a new limit during an active period retargets retained speakers up to each speaker's original volume. A 0% limit can make voice responses and other audio inaudible on speakers Quiet Hours adjusts.

After Home Assistant starts, Quiet Hours catches up once an Extended OpenAI entry loads successfully. During a reload or a Home Assistant restart, existing quiet effects stay in place. A device may remain quiet past the scheduled end while Home Assistant is offline. At startup, EOAI uses the current schedule and the device's report to decide whether to retain the quiet effect or restore the original value. An existing entry can load and resume the local schedule after a temporary provider connection error or timeout during the startup probe. If no entry loads, for example because provider credentials are invalid, EOAI can still retry restoration while Home Assistant is running. The schedule resumes once an entry loads.

The daily schedule follows Home Assistant’s configured timezone. Changing that timezone in Home Assistant immediately rechecks the current period and resets its start/end timers. Existing control ownership and manual adjustments still govern application and restoration.

## Wake-word sound

The wake-word sound can be set to:

- **Off during Quiet Hours**
- **On during Quiet Hours**
- **Don't change it**

This controls the short sound played when a compatible satellite detects its wake word. Many satellites do not expose a separate switch for this, so the option is applied only when Extended OpenAI can discover a compatible switch or you select one manually.

## Satellite discovery and overrides

Extended OpenAI discovers Assist satellites from Home Assistant and selects controls automatically only when their association is unambiguous. The Quiet Hours page distinguishes automatic and manual selections, **Manual selection required**, no compatible control, and a selected control that is temporarily unavailable.

For speaker volume, exactly one enabled media player registered to the satellite's Home Assistant device is selected automatically. With multiple registered media players, select the correct speaker manually. Offline players and players without a current volume attribute still count; changes in availability, names, entity IDs, or platforms cannot make one player win over another. With no registered player, no speaker is selected. A selected speaker is adjusted only when it reports a usable volume.

Automatic wake-word sound selection is limited to one recognised stock Voice PE configuration switch: an ESPHome switch whose original firmware name is **Wake sound**, on a device identified as **Nabu Casa / Home Assistant Voice PE**. Multiple such switches require a manual selection. Generic switches, descriptive user names, and other devices or custom firmware do not establish this optional capability; select a switch manually only if it controls the wake-word chime. Unsupported wake-word sound is not a fault.

Saved manual selections take precedence. They follow the Home Assistant entity registry when a satellite, speaker or wake-sound switch is renamed, including across restarts. Removing a selected entity does not transfer its selection or restoration ownership to another entity that reuses its old ID. Leaving an override empty returns that satellite to conservative automatic discovery.

New volume and wake-sound changes require a durable Home Assistant entity registry identity so their original values can be restored safely after a restart. A retained manual selection without one (for example, a YAML-only control) stays selected but is left unchanged; a warning in the Home Assistant log identifies the skipped control. Other supported controls still operate. If the selected entity is registered later, reconciliation can retry it. Already quiet controls retain the usual respect for subsequent manual changes. Verified existing restoration obligations remain stored even while their devices are unavailable; legacy obligations without an identity still require the administrator review described below.

If a satellite temporarily stops reporting but its registered association still supports the saved policy, Quiet Hours retains the verified effect and waits for live discovery before making a new change. A reporting alias on the same device can still carry an existing effect. If live discovery becomes ambiguous during a quiet period, Quiet Hours retains verified existing ownership until that period ends. Independent changes still release ownership. Registry removal, disablement and explicit selection changes can make a control leave the policy and trigger restoration.

Saved overrides remain editable if a satellite goes offline or loses its registry binding. A replacement that reuses a saved entity ID requires the **Use replacement** action on the satellite card. Use **Clear saved override** and save to remove an orphaned satellite override.

If a renamed entity lands on an ID reserved by another saved selection, Quiet Hours keeps both bindings and shows the conflict. Clear the obsolete override or choose different entity IDs to resolve it.

## Use the schedule in automations

Quiet Hours exposes a read-only Home Assistant entity for the active period. It remains on for the whole scheduled window even when no speaker needs to be changed, so normal Home Assistant automations can use the same schedule for LEDs or other device-specific behaviour.

The saved schedule can also be enabled or disabled with:

- `extended_openai_conversation_responses.enable_quiet_hours`
- `extended_openai_conversation_responses.disable_quiet_hours`

These actions simply turn the saved daily schedule on or off; they do not create a second schedule.

## Practical notes

- The starting volume adjustment applies to the satellite media player, so other audio from the same speaker may also be quieter during the period.
- Quiet Hours does not overwrite a newer user or automation volume change merely to restore an older value.
- A satellite discovered later can be picked up without recreating the schedule.
- LEDs and other vendor-specific night-mode settings are intentionally left to ordinary Home Assistant automations using the Quiet Hours entity.

### Retrying restoration

The Quiet Hours page shows the schedule and device status separately. Device status reports recorded effects, pending adjustments, missing feedback and pending restoration. A device without a saved effect may have already been quiet or may have been adjusted independently. The binary sensor reports the schedule, even if no device could be changed. Disabling the binary sensor in Home Assistant leaves the schedule enabled.

If a controlled speaker or wake-sound switch is unavailable when Quiet Hours ends, its original value remains stored. EOAI retries restoration on discovery ticks, including while the schedule is disabled, and keeps the baseline across Home Assistant restarts. A confirmed independent device change releases ownership and its value is preserved through manager replacement in the same quiet period. Disabling or removing the final entry, or leaving it unloaded after a failed reload, triggers a restoration attempt. Final entry removal limits the time spent waiting for device services and retains unresolved records.

If an operational error prevents Quiet Hours from starting, it can still retry verified restorations while the schedule is paused. A saved store that cannot establish ownership stays paused for administrator review.

If a controlled entity is removed from the registry, its pending restoration stays tied to its original registry identity. Restoration resumes when that identity returns, even under a different entity ID. Quiet Hours saves these records in storage version 3. Downgrading to a release that supports only version 2 pauses Quiet Hours until you return to a compatible release.

Saving a changed policy succeeds before EOAI restores or changes devices. A failed settings save leaves the existing policy and device values in place.

Saving the same policy or changing only its schedule does not reclaim a manually adjusted control. Changing the speaker volume target also leaves manual wake-sound choices alone, and changing the wake-sound target leaves manual volume choices alone.

### Removal and reinstallation

The global Quiet Hours policy and Broadcast enabled setting are retained when the final EOAI integration entry is removed. Reinstalling EOAI loads these settings again. Disable each feature before removing EOAI if you do not want it to reactivate after reinstallation. Quiet Hours restoration records are also retained so unavailable controls can be restored when EOAI returns.

### Legacy ownership recovery

Some early development installations saved original control values without a `registry_identity`. Those records cannot prove which physical device created the restoration obligation. A matching entity ID, device association, or current volume does not establish that identity.

When an unresolved saved control or pending application lacks a valid registry identity, Quiet Hours pauses the entire feature and displays an administrator-review message. This includes the early volume-only `targets` format and stores containing both verified and unverified controls. No controls are applied, retargeted, or restored, and no settings or restoration records are rewritten. Verified controls in the same store are paused too; speakers may remain quiet until review. Other EOAI features continue normally.

The complete store remains unchanged, including original values, manual overrides, and older metadata. Period expiry, an unavailable device, disabling the schedule, clearing a selection, or restarting does not resolve the missing evidence. A recorded control identity that temporarily cannot be resolved is different: it continues through the existing identity and restoration mechanisms. A missing satellite identity alone does not pause a record that has a valid control identity.

Recovery requires administrator review:

1. Stop Home Assistant and back up the complete `.storage/extended_openai_conversation_responses.quiet_hours` file. Preserve that original backup unchanged. Inspect its JSON `data.active` section for `controls`, `pending_controls`, `detached_controls`, and legacy `targets`. Retain the `data.config` and `data.selection_identities` sections.
2. Start Home Assistant with the original file still in place. Quiet Hours remains paused. Identify the actual physical controls using reliable historical records or direct device checks. Resolve each reviewed restoration obligation manually through Home Assistant. Preserve newer user or automation choices; do not blindly restore a saved value. If the original device cannot be identified or is unavailable, leave its record unresolved and keep Quiet Hours paused.
3. Stop Home Assistant again before editing storage. Remove only the control, pending-application, or target records whose obligations have been reviewed and resolved. Do not insert today's registry identity into an old record. Keep unresolved records and all unrelated settings intact. Set `data.active` to `null` only if **every** remaining obligation, including verified controls, has been resolved.
4. Restart Home Assistant and check the Quiet Hours page. It resumes only when no unverified obligations remain and the saved storage format is supported. Do not change the Store envelope's version fields to bypass a storage-version error; use a compatible backup or seek maintainer assistance. Normal verified restoration records keep their usual recovery behavior. If the saved schedule is currently active, normal conservative discovery and starting-volume adjustments can run immediately.

This procedure preserves the evidence until an administrator can resolve it; it cannot reconstruct missing historical identities or promise automatic restoration of those legacy values. If you cannot establish ownership, retain the backup and unresolved store rather than clearing the records to dismiss the message.

Quiet Hours saves check the policy revision loaded by the editor. If selections
or settings change while the page is open, reload the latest policy before
saving. Renaming a selected satellite also migrates its pending applications,
so interrupted changes can resume under the same physical satellite identity.

Unsaved policy edits recovered after Home Assistant recreates the panel retain
the revision they were based on. If the policy changed meanwhile, saving asks
you to reload; explicitly discarding the recovered edits adopts the latest
saved policy. Pending applications retain satellite registry identities for
both automatic discovery and manual selections, so a rename can resume safely
without treating a replacement satellite that reuses the old ID as the same
application.
