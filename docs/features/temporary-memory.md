# Temporary memory

Temporary memory is short-lived factual context that the assistant may create
automatically and silently. It is separate from Persistent Memory: durable facts such
as “My parents live in Cork” remain candidates for persistent memory, while “My
parents are visiting this weekend” belongs in temporary memory and should expire at
the end of Sunday.

- **Off** disables model tools and automatic context injection.
- **Balanced** stores clearly useful near-term facts.
- **Eager** proactively stores useful short-lived context when it could plausibly be
  relevant again, preferring to retain it when uncertain while still avoiding
  trivial fragments and conversational filler.

These modes control automatic model use. **Off** is the default and does not delete saved records or prevent an authorized user from creating or managing short-term memories in the panel.

The model infers reasonable expiry in Home Assistant's configured timezone instead of
asking unnecessary questions. “Waiting for a parcel today” lasts through today;
“cooking pasta” or “watching Oppenheimer” lasts a few hours; “the plumber is coming
tomorrow” lasts through tomorrow; an explicit duration or date takes precedence.

Temporary records are stored separately in Home Assistant and survive restarts until they expire. Extended OpenAI selects recent, unexpired records from the scopes allowed for the current request and can include them in the model prompt even when they are unrelated to the question. Selection happens locally and is subject to the limits below.
The model can add, supersede, or forget records only in the scope derived from the
current request; it cannot choose another owner. Personal and Shared owners determine access; conversation and device continuity are metadata and do not grant access to another owner’s records.

When Temporary Memory is available to the assistant, it can use temporary_memory_search to find active facts beyond the automatic context window. Search matches keywords locally and returns up to 10 results from the current owner. If the assistant edits a result, it can use the returned update timestamp to guard against a stale edit.

After an upgrade or restore, older conversation- or device-scoped records whose owner cannot be established keep their original expiry. They are excluded from prompts and appear as a count in diagnostics and backup previews.

Non-administrators can see the active Temporary Memory count only for their own Personal scope. Administrators can see counts for other owners, including Shared household, as well as assistant-wide cleanup and legacy record counts. Expiry cleanup and owner migration are independent of the outcome of a requested add, edit or delete.

EOAI no longer classifies Temporary Memory content or categories to block secrets,
credentials, financial information or sensitive personal topics. Current user statements override stored
temporary facts. The Memories page has Long-term and Short-term views. **+ Add memory** on either tab opens one dialog with Memory, Type, Category and Owner; Short-term also asks for Expires using Home Assistant local date/time. The type defaults to the current tab and is fixed when editing.

Manual short-term creation records `source: manual`; model-created records retain `source: automatic`. Both permit credentials and sensitive personal facts within the configured access permissions. Automatic retention depends on the configured mode and the conversation LLM's interpretation of usefulness and user preferences. Expiry must include a timezone internally, remain in the future, and be within one year. The configured automatic mode does not prevent manual creation.

Content and categories retain type and size validation, including during editing, startup and restore. Personal/household access controls, owner migration, expiry and repair barriers remain.

If an edit would duplicate another short-term fact with the same owner, scope, category, expiry and provenance, Management leaves the draft open. Select **Save** again with the same draft to keep both records. If the original record has changed, reopen it before saving.

Adding an exact existing fact with the same category, expiry instant and provenance leaves its revision unchanged. If several records share that content and the submitted details still leave the target ambiguous, open the intended record to edit it directly.

Stored values may enter later model prompts, full private backups, selected custom transfers and explicitly enabled administrator request-debug captures. Backup encoding and ZIP transport are not encryption. Ordinary diagnostics and Usage do not include Memory content. Persistent Memory hybrid retrieval can additionally send its text/metadata to the configured embedding provider. EOAI Memory is not a dedicated secrets vault.

The upgraded Temporary Memory store protects saved records during a downgrade. Older releases such as 6.8.3 leave the upgraded store on disk and cannot open it. Reinstalling the newer integration reopens the preserved records with their original expiry.

## Review a short-term fact

In **Data & Memory → Memories**, select the short-term list and check the owner and expiry. Expand [Why did it remember this?](persistent-memory.md#why-did-it-remember-this) to check automatic recall and the latest eligible live session. The session and the fact can expire at different times. Edit or delete the fact if it is wrong. A [read-only assistant](read-only-assistant.md) cannot make that change in conversation.

## Limits and reminders

Each agent can retain up to 100 active temporary memories. A record holds up to 500 characters of content and a 64-character category. Automatic context includes at most 30 records and 6,000 characters, so retaining a record does not guarantee that it is included in every request.

Expiry removes context; it does not schedule a notification, reminder or delayed Home Assistant action.

Dates entered in the panel are resolved and displayed using Home Assistant's timezone rules, independently of the browser's timezone database. Changing another field preserves the existing expiry instant. New expiry times in a repeated DST hour use its first occurrence; nonexistent local times are rejected.

If an imported expiry is outside the range that Home Assistant can display in its timezone, the panel shows the finite expiry in UTC. You can keep that instant, replace it with a future expiry within one year, or delete the memory.
