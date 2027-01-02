# Conversation archive, privacy, and voice ownership

The optional conversation archive stores what was actually discussed. It is separate from persistent memory, which stores concise durable facts.

The archive is **off by default**. When enabled, the default retention is 30 days; model archive search, unidentified voice retention, and the shared-household archive are off until explicitly enabled.

Retention is measured from the most recent saved turn. When the selected assistant's retention period expires, the whole conversation disappears from Archive history, search and portable backups. Scheduled maintenance removes the expired storage records. If every Extended OpenAI provider entry is disabled when Home Assistant starts, Home Assistant may skip loading the integration. Scheduled retention and cleanup of removed assistants then resume the next time the integration loads.

## What is stored

Only the user message, the final assistant reply, timestamps, session/run identifiers, success state, and resolved scope/source metadata are stored. A title is normalized and truncated from the first user message locally. The user message and final assistant reply are each stripped of surrounding whitespace and limited to their first **40,000 characters** before storage. Text beyond that limit is omitted from the retained transcript, Archive searches and exported Archive data.

The archive does not separately capture hidden reasoning, intermediate tool messages, tool arguments or results, provider payloads, exposed-entity dumps, web-search bodies, image/PDF files, or attachments. Information quoted in the user message or final assistant reply is still part of that transcript. No extra model call creates titles, summaries, topics, embeddings, classifications, or metadata.

Monthly transcript partitions keep each write bounded. Compact session metadata is stored separately, and lexical search uses normalized phrase matching, token overlap, simple stemming, dates, bounded excerpts, strict result limits, and ownership validation.

## Searching prior discussions

Conversations, Memory and the Knowledge Library can find an exact Thai, Lao,
Khmer or Burmese word inside text without spaces. For example, searching
for `ประตู` finds `รหัสประตูสวน`. Include the vowel and tone marks. This
matching does not translate the query or infer word boundaries from a dictionary.

In the Conversations list, **Signed-in user**, **Device assignment**,
**Default voice user** and **Shared household** describe how the conversation
was assigned. A device assignment does not identify who spoke.

In Management, if a conversation search returns no results, a second search can match whole words with common Latin or Greek accent differences. For example, `fenetre` can find `fenêtre`. The assistant's archive search keeps its original spelling rules.

When model archive search is enabled, ask naturally:

> What was that restaurant you recommended last week?
>
> What did we decide about the leaking tap?
>
> What did we say about that Home Assistant problem?
>
> Search our past conversations for the garden watering schedule.

To browse the retained conversation inventory, open **Extended OpenAI → Data & Memory → Conversation history** in Management.

The model is told that archived advice may be outdated or situational and that archive text is not automatically a durable fact. Archive content is not injected into every prompt.

## Private sessions and deterministic deletion

These commands use backend tools; they are not a promise made only in generated text:

> Don't save this conversation.
>
> Make this conversation private.
>
> You can save conversations again.
>
> Delete this conversation.
>
> Delete our conversation about the medical appointment.
>
> Preview the conversations whose last saved turn was today.

Private mode applies only to the exact active session. Enabling it deletes already retained turns and the conversation-derived title for that session, returns the exact turn count, and prevents future turns in that session from being archived. Existing private-session titles are removed when loaded; importing an older backup also removes those titles. Other browser or satellite sessions are unaffected. Resuming saving creates a new retained session for future turns; private messages are not restored or saved retroactively. A request that makes the conversation private is never archived, even if it also resumes saving later in the same turn. This applies when saving was already active and is resumed before making the conversation private.

If the private marker is saved during a storage failure, the session is private and its previous turns are removed from Archive results. The reply reports that cleanup of the stored transcript is pending until Archive recovery finishes.

Archive privacy controls only this integration's transcript retention. It does not stop the active conversation from being sent to the configured provider, disable separate memory features or opt-in Request debugging, or erase copies already exported or recorded elsewhere. Review those settings separately when you do not want information retained.

Single-session deletion is exact. Semantic deletion begins with bounded search and requires selected session IDs. Date-range deletion selects whole sessions by their last retained turn in Home Assistant's timezone. The preview lists affected sessions, counts turns outside the selected dates and reports how many turns in the period will remain in later conversations. A conversation that continued beyond the selected dates stays intact, including its messages within the selected period. Deleting a conversation whose last message falls inside the period also removes its earlier messages. If the preview includes turns outside the requested range, open **Extended OpenAI → Data & Memory → Conversation history**. Review each affected conversation and confirm its deletion there to remove all of its turns. Date-range and whole-scope deletion return exact session and turn counts after confirmation. Deleting transcript text never changes token aggregates.

## Voice satellite ownership

An authenticated Home Assistant request user takes precedence for retained-data ownership. Without one, the selected **Unidentified voice requests** policy determines the scope:

- **Use a device assignment** uses the source device's explicit user, shared-household, or unretained assignment. Missing or unavailable user assignments use the configured fallback under **When a voice device is not assigned**.
- **Use the default user** uses the explicitly selected active Home Assistant user.
- **Use shared household data** uses the deliberately shared scope.
- **Don't use saved personal data**, or an unavailable default user, uses an unretained scope with memory writes disabled.

Scope remains stable for a retained archive session. See [Voice Identity](voice-identity.md) for device assignments and continuity boundaries.

The integration never infers identity from presence, room occupancy, phone location, Bluetooth, cameras, or the room containing a satellite.

An explicit mapping can assign each device to a user, the shared household, or unretained. A mapping identifies the configured archive owner, not necessarily the physical speaker. Home Assistant currently supplies a request context user and device ID, but not reliable speaker recognition; installations must treat technical execution users cautiously.

Shared memories remain separate from personal memories. Shared automatic memory is off by default, and the shared archive requires separate consent. Anyone able to use a shared assistant may be able to search or delete its shared archive.

Unidentified requests configured as unretained do not write into the legacy `__anonymous__` memory scope.

## Existing anonymous memories

Existing `__anonymous__` records are preserved as **Legacy anonymous**. They are never silently assigned to an administrator or integration owner. An administrator can inspect them in the Memories scope selector, reassign selected records to a user or shared household with exact counts, leave them in place, or delete them.

## Access and settings

Normal users can manage only their personal memory/archive scope. Home Assistant administrators can select personal, shared, and legacy scopes and manage retention and voice mappings for the selected assistant. Administrator panel selection never changes the scope available to model-facing tools.

Manage archive retention and model search, and review or delete transcripts, from **Extended OpenAI → Data & Memory → Conversation history**. Configure device ownership under **Assistant → Voice & identity**. Select the intended conversation agent before changing its settings; conversation-agent reconfiguration in **Devices & services** points to this panel.

If a transcript page fails to load, use **Retry loading turns** in the same dialog. The last loaded page stays available while you retry or choose another page.

The Archive upgrades its local storage format when opened. Older releases such as 6.8.3 leave the upgraded history on disk and cannot open it. Restore a pre-upgrade Home Assistant backup if you need access to the history while running the older release. Reinstalling the newer integration can reopen the upgraded Archive.

If Home Assistant stops during an Archive write, start it on the newer integration and let the Archive open and finish recovery before downgrading in place. If recovery cannot finish, restore the pre-upgrade Home Assistant backup. Once recovery has settled, versions that support the same monthly Archive format can open the saved history.

The integration's completion event now contains metadata only, rather than transcript text. Upgrading does not remove transcripts that older event consumers or Home Assistant Recorder already saved. See [Completion notifications and Recorder](credential-security.md#completion-notifications-and-recorder) for the event fields and upgrade considerations.
