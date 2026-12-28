# Local handling

To try built-in Home Assistant commands before asking the model, select an assistant and open **Extended OpenAI → Capabilities → Home Assistant & local handling**. Turn on **Use Extended OpenAI local handling**. Under **Command types sent to AI**, select any commands that should skip this step.

Request Rules run first. The separate [Broadcast shortcut](broadcast.md#built-in-voice-command) can run before general local handling. Its switches are in **Overview → Broadcast**.

When enabled, a matching built-in command is handled locally. Requests that do not match, or command types you exclude, continue to Function Tools and AI. The command-type list is supplied by Home Assistant and may vary with the installed intents.

EOAI always excludes `HassBroadcast` from generic delegation. The simple `Broadcast {message}` command has its own global Overview switch. A saved legacy `HassBroadcast` exclusion also suppresses that shortcut for its agent; it is retained as an unavailable choice until explicitly removed. Turning general local handling off does not turn the independent Broadcast shortcut off.

## Repeat last response

On a [read-only assistant](read-only-assistant.md), EOAI skips its own general local handling and blocks the Broadcast shortcut. The repeat setting can still replay an eligible answer. Commands may reach your provider, and Home Assistant’s own pipeline settings still apply.

**Repeat last response** is on by default for each assistant under **Capabilities → Home Assistant & local handling**. It works independently of general local handling. A matching Request Rule takes priority.

Say “repeat that”, “say that again” or “what did you just say?” at the same Assist satellite within two minutes. EOAI returns the last eligible conversation answer as text for speech. A local replay skips the model and does not run the original actions or extend the two minutes. If no eligible answer is available, the request follows normal routing and may reach the model.

- Anyone at that satellite can hear the answer. EOAI does not identify the speaker. Turn this setting off if repeating an answer aloud could be a problem.
- EOAI keeps one answer in memory per assistant and registered satellite, starting when it prepares the final speech. It cannot verify that the speaker played the audio. The replay cache is cleared on assistant unload. Normal conversation history, archiving and debugging settings still apply.
- This applies to unsigned Assist satellite conversations. Signed-in requests, the direct `process` action, Guest Mode and received announcements or broadcasts do not use this cache. EOAI skips replay when the current archive session is private.
- The built-in repeat phrases are in English. A request to change, translate or repeat an action follows normal routing.

<a id="use-eoai-for-delayed-actions"></a>

## Send delayed actions to Function Tools

Enable **Send delayed actions to Function Tools** to route commands such as “turn off the lights in 20 minutes” to a delay-capable Function Tool. This preference also applies to the native HA timer tool exposed to the model while EOAI local handling is off. It does not block ordinary Home Assistant timers such as “set a 20-minute timer.” If the request reaches the model without being handled locally, the model needs an available native Home Assistant timer tool. To review or cancel EOAI jobs, open **Capabilities → Scheduled Actions**. See [Delayed Function Tools](delayed-function-tools.md#choose-how-delayed-commands-are-routed).

Once a Function Tool returns a saved action ID, the assistant can confirm scheduling even if its remaining tool budget is exhausted. An unavailable scheduling tool affects requests that still need to be scheduled.

## Home Assistant pipeline setting

Home Assistant's own **Prefer handling commands locally** option runs before a request reaches Extended OpenAI. If it handles a command first, Extended OpenAI cannot apply Request Rules or choose that command for a Function Tool. The management UI reports pipeline conflicts where available. Adjust the pipeline setting if you want Extended OpenAI to control the order.

Extended OpenAI local handling applies only after the request reaches the integration. It does not change Home Assistant's native pipeline behavior.
