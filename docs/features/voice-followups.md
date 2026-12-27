# Voice follow-ups

Voice follow-ups control whether a compatible Home Assistant voice client listens for another utterance immediately after the assistant answers.

Configure **Listen for a follow-up** under **Extended OpenAI → Assistant → Spoken response** for the selected conversation agent. It is the agent's continue-conversation policy.

This setting only controls responses handled by ExtendedOpenAI. Home Assistant sentence triggers and native local handling may intercept a request before ExtendedOpenAI is invoked; their follow-up behavior remains controlled by Home Assistant.

Always also applies to successful local intents and consumed Request Rules inside ExtendedOpenAI. Failed local handling does not request follow-up listening. These local responses keep listening disabled in HA Default and Conditional modes; Conditional requires an actual model continuation decision.

The recognised Home Assistant `HassNevermind` intent is a deliberate exception: it ends immediate listening even in Always mode. Its original response and normal local completion and conversation continuity are preserved. Other successful silent intents and consumed Request Rules retain their usual follow-up behavior.

## Modes

### HA Default

Preserves Home Assistant's normal behavior.

This is the safest starting point if you want the integration to behave like another Home Assistant conversation agent without changing follow-up behavior.

### Always

Requests another utterance after a successful response. A recognised `HassNevermind` command ends listening.

This can create a more conversational experience, but it also means the satellite will keep listening even after responses that clearly complete the interaction.

### Conditional

Lets the model decide whether its response expects an immediate reply.

Normally the model supplies the continuation decision with its existing response. If the model finishes without the required decision, EOAI can make one additional finalization request with only the follow-up finalizer available. If the decision is still missing, follow-up listening remains disabled. This allows questions or requests for clarification to continue naturally while completed commands can end without reopening the microphone.

## Client support

The voice client must support Home Assistant's `continue_conversation` signal.

Current ESPHome Assist satellites support this behavior. Older or custom voice clients may ignore the signal even when the conversation agent requests a follow-up.

## Which mode should I choose?

Use **HA Default** when you want the least surprising behavior.

Use **Always** when you want successfully handled requests to stay open for another utterance. You can still say a recognised Nevermind command to end listening.

Use **Conditional** when you want the assistant to behave conversationally without reopening the microphone after every completed request.

## Troubleshooting

If follow-ups do not occur:

1. confirm the conversation agent's Listen for a follow-up setting
2. confirm the voice client supports `continue_conversation`
3. test with a response that clearly asks the user a question
4. compare behavior with **Always** mode to separate model-decision issues from client support issues
