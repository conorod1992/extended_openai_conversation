# Broadcast

Broadcast sends a spoken message to announcement-capable Assist Satellites. Enable it from the **Extended OpenAI Overview** page. Administrators can choose destinations and manage delivery from the dedicated Broadcast UI; trusted automations can use the `broadcast` Home Assistant action. A model can use the `send_broadcast` native Function Tool when it is configured and available.

## Built-in voice command

A [read-only assistant](read-only-assistant.md) cannot send a Broadcast by conversation. Its setting does not turn off other assistants, the admin controls or Home Assistant automations.

On an assistant allowed to broadcast, turn on **Enable Broadcast** and say **“Broadcast dinner is ready.”** If the shortcut handles the request, EOAI queues “dinner is ready” for the whole home without an AI request. **Built-in voice command** is on by default beside the master switch in **Overview → Broadcast**. It works even when the selected agent's general local handling is off, and also accepts text sent directly to the conversation agent.

The command must start with `Broadcast` (case-insensitive), followed by whitespace or punctuation (`,`, `:`, `;`, `.`, `!`, `?`) and a nonempty message; for example, `Broadcast, dinner is ready`. Leading/trailing whitespace is ignored. The shortcut does not infer destinations or remove leading “that”. Leading `to`, `in`, `on`, `at`, `after`, `for`, and the old `a message` form use normal handling. Later `to`, `on`, `at`, `for`, `after`, or destination-like `in` wording also falls back before anything is queued locally: for example, `Broadcast dinner is ready in the kitchen`. Simple duration endings such as `Broadcast dinner is ready in ten minutes` remain immediate literal announcements. Accepted message text is spoken literally. This is a conservative syntactic check, not a language or scheduling parser; use a Request Rule or AI for targeted or future actions. It does not recognize `tell`, `announce`, or `send`.

Request Rules run first. A rule that handles the request or routes it to AI takes precedence over this shortcut. After the shortcut, other eligible Home Assistant local intents can run, then normal AI handling. EOAI never delegates `HassBroadcast` through its internal generic local-intent path, including when this shortcut is disabled. Once a command attempts queue admission, a failure is returned locally and never retried through AI. “Broadcast queued” confirms admission, not completed playback.

Administrators can turn **Built-in voice command** off to manage Broadcast phrases entirely with Request Rules or their AI model. This preference is saved globally and independently of **Enable Broadcast**. Disabling it does not disable the typed composer, Home Assistant action, Request Rules or Function Tools. Guest Mode skips the shortcut and retains its existing policy path. If Guest Mode activates or the shortcut is disabled while admission is awaiting authorization, EOAI rechecks before queue insertion and reports the rejection locally without an AI retry. Broadcast excludes the originating satellite or device. See [Destination permissions](#destination-permissions) for the caller checks.

Home Assistant's pipeline-level **Prefer handling commands locally** is separate. An upstream Home Assistant intent may execute before EOAI receives a request. Neither EOAI's shortcut switch nor its intent exclusions control that upstream behavior.

### Custom phrase: tell the kitchen

Configure and enable the native `send_broadcast` Function Tool for the selected agent under **Function Tools** first. Its Function Group, if any, must also be enabled. Enable Broadcast globally and ensure Kitchen resolves to the intended announcement-capable satellites.

Create a Request Rule with:

1. **Trigger phrases or patterns:** `tell the kitchen {message}`.
2. **How should it match?:** **Sentence pattern**.
3. **Behaviour:** **Run actions locally**. Add the **Call configured function** Home Assistant action (`extended_openai_conversation_responses.call_function`). Set **Function tool** to `send_broadcast`.
4. **Arguments:** fixed destination `kitchen`, captured message `message`. The current editor uses an Arguments object; enter the action below in its YAML editor. `{{ message }}` reads the request capture.
5. Leave **Continue to AI** off, use **Success response:** `Broadcast queued.`, then save the rule enabled.

```yaml
- action: extended_openai_conversation_responses.call_function
  data:
    function: send_broadcast
    arguments:
      destination: kitchen
      message: "{{ message }}"
```

“Tell the kitchen dinner is ready” calls `send_broadcast` with `destination: kitchen` and `message: dinner is ready`, without an LLM request. **Preview match** checks matching without sending; **Run live request** performs the announcement. Unknown/ambiguous destinations, disabled tools, policy denials and queue failures use the rule's failure response. No new rule capabilities are required. See [Request Rules](request-rules.md#function-actions).

### Upgrading from 6.8.3

The published 6.8.3 free-form targeted local parser has been removed. Its `tell`, `announce`, `send`, and targeted `Broadcast to …` phrases now need Request Rules or AI. Backend destination resolution and delivery remain available to the UI, Function Tool and Home Assistant action.

Existing Broadcast master-switch values are preserved. Older global storage without the new field defaults **Built-in voice command** to on. Explicit saved per-agent `HassBroadcast` exclusions remain opt-outs from the new command, even when general local handling is off; the global switch does not override them. They appear as unavailable legacy choices in the local-handling exception list, so they can be retained or explicitly removed. New agents do not offer `HassBroadcast` as a generic delegated intent.

To remove a legacy opt-out, open **Capabilities → Home Assistant & local handling**. If **Use Extended OpenAI local handling** is off, turn it on temporarily. Under **Command types sent to AI**, clear the checkbox for `HassBroadcast`. Restore your preferred local handling setting before choosing **Save changes**. The Broadcast shortcut can then work when its global switches and the assistant’s permissions allow it.

### Upgrading Home Assistant to 2026.12

Home Assistant renamed its imported Broadcast tool from
`assist_satellite__HassBroadcast` to `assist_satellite__broadcast`. The saved
reference to the old tool becomes unavailable. To keep using Home Assistant's
tool, choose **Capabilities → Function Tools → + Add → Home Assistant tool**, add **Broadcast
message**, and remove the old reference when you no longer need it.

Expose one model-facing Broadcast tool per assistant. Choose EOAI's
`send_broadcast` for idle-satellite queueing, destination controls, and delivery
status. Home Assistant's imported tool announces directly, outside EOAI's
Broadcast switch, queue, and history.

## Capacity limits

Broadcast accepts at most 4,096 message characters, 32 destination selectors and 32 resolved satellites per message, 100 active messages, 256 queued or delivering satellite deliveries globally, and 16 per satellite. A request exceeding any limit is rejected as a whole before any delivery is queued. Completion, expiry, and disabling Broadcast release capacity.

## Destinations and delivery

Select satellites directly or target them by device, area, floor, or label. Choose either whole-home delivery or specific destinations. Broadcast rejects a selection if an explicitly named satellite cannot receive announcements, with the usual exclusion for the origin. Device, area, floor and label membership is resolved for each request. Busy satellites wait until they are idle or the queue deadline passes. Turning Broadcast off clears work that has yet to start. Recent outcomes include older requests that have just completed, failed or expired. Delivery retains the original Home Assistant context.

Before calling Home Assistant, Broadcast checks that a queued satellite still has the same registry entry and device. If another satellite takes its entity ID, delivery to that ID fails. Check the recipient in **Overview → Broadcast** before sending again.

Queue TTL limits how long delivery can wait to start. Once the service call starts, a separate deadline allows 120 seconds plus one second per eight message characters, capped at 15 minutes. **Service completed** means Home Assistant returned successfully from its blocking announcement call. The satellite and its integration determine whether that call confirms playback, and Home Assistant can return successfully if a target disappears before dispatch. **Playback uncertain** covers outcomes such as timeout, interruption, or a satellite becoming unavailable during the call. Broadcast makes one service attempt per admitted satellite. The next message still waits for an idle satellite.

Overview checks for externally queued work and changes to settings or satellites while visible. It refreshes faster during active delivery. Select **Refresh Overview** to check immediately, including when a Broadcast read fails. Refreshing does not send an announcement or clear the draft. If a read fails, the Broadcast card marks its information as stale and keeps checking. A settings change with an uncertain outcome shows the last confirmed values until Home Assistant can return the saved settings.

A delayed native Function Tool call first confirms scheduling. When it runs, Broadcast resolves its destinations and checks permissions before admitting it to the delivery queue.

The action and Function Tool require an explicit destination unless whole-home delivery is requested. Home Assistant access checks apply to target resolution. See [Home Assistant actions](../services.md) and [Native Function Tools](../functions/native-details.md).

### Destination permissions

When Home Assistant attaches an authenticated user, the user must be active and
have both read and control permission for every resolved destination. A denial
at admission rejects the send as a whole. Before submitting each queued delivery,
Broadcast checks the sender's active status and permissions for that satellite
again. A delivery refused at this stage is recorded in Overview and is never
retried. Unsigned Assist requests and trusted system actions
do not have a Home Assistant user whose entity permissions can be checked.
Destination eligibility, origin exclusion and the applicable EOAI policy still
apply. A [Voice Identity](voice-identity.md) assignment supplies no Broadcast
permissions.

### Retrying a send

The Broadcast composer retains the same attempted send after a temporary connection failure. Retrying its unchanged message and destinations returns the original queue admission instead of adding another announcement. A successful admission retires that attempt before history is refreshed. If your Home Assistant account changes before the result arrives, the retained draft keeps a new-send confirmation barrier: returning to the original account and refreshing devices cannot silently turn that already admitted message into a repeat. The composer keeps a visible reminder while an earlier send needs reconciliation or explicit new-send intent.

Each fresh send obtains a current server-issued retry window, even when the Broadcast page has been idle. Retry protection lasts up to ten minutes from that preparation and applies while the same Broadcast manager remains running. It is bounded to 512 admitted attempts across all users; reaching capacity refuses new protected sends while preserving existing retry receipts. The error confirms that the new send was not queued and gives the time until the earliest receipt expires. Other sends can consume that space, so this is a suggested wait rather than a reservation. Your message and destinations remain editable, and retrying an already admitted attempt still works at capacity.

Retry protection does not persist across Home Assistant restart or integration reload. The pending queue and recent delivery history are also held in memory and are cleared when the manager stops. An absent history entry after restart therefore does not prove that an announcement was never spoken. An old retry is rejected, rather than silently queued as a new announcement.

A changed message or destination, an expired retry window, or an uncertain admission requires confirmation before sending as a new announcement. Check recent delivery history first while it is available: the original announcement may already have played. Refreshing history alone does not renew an uncertain attempt. After restart, confirm with the intended recipients if repeating the announcement would be disruptive.

This protection concerns queue admission. Delivery status remains separate, and retry protection does not guarantee that a satellite spoke the announcement. Existing automation actions and model Function Tools retain their existing send semantics.

### Removal and reinstallation

The global Quiet Hours policy and both Broadcast settings are retained when the final EOAI integration entry is removed. Reinstalling EOAI loads these settings again. Disable each feature before removing EOAI if you do not want it to reactivate after reinstallation. Quiet Hours restoration records are also retained so unavailable controls can be restored when EOAI returns.
