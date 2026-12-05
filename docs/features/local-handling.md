# Local handling

Extended OpenAI can try Home Assistant's built-in command handling after Request Rules and before sending a request to Function Tools or the model. The independently enabled [Broadcast shortcut](broadcast.md#built-in-voice-command) runs between Request Rules and general local handling. Configure it under **Extended OpenAI → Capabilities → Home Assistant & local handling** for the selected agent.

When enabled, a matching built-in command is handled locally. Requests that do not match, or command types you exclude, continue to Function Tools and AI. The command-type list is supplied by Home Assistant and may vary with the installed intents.

EOAI always excludes `HassBroadcast` from generic delegation. The simple `Broadcast {message}` command has its own global Overview switch. A saved legacy `HassBroadcast` exclusion also suppresses that shortcut for its agent; it is retained as an unavailable choice until explicitly removed. Turning general local handling off does not turn the independent Broadcast shortcut off.

## Use EOAI for delayed actions

Enable **Use EOAI for delayed actions** to route commands such as “turn off the lights in 20 minutes” to a delay-capable Function Tool. This preference also applies to the native HA timer tool exposed to the model while EOAI local handling is off. It does not block ordinary Home Assistant timers such as “set a 20-minute timer.” If the request reaches the model without being handled locally, the model needs an available native Home Assistant timer tool. To review or cancel EOAI jobs, open **Capabilities → Scheduled Actions**. See [Delayed Function Tools](delayed-function-tools.md#choose-how-delayed-commands-are-routed).

Once a Function Tool returns a saved action ID, the assistant can confirm scheduling even if its remaining tool budget is exhausted. An unavailable scheduling tool affects requests that still need to be scheduled.

## Home Assistant pipeline setting

Home Assistant's own **Prefer local handling** option runs before a request reaches Extended OpenAI. If it handles a command first, Extended OpenAI cannot apply Request Rules or choose that command for a Function Tool. The management UI reports pipeline conflicts where available. Adjust the pipeline setting if you want Extended OpenAI to control the order.

Extended OpenAI local handling applies only after the request reaches the integration. It does not change Home Assistant's native pipeline behavior.
