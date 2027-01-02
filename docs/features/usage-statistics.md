# Token-only usage statistics

Extended OpenAI records provider-reported token usage. It does not contain a pricing catalogue, estimate cost, convert currencies, or project bills.

## Who can see activity

The management panel and its WebSocket summaries reserve assistant-wide usage totals for administrators. EOAI records these totals per assistant and cannot reliably separate them by user. Selecting a personal scope does not change how usage is recorded. In Overview, other users see their own long-term memory count. Administrators see the assistant total. Shared memory access is unchanged.

Home Assistant separately controls access to usage sensor entities and their history. Review those permissions if activity totals are sensitive.

## Provider requests and conversation runs

A **provider request** is one API call. A **conversation run** is one complete user turn, from the start of processing until the final response or error. Tool loops and context summarisation can cause one run to contain several provider requests. Foreground requests, including a preflight context summary needed by the current turn, share that run’s ID. Deferred summaries after a reply remain detached from finalized runs and contribute to aggregate usage. Hybrid Memory embedding calls also count as provider requests, including failed attempts; provider-reported embedding input tokens are included.

A turn completed locally by EOAI counts as a run with zero provider requests.
Work completed by Home Assistant before it reaches EOAI is outside these totals.

Usage is scoped to the conversation assistant. **Test assistant** counts toward that assistant's totals. AI Task entities and the provider-level `query_image` service have no conversation-assistant totals.

Provider-request counters and tokens are committed when each real provider request finishes; the conversation-run counter is committed once when the complete user turn finishes. This keeps one user turn distinct from any additional provider rounds it triggers and preserves completed request usage even if the run is interrupted before its normal final response.

Requests and runs still count when provider metadata is missing or a count exceeds Home Assistant's unsigned 64-bit JSON range. Valid fields are kept. An unavailable total can be derived from the valid reported input and output counts when their sum fits, and other unavailable token fields remain zero. Accumulated counters stop increasing at that range limit so later requests can still be saved. Failed, cancelled, interrupted-stream, and exception paths finalize their run once.

Local context-size estimates are used only for history management. They are never substituted for provider-reported Usage tokens, so successful context trimming does not mean a provider returned token counts.

Detail expiry runs daily during inactivity as well as after requests. Expired details are hidden from reads immediately; lifetime and daily aggregates remain intact.

## Sensors

Each conversation-agent device has four disabled-by-default diagnostic entities:

- **Lifetime usage** keeps the existing lifetime-token unique ID and cumulative counters.
- **Usage today** uses Home Assistant's local calendar day. Provider requests are assigned to the local date on which that request completes; run-level metrics use the local date on which the run completes.
- **Usage this month** is derived from daily aggregates.
- **Last response usage** contains the latest retained completed run's bounded token, request, model, duration, and success details. It has no value when run-detail retention is disabled, after that detail expires, or after a successful **Clear recent details**. A failed clear preserves the retained detail. Lifetime, Today, and This month aggregate sensors remain intact.

No sensor is created per day, model, request, or transcript session. Lifetime,
Today, and This month update through accounting/restore listeners without polling.
Today and This month also refresh at Home Assistant's local midnight, including
across daylight-saving changes. Timezone changes refresh the period sensors and
their next midnight callback.
Last response usage receives accounting updates
and retains Home Assistant polling so an idle run that passes its retention limit
loses its value even without further usage. It then has no token value or run
attributes (Home Assistant displays an unknown state). This expiry may take up
to the normal sensor polling interval. The selectable management-panel history
period does not change the Today or This month sensor periods.

Lifetime usage uses Home Assistant's `total` state class without `last_reset`.
On upgrade from 6.8.3, this replaces `total_increasing` on the existing entity.
Restoring an older backup can reduce its value, which Recorder treats as a correction.
Today and This month show the current calendar bucket directly. Their
`period_start` attribute is the local calendar date the bucket starts on, in
`YYYY-MM-DD` format.

### Upgrading period sensors

Today and This month keep their entity IDs and continue to provide live values
and ordinary state history when included in Recorder. Recorder stops creating
new statistics for these two entities. Existing hourly statistics remain in
Recorder, and Home Assistant may flag the discontinued series in Statistics.
For new cumulative statistics, enable and record **Lifetime usage** and select
it in affected statistics cards or queries. Its accounting can include tokens
outside the daily history. If an intermediate build exposed `last_reset` to an automation, switch to the
`period_start` date attribute. The integration's Usage dashboard continues to
show totals from stored calendar buckets.

Before rolling back to 6.8.3, disable **Usage today** and **Usage this month**,
or exclude both from Recorder for the duration of the rollback. If a day or
month boundary passed while a sensor was display-only, 6.8.3 can interpret the
first value it records as a downward correction to that sensor's existing
statistics. Restoring a Home Assistant backup that includes Recorder also
restores the recorded statistics to the state in that backup.

During a Usage storage outage, the lifetime and period sensors are unavailable
while the assistant continues with in-memory accounting. **Last response usage**
can still show a retained response from the current session. Reloading the
integration retries saved storage if the fallback has recorded no usage. An
active fallback stays in place for the session, and the Usage page warns that
its counts are temporary. If an aggregate
needs repair, its sensors are unavailable and the Usage page labels readable
figures as potentially incomplete. Damage confined to request or run details
leaves aggregate recording active. **Last response usage** has no value during
repair because the newest saved run may predate the latest response. Damaged
details are preserved for repair.

## Management panel

Open **Extended OpenAI → Usage & Maintenance → Usage** to see daily token charts, input/output/cached/reasoning splits, run counts, recent runs, request details, and provider/model/API-mode breakdowns. There are no costs or prices.

The aggregate view can be switched between **7 days**, **30 days**, **90 days**, **Year to date**, and **All available**. Year to date means January 1 through the current Home Assistant local calendar date; it is not a trailing twelve-month period. The 7/30/90-day periods are inclusive Home Assistant local-calendar periods ending on the current local date. Date-only history keys are used for period arithmetic, so browser UTC conversion does not move usage into a neighbouring day at midnight or across daylight-saving changes.

A relative-period read belongs to the dates and Home Assistant timezone selected when it began. If these change, refresh the history to load the new period. **All available** identifies discrepancies when every daily page and the lifetime counters describe the same accounting snapshot. Legacy records can contain lifetime usage without matching daily records.

The selected period drives the aggregate token totals, chart, model/provider/API-mode breakdowns, run/request counts, and diagnostic ratios together. Year-to-date and all-available charts group the underlying daily aggregates by month for readability; the totals still include every stored daily aggregate in the selected period.

**All available** means all stored daily aggregate history, not the lifetime counter. Lifetime counters are persisted separately and can include accounting from before daily aggregate history became available, so all-available daily totals and lifetime totals can legitimately differ. The Usage page shows the first and last stored daily aggregate and calls out when lifetime counters are not represented exactly by the available daily history.

The **Usage diagnostics** section summarizes the same selected daily-aggregate period as the chart. It highlights cache reuse, run and provider-request success rates, average provider requests per run, average run duration, token mix, tool-call and web-search activity, and token distribution by model, provider, and API mode. This makes it easier to spot repeated provider calls, unexpectedly slow turns, poor cache reuse, or a model/API route accounting for most token use.

Run averages count requests and tokens from runs that finished during the selected period. A run that crosses local midnight contributes to its completion day. Standalone provider calls contribute to request and token totals only. Older Usage data may carry timestamps for individual runs without their original Home Assistant calendar dates. A period that includes runs without recorded attribution displays **Unavailable** for average tokens and requests per run. Daily and lifetime totals remain available.

Recent failed runs are called out separately. Recent-run and provider-request detail stays within its configured retention periods. Use **Requests** on a recent run to see its individual provider calls, or, as an administrator, **Browse retained requests** to include calls whose run detail has expired and calls recorded independently of a run. The detail includes stage, provider, model, API mode, token counts, cache and reasoning metadata, duration, requested tool-call count, web-search use, and success or error state.

When browsing retained requests, new calls do not move the start of the next page. Close and reopen the list to see the latest calls, or if a page has expired. Usage displays timestamps in Home Assistant’s time zone. Older timestamps with no offset are interpreted as UTC.

**Tool calls requested** includes valid calls received before a provider failure. It counts what the provider asked to run, including calls that never executed. Use [Request debugging](request-debugging.md) to investigate actual dispatch and effects for a captured turn. Individual requests display separate input, output, total, cached-input and reasoning counts, plus provider-specific counters when available. The detail view indicates when the management response omits additional counters.

**Retained runs without provider requests** uses the same recorded completion day as the daily totals, including after a Home Assistant timezone change or restore. If a legacy run could fall on either side of the selected period’s boundary, this count displays **Unavailable**. Clearing or expiring run details leaves the aggregate totals available.

When a daily model, provider or API mode breakdown exceeds its entry limit, the selected period includes those tokens under **Other (omitted from daily breakdowns)**. The displayed percentages include this remainder.

If a clear or retention write loses its acknowledgement, the integration checks what reached disk before saving further details. If the detail store cannot be read, new detail writes are suspended until storage can be reloaded. Healthy daily and lifetime totals continue to be recorded.

Routine checkpoint failures trigger up to three background retries, including when the assistant is idle. A retry uses current accounting and retention, and recomputes proposed deletions if the committed policy changes before submission. Clears and restores settle under their own storage transactions. Background retention also retries after its cooldown within a daily budget. Diagnostics distinguish pending writes, failed checkpoints, retry activity, and persistence. If the legacy compatibility copy cannot be read, it stays protected while the authoritative store continues recording. EOAI adds corroborated rollback-only usage before updating the copy. A copy whose original accounting cannot be verified stays preserved.

Recent-run timestamps are displayed in Home Assistant's configured timezone using the browser's locale, while the exact provider timestamp remains available on the semantic time element. **Cached input** is request content the provider has seen before and can reuse. It remains part of total tokens rather than additional usage, and may cost less than uncached input when the provider supports discounted caching.

A dash marks a token counter that can be zero or unavailable in the retained data. Reported token fields can be available independently, including cached input when no total is available. The integration keeps previously recorded provider-specific counters and standard measurements. It limits new optional provider-defined fields and indicates when some measurements were omitted.

Detailed request and run records are content-free. They never contain prompts, replies, tool arguments, tool results, memories, knowledge text, attachments, provider payloads, web-search bodies, or hidden reasoning.

## Storage and retention

If a loaded request or run history contains damaged records, an administrator can use **Clear recent details** and confirm the reset. This removes request and run history while preserving healthy lifetime totals and daily aggregates. Repair of an unreadable store or damaged aggregates requires separate recovery. A full backup requires healthy Usage storage. To export other sections while Usage is unavailable, use a custom export and leave Usage unselected.

Compact lifetime totals and daily aggregates are persisted as one authoritative aggregate snapshot when daily Usage storage is available; the existing lifetime-totals store is retained as a compatibility mirror. Request and run details have their own retention policy. Recorded completed-run averages survive clearing or expiring those details.

Routine writes coalesce bursts of activity. Pending aggregate snapshots reuse unchanged daily rows. Dense retention scans run off Home Assistant’s event loop and still publish changes only after storage acknowledges them.

The daily records remain readable after rolling back to 6.8.3. Saving Usage in 6.8.3 removes newer run attribution from the snapshot. After upgrading again, affected average tokens and requests per completed run show **Unavailable** until the selected period contains only runs with recorded attribution. Daily totals, lifetime totals, and retained run records remain readable.

After a completed save by the current version, re-upgrading can recover 6.8.3 standalone requests such as **Test assistant** when the compatibility mirror identifies the same saved aggregate. These requests count toward lifetime Usage because 6.8.3 recorded no daily entry for them. For older snapshots without that identifier, the combined aggregate remains authoritative because an interrupted save or restore can leave the mirror with different totals. The identifier may appear in 6.8.3's diagnostic details. Current diagnostics and backups omit it.

- request details: 30 days by default
- run details: 90 days by default
- daily aggregates: indefinite
- lifetime totals: indefinite

Detailed retention can be set to **Disabled** or 7, 30, 90, 180, or 365 days for
requests and runs separately. **Suspended · History kept** means the saved
setting is invalid. EOAI keeps existing details of that type and pauses
recording new ones until you save a supported setting. Saving **Disabled**
stops recording and deletes existing details of that type.

Pruning or clearing recent detail records does not alter daily, monthly,
selectable-period, or lifetime totals. Existing cumulative usage is loaded
without losing its lifetime counters, and initialization retries do not append
already loaded detail a second time.
