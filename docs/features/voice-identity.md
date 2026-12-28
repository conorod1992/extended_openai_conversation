# Voice Identity and data scope

Configure voice ownership from **Extended OpenAI → Assistant → Voice & identity**.

Voice Identity controls whose retained data a voice request is allowed to use. It is most useful when one Home Assistant installation has multiple users or several Assist satellites, especially when some devices are personal and others are shared.

It is separate from conversation continuity: identity answers **whose data may this request use?**, while continuity answers **which recent conversation should this request continue?**

An authenticated Home Assistant user attached to the request takes precedence. The voice policies apply when the request has no authenticated user. A device assignment applies to anyone speaking through that device.

The separate [Repeat last response](local-handling.md#repeat-last-response) setting lets anyone at the same satellite replay a recent conversation answer for two minutes, even with **Don’t use saved personal data** selected. Turn off replay under **Capabilities → Home Assistant & local handling** if that is unsuitable for a shared room.

## How a voice source is identified

Before sharing a speaker, choose **Review repeat setting** to check whether another person can replay answers. To check the identity used for automatic recall, open [Why did it remember this?](persistent-memory.md#why-did-it-remember-this) on a saved item.

Extended OpenAI uses the Home Assistant device ID when available. If Assist only supplies a registered satellite, Extended OpenAI looks up its device ID. When there is no saved assignment for that device ID, a saved satellite assignment can still apply. If neither supplies a usable assignment, Extended OpenAI uses the configured fallback for an unassigned source.

## Voice scope policies

The Voice & identity page lets you configure:

- Under **Unidentified voice requests**, **Use saved data from** selects the retained-data scope when Home Assistant provides no authenticated user. The default is **Don’t use saved personal data**, which uses no retained data. The default device fallback is the same.
- **Unassigned-device fallback** applies when device assignment is enabled and there is no usable assignment for the request.
- **Default voice user** selects the Home Assistant user whose saved data is eligible when the policy uses a default user.
- **Voice device assignments** assigns a source device to a Home Assistant user, shared household data, or no retained data.

A device mapped to a user can use that user's eligible personal memories, temporary context and retained conversation scope according to the agent's other settings. Shared-household and no-personal-data scopes keep personal information from being attached merely because a request came from a voice device.

An explicit no-retained-data assignment takes precedence over the unassigned-device fallback. The request runs without saved memories or conversations and saves no new ones. The fallback applies to a missing assignment or an owner Home Assistant confirms is unavailable. If Home Assistant cannot complete the configured-user lookup, the request continues without retained data. A saved legacy fallback of **Device mapping** also continues to use no retained data.

## Shared devices

For shared devices, use shared household data or no retained data. If a device is assigned to a person, anyone speaking through it can use that person's eligible retained data.

Management asks for confirmation before saving a change that lets affected voice requests use personal retained data from a new owner. Removing a restrictive assignment can trigger this confirmation when the fallback uses a default voice user.

## New, renamed, or replaced satellites

If the satellite registration changes while a voice request without a signed-in user is waiting, Extended OpenAI checks it before selecting saved data and again before using the conversation. If the registration no longer matches, the assistant asks you to try again.

After changing voice hardware or Home Assistant device registrations, review **Voice device assignments** and the **Unassigned-device fallback**. A saved assignment can stop matching its source and send requests through the fallback.

When Home Assistant links a legacy Assist satellite assignment to a device, **Convert to device assignment** lets you explicitly save it under the device ID. If both assignments exist, the device assignment takes precedence. Review both assignments together before removing it, since the satellite assignment may otherwise become active.

## Repair saved Voice Identity settings

A damaged policy or assignment can leave unidentified requests without retained
data. In **Assistant → Voice & identity**, replace an **Invalid saved policy**
with a valid choice. When shown, **Clear invalid saved default user** and
**Clear invalid saved assignments** stage removal of malformed saved values.
Review **Behaviour with these settings** and any remaining assignment rows,
then save and confirm any new personal-data access. If an assigned account is
unavailable, select an eligible user, shared data or no retained data.

## Relationship to archive and continuity

The resolved voice scope is also used when Extended OpenAI decides where eligible retained conversations belong. Device-to-user mappings therefore affect more than memory retrieval: they help keep personal archive/continuity data associated with the intended user or shared scope.

Changing an assignment does not merge historical user data or make Guest conversations part of an owner's archive.

## Relationship to Home Assistant permissions

Voice Identity chooses retained-data ownership, not the authority to perform actions. Mapping a device to a user does not authenticate the speaker as that user or borrow that user's Home Assistant permissions. Entity actions remain subject to the actual Home Assistant request context and any stricter Extended OpenAI policy such as Guest Mode.

See [Home Assistant access and permissions](home-assistant-access.md) for the authorization layers.
