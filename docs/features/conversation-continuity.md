# Conversation continuity

Conversation continuity keeps recent turns as active model context when one Assist
run ends and a later wake-word or Assist request begins. It is different from
**Listen for a follow-up**, which only controls whether Home Assistant keeps listening
immediately after an answer.

Under **Assistant → Conversation**, set **Remember recent conversation**.

- Choose **Use Home Assistant sessions** to follow the conversation ID supplied
  by the caller or returned by Home Assistant. An existing unowned parent log
  keeps separate history (see below).
- **Remember by voice device** lets the same Assist satellite/device resume recent context.
  Device context is isolated by resolved privacy owner: changing the authenticated
  user or device mapping cannot resume another owner's history or session settings.
- **Remember by user across devices** lets requests resolved to the same Home Assistant user resume across
  devices. This uses the integration's existing authenticated-user and voice-device
  mappings; it does not perform speaker recognition. If a personal user cannot be
  resolved, continuity falls back to that device, or to a new/Home Assistant-default
  session when no usable device exists. Shared household scope is never treated as a
  personal user. A voice device mapped to a personal user keeps a separate live
  conversation from requests authenticated as that user. Both can use eligible
  retained data under the existing access policy.

Requests using the same Home Assistant conversation ID are serialized, including
device/user modes that fall back to Home Assistant default. Separate conversation
IDs can still run concurrently.

On HA 2026.11, Assist or another conversation agent can open a live parent log
before calling EOAI. EOAI keeps that unowned parent separate and returns the ID
of its own conversation. Across supported HA versions, this also applies to
direct `process` service calls that supply the ID of a parent log still cached
by Home Assistant. While that log remains live, later calls using the parent ID
resume EOAI's conversation for the same assistant, privacy owner and Guest state.
Activity through the parent ID refreshes its native inactivity clock when that
native session permits the caller. Clients should use the returned conversation
ID for subsequent turns.
Parent history is preserved rather than copied into model context. Explicit resets
and Core session expiry start fresh context; a replacement parent log does not
inherit the old log's binding merely because its ID is the same.

Delayed calls do not borrow a closed native caller log; continuation comes from
the current owned log or the configured continuity cache.

## Inactivity and lifecycle

For voice device or user continuity, **Resume recent context for** sets the
inactivity timeout. Each successful turn resets it. For per-device and per-user continuity, successful local responses also keep
the conversation's selected Persistent Memory bundle active. Context remains
subject to the normal threshold, truncation, summarization, and
token limits. Local intents and Request Rules that answer without a model keep
the latest 50 complete turns in live history. Conversation Archive follows its own
retention settings. Continuity mappings and conversation-scoped Function Group and Request
Rule state are intentionally kept in memory rather than persisted. A Home Assistant
restart therefore starts a fresh live conversation even if the configured inactivity
timeout had not expired.

You can ask the assistant to start over when its reset tool is available.
A [read-only assistant](read-only-assistant.md) cannot run that tool.
After a successful reset request, the current answer finishes first. The
integration then discards the active model context, the conversation's automatically
selected memory bundle, loaded Function Groups, and Request Rule conversation
overrides. The next turn starts fresh. If another request has already claimed the
same managed continuity session, ending that live context is deferred until the newer
request releases its claim so an in-flight conversation is not destroyed underneath
it.

This operation does **not** delete Persistent Memory, Temporary Memory, Knowledge
Library sources, or Conversation Archive history. Those are separate retained data
features and remain available according to their own settings.

## Related retained data

Continuity, Conversation Archive, Persistent Memory, and Temporary Memory are
separate. Continuity is active model context; Archive is retained searchable history;
Persistent Memory is durable selected facts; Temporary Memory is expiring current
context. Archive sessions use the continuity key when continuity is enabled, so a
deliberately resumed conversation is not fragmented, while the resolved privacy scope
still controls archive ownership.

Home Assistant's ChatLog and chat-session state is in memory and Core normally cleans
it after five minutes. The integration uses the supported conversation entity,
`async_get_chat_session`, and `async_get_chat_log` interfaces and keeps a bounded local
history copy for the configured active timeout.

Satellite-initiated task background (`extra_system_prompt`) stays available on follow-up turns in the same owned conversation, including when Core recreates its ChatLog within the configured continuity timeout. A current-turn background overrides it. Ending/resetting the conversation or crossing an ownership/privacy boundary clears that context; it is not persisted across restart. Custom prompts continue to control whether the background is rendered.

## Management

The **Data & Memory → Conversation history** page offers a compact administrator action to end a named active
continuity session. This remains an explicit management action; stale claim tokens
cannot recreate or mutate a replacement session after it has been ended.
