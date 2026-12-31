# Backup & Restore

Open **Extended OpenAI → Usage & Maintenance → Backup & Restore** to create or restore a private backup for one conversation agent.

An import or restore cannot turn off [Read-only assistant](read-only-assistant.md) for an existing protected destination. Older backups may lack this setting. Review the saved tools, local actions and rules before deliberately turning the switch off. To enable it through a restore, first finish or cancel any pending Scheduled Actions.

A **Full Backup (private)** includes the selected agent’s saved configuration, Request Rules, memory, Knowledge, retained conversations, Guest Mode schedule, usage history and, unless the connection uses static custom HTTP headers, provider credentials. Use **Custom (private)** to choose sections. Each selected section replaces the corresponding saved data on the destination. Private exports are unencrypted. Keep them private, especially when Configuration is selected.

The [conversation ID header](../getting-started/manage-connection.md#group-requests-by-conversation) is a separate permission. Private backups omit it even when they include the provider connection. After restoring a provider connection, review its address and enable grouping again if needed.

Private ZIP backups are limited to 160 MiB compressed and 320 MiB uncompressed. Legacy plain JSON imports are limited to 128 MiB of file data and 128 MiB of decoded source text. Imports also limit decoded document size, nesting, and individual values. If a Full Backup exceeds a limit, export smaller groups of sections with Custom.

If a restore is interrupted, follow the panel’s recovery instructions and preserve the recovery files. If the result is uncertain, check the destination’s saved state before retrying. [Interrupted restore](#interrupted-restore-or-uncertain-result)

## Before downgrading with custom HTTP headers

**EOAI 7.0.0 and 7.0.2 can include saved header values in unencrypted
private backups.** Replacing the integration files leaves the provider
settings in Home Assistant. If you downgrade with headers still saved,
those versions export them in **Full Backup (private)** and in **Custom
(private)** when you select **Configuration**.

Create your private export before downgrading, while the version that
omits the connection is still running. If you have already downgraded,
leave **Configuration** out of custom exports or return to a version
that protects the headers before creating a full export.

When importing such a private backup through Management, EOAI skips the entire
provider connection, including the fallback key. You can still select valid
assistant sections. Keep the original file private.

Upgrading again does not change existing files. Keep those backups private.
If you shared one with someone who should not have access, rotate the
exposed credentials, including any API keys or session tokens.

## What a full backup includes

A full backup contains the selected agent's:

- saved configuration, including Function Tools, Function Groups and selected Skill names
- Request Rules, including their groups, global priority order, matching settings and wording alternatives
- persistent memories
- active temporary memories with their original expiry time
- Knowledge Library source text and metadata
- retained conversation archive sessions and turns
- Guest Mode schedule
- saved lifetime and daily usage totals, plus request and run details within their retention periods
- the parent provider connection and credentials unless [custom HTTP headers](../getting-started/manage-connection.md#custom-http-headers) are configured. In that case EOAI omits the entire connection. Keep a separate secure copy.

## What it does not include

Installed Skill files, external Home Assistant scripts/files/services, integration-wide Quiet Hours and Broadcast settings, and the pending delayed Function Tool queue are not included. Reinstall or copy Skills and preserve external dependencies separately when moving to another Home Assistant installation. Recreate any pending [Scheduled Actions](delayed-function-tools.md#review-and-cancel-pending-actions) you still need on the destination. Use an appropriate Home Assistant backup when you need to preserve the wider installation.

Temporary runtime state such as requests currently in progress, Function Groups loaded only for the active conversation, caches and locks is excluded. Historical backup versions excluded parent credentials and redacted recognized inline secrets; their import semantics remain unchanged.

Provider restoration requires an explicit shared-connection choice because other agents may use that connection. EOAI checks all assistants sharing that connection before applying the replacement in the same recoverable transaction as the selected agent data. See [credential security](credential-security.md) for scope, format versions and limitations.

## Create an export

1. Select the conversation agent you want to back up.
2. Open **Usage & Maintenance → Backup & Restore** and choose **Export type**.
3. For **Custom (private)**, select the sections to include.
4. Choose **Create export** and save the downloaded file securely.

Exports use saved configuration. Save any draft settings first if you want them included.

To move a custom setup privately, choose **Custom (private)** and select **Agent configuration and Function Tools** and **Request Rules**. The configuration section includes provider credentials. Existing Shareable Setup and configuration export JSON files still work with **Import / Restore**, including older reviewed custom files. Configuration export files also work with **Assistant actions → Import configuration**.

## What happens when you restore

1. Select the destination conversation agent and choose **Choose file** under **Import / Restore**. The panel accepts Extended OpenAI JSON exports and ZIP backups.
2. Select **Sections to replace**, then review the validated summary. The preview compares current and restored counts and calls out empty replacements that clear existing data. For Request Rules, it shows rule, wording group and rule group counts and flags changes to matching defaults. For Usage, it shows replacements to lifetime totals and daily history, plus request and run counts after retention. If restoring Configuration shortens retention while Usage is unselected, the preview shows how many destination detail records will expire. Retention preserves daily and lifetime Usage totals.
   If Conversation archive is selected, the preview shows how many imported conversations and turns will remain after retention and warns about immediate expiry. If it is unselected, Configuration restore preserves the destination's retention period when the incoming period would shorten it.
3. If the backup needs user mappings, choose an eligible Home Assistant user for each source user. If two users have the same name, check their Home Assistant user IDs in the list. Review each assignment in the confirmation. The preview warns when separate source users' personal data would become accessible to the same destination user. If a selected account becomes unavailable before confirmation, preview the backup again and choose an active account.
4. Choose whether to **Also restore the provider connection**, if the file contains one. This affects all agents sharing that connection. If it has custom HTTP headers, you must confirm their removal. Leave the connection unselected to keep them.
5. Review any unresolved destination references listed in the preview. Compatibility warnings can identify missing selected Skills, unavailable HA tool references, and missing literal service or entity references. The preview keeps reliable warnings when an advisory source is unavailable. Verification of Guest and Voice Identity privacy references is required. If the results indicate that guest access or ownership could change, acknowledge the warnings when confirming the restore.
6. Choose **Restore selected sections** and confirm the replacement.

Validation checks the combined destination configuration, including Request Rule references to Function Tools. An incompatible combination of selected and unselected sections must be resolved before restore. Temporary memories that have already expired are discarded. If configuration is selected, restoring it replaces any unsaved configuration draft for the destination agent.

When Configuration is selected, the preview checks Guest Mode entity, area and label references and Voice Identity device and Assist satellite assignments against exact Home Assistant IDs. An unresolved Guest exclusion can leave the equivalent destination targets accessible. An unresolved Voice Identity assignment can send requests through the unmapped policy, which can change which personal data the assistant accesses or retains. Restore keeps the original references. Review and update them for the destination before relying on the imported restrictions or assignments. Home Assistant user ownership mapping is a separate required step when source users are unavailable.

Every selected section replaces the agent's corresponding saved data rather than merging the backup with what is already there. Private Request Rules are restored with their saved global order and groups. Some legacy Shareable Setup files contain an empty Request Rules section. Deselect it to keep the destination's rules. Knowledge search indexes are rebuilt from the restored source text, and usage totals are replaced rather than added again.

Home Assistant processes one backup preview or restore at a time across all assistants. If another import is busy, wait for it to finish and retry.

## Interrupted restore or uncertain result

If the panel reports pending recovery, restart Home Assistant as directed and resolve any reported storage problem before trying another restore. Keep the recovery files intact. If the browser reports **Restore outcome is unknown**, refresh the agent's saved state before deciding whether another restore is needed. If the restore committed and a follow-up refresh or reload failed, check the assistant's saved state before retrying.

## Advanced transfer and recovery details

Before offering a ZIP for download, the browser checks the received bytes against the server's CRC-32 checksum. Verification also works over local HTTP and uses the existing download chunks. The ZIP separately carries a SHA-256 checksum for import validation. Legacy one-message inspection validates the document. Restore planning then checks credentials, ownership, retention, and other destination requirements.

Backup inspection and Configuration import reject malformed Unicode in JSON and YAML fields. Valid Unicode, including a matched high and low surrogate written as escapes, is accepted.

Home Assistant processes one backup preview or restore at a time across all assistants. If another import is busy, wait for it to finish and retry. Large Conversation Archive restores stream the private recovery journal to disk, then write and verify transcript history one monthly file at a time. The journal contains both the previous and incoming Archive data. Its atomic commit can briefly require space for two copies of the journal, in addition to the transcript files. Validating the upload and keeping the active Archive available still require RAM.

Restore is designed to avoid leaving only half of the backup applied. If saving the restored data fails part-way through, Extended OpenAI attempts to return the agent to the state it had before the restore began.

Delayed Function Tools are paused behind the same restore operation, so a due action is not deliberately run while the agent's configuration or restrictions are only partly restored.

Before restoring a shared provider connection, Extended OpenAI checks every assistant that uses it and their enabled AI routing rules. When the replacement connection introduces a function-tool limit, the check reserves space for eligible saved Home Assistant tool references even if the current user cannot resolve them. If any assistant is incompatible, restore stops before applying changes.

Extended OpenAI verifies the restored shared provider connection and the assistant configuration on disk before confirming the restore. If configuration publication fails after the commit decision, recovery completes the saved transaction before releasing the affected provider.

On startup, a saved restore decision determines whether EOAI recovers the previous state or finishes a committed restore. The affected assistant stays blocked until recovery completes. An unreadable journal can block the shared provider until recovery establishes the journal’s scope or verifies its absence. Assistants on unrelated providers can continue to load.

### Damaged saved data

The integration's diagnostic download includes a content-free storage recovery report and guidance for cases without a usable journal. See [Retained data or settings cannot be loaded](../troubleshooting.md#retained-data-or-settings-cannot-be-loaded). File presence is not proof of valid contents; the report neither reconstructs records nor changes recovery authority.

Persistent Memory, Knowledge and Request Rules preserve malformed, duplicate and over-limit records in their original store. Valid records remain readable where loading permits it, but edits and full backups are rejected when they would discard the damaged material. Harmless normalization of valid legacy records continues. Memory content is not classified for sensitivity: structurally valid credentials and personal facts are preserved, including beside damaged records.

The error reports that storage needs repair. Keep the original store private; an administrator can repair it with Home Assistant stopped, or restore a validated backup into a clean assistant. Ordinary restore into a damaged destination can also be blocked because it cannot capture a complete rollback snapshot. An existing validated restore journal can still replace a readable damaged collection; its write must succeed before that collection accepts ordinary edits again. Initialization-blocked recovery is limited to validated existing journals, as described below.

Temporary Memory uses the same record metadata checks for loading, failed-write readback and backup validation. Invalid IDs, duplicate IDs, source markers or creation/update timestamps block loading before cleanup can overwrite the damaged generation. Duplicate IDs are rejected even when the records have different owners or one has expired. Valid expiry and owner cleanup still apply normally.

Other malformed Temporary Memory records also block initialization and failed-write readback. Startup preserves the complete raw generation for repair, including any structurally valid credential-bearing siblings. The store remains unavailable until repaired; valid expiry and owner cleanup resume only after the generation validates.

Archive and Usage retain usable records for reads when malformed containers, records or duplicate identifiers are detected. Archive preserves the original metadata and partitions while removing content bound to validated private sessions. When only Usage details need repair, healthy lifetime and daily totals continue to be recorded. If aggregate data needs repair, the Usage page warns that the totals can be incomplete. The original damaged data remains available for repair.

A complete backup requires intact Usage data. To back up the other sections, choose **Custom (private)** and leave out **Usage**. An in-place restore can leave damaged Usage untouched when it excludes Usage and keeps the current Usage retention settings. Replacing Usage or changing its retention still requires an intact rollback snapshot. When damage is limited to loaded request/run records, an administrator can confirm **Clear recent details** to reset that history while preserving healthy aggregates. Unreadable stores, malformed detail containers or damaged aggregates still require separate recovery. See [Usage storage and retention](usage-statistics.md#storage-and-retention).

Before replaying its local partition journal, Archive validates the complete candidate, including unchanged partitions, unique turn IDs, session associations, turn counts and active bindings. Invalid intent or an unreadable unchanged partition leaves the journal and destination files untouched. A partition fully supplied by valid journal intent can be replaced even when its existing file is unreadable. This partition-journal protocol is distinct from the full-agent journal recovery described below.

Full-agent journal verification reads the actual file rather than a pending HA save or shared load cache. An explicit journal save during shutdown finishes its write before verification; deferred RAM data cannot serve as commit evidence.

On POSIX, retiring a full-agent journal also syncs its containing directory. The final absence check repeats that sync and determines whether the journal is retired. A successful check settles an earlier lost removal acknowledgement during a live restore or interrupted recovery, including recovery of a shared provider whose assistant was deleted. A persistent sync failure keeps recovery quarantine active until a later check verifies absence. Windows retains its existing deletion guarantees.

If the journal's final absence cannot be verified, the restore reports that recovery is pending even when it has confirmed the commit. The assistant stays in recovery quarantine. Recovery checks the journal's size, nesting, and decoded allocation before loading it. If those checks fail, the original file stays in place for recovery or inspection.

An existing validated full-agent journal can now recover Temporary Memory and Knowledge when malformed destination data prevents normal initialization. Recovery uses the journal's durable decision (rollback while applying, target after commit), replaces only a collection whose normal getter rejects its data, then retries the production loaders and the normal full apply. Failed writes retain the journal and quarantine for retry. This path requires exclusive recovery ownership and does not allow a new restore to skip its rollback snapshot. Corrupted Archive transaction intent can also be replaced from the selected full-agent snapshot: recovery stages a fresh validated Archive intent, preserves local active bindings, and empties old indexed months omitted by the selected snapshot before rebuilding the normal manager. Storage I/O failures still fail closed and retain quarantine for retry.

If there is no existing recovery journal and the original assistant cannot provide a complete rollback snapshot, create a clean assistant and restore the external backup there. The normal restore transaction then has a valid empty destination snapshot, while the original assistant's damaged files remain available for repair. Direct overwrite of an arbitrary damaged destination is not part of the current restore API.

### Interrupted transfer files

Transfers are not resumable across Home Assistant process restarts. New upload and export payloads live in an EOAI-private staging directory under `.storage`. Native owner locks protect active processes; startup removes abandoned owners after their locks have been released. Recovery neither recreates transfer sessions nor applies an abandoned import. Normal cancellation, expiry and shutdown still remove payloads.

Files created by older versions in the system temporary directory have no reliable owner metadata. They are left untouched rather than deleted by a global temporary-file scan. Inspect any known historical residue manually; a filename alone does not establish that another process has stopped using it.

### Security and active conversations

A full private backup can contain credentials, prompts, memories, Knowledge sources, conversation history and usage information. A custom private backup contains the sections you select, including provider credentials when **Agent configuration and Function Tools** is selected. These backups are unencrypted. Keep them private. See [credential handling and recovery](credential-security.md).


Selective restores preserve active Archive privacy bindings when Archive is not
selected. The private local restore journal includes those same-agent bindings
for rollback and interrupted-transaction recovery. Portable exports omit them;
explicitly replacing Archive with imported data still starts without imported
active conversation bindings. A failed restore does not resume saving a private
conversation when its prior state is recovered.

When a committed restore resets live conversation history, that reset also applies
to Home Assistant's live context for the affected assistant. Active private
conversations keep their privacy bindings. A Knowledge-only or Usage-only restore
can keep verified, retained live conversations.

Local recovery snapshots also preserve content-free active unretained sessions. These sessions are excluded from portable backups and durable Archive metadata, and recovery validation rejects any turns attached to them.
