# Exposed entity attributes

Extended OpenAI can include selected Home Assistant state attributes alongside the normal exposed-device context. This is useful when an entity's main state is not enough for the model, such as a light's brightness or colour temperature.

## Exposure remains controlled by Home Assistant

This feature does **not** expose entities.

Home Assistant's Assist exposure settings remain the source of truth. Extended OpenAI first gets the entities currently exposed to Assist and allowed for the active Home Assistant caller, then adds configured attributes only to entities already in that result.

A saved attribute preference therefore cannot make a hidden entity visible. If an entity is no longer exposed, the preference becomes inactive. If the same entity is exposed again later, its saved preference can become active again.

## Stable entity identity

Durable preferences are stored against Home Assistant **entity-registry entry IDs**, not entity IDs such as `light.kitchen`.

This means:

- renaming an entity ID does not lose its selected attributes;
- deleting an entity makes its old preference inert;
- creating a different entity later with the deleted entity's old entity ID does not inherit the old preference;
- entities without a stable entity-registry entry can still appear in normal exposed-device context, but their attributes cannot be selected durably.

The saved agent configuration contains only the stable registry reference and selected attribute names. It never stores a copied attribute value.

## Live values

Selected values are resolved from Home Assistant when the effective prompt is rendered. Preview uses the same effective rendering path, so Preview shows current values and includes their rendered characters in its request-footprint count.

If a selected attribute temporarily disappears from an entity's state, Extended OpenAI simply omits that value for the request. The selection is retained and can become active again if Home Assistant reports the attribute later.

To keep prompt growth bounded:

- one serialized attribute value is limited to 4,096 characters;
- the combined selected-attribute payload is conservatively limited to 32,768 serialized characters per rendered request.

A single value over its limit is represented by a short omission marker. Additional values that would exceed the combined request limit are omitted from that render; the saved preference is unchanged.

## Configure attributes

Open the agent's **Prompt & context** settings and find **Additional entity attributes** below **Include exposed entity context**.

The selector is built from entities currently exposed to Assist and the attribute names currently present in their Home Assistant states. Previously selected attributes that are temporarily missing remain visible as selected but unavailable.

Saved preferences for entities that are not currently exposed are shown separately. You can keep them for a future re-exposure or remove them explicitly.

The preferences are part of the normal agent configuration, so saving, duplicating, and private backup and restore carry them with the rest of the agent settings.

## Prompt representation

The built-in prompt keeps the raw Home Assistant state and adds a distinct display label when Home Assistant provides one in its configured language. A motion binary sensor may show `on (Detected)` and a lock-class binary sensor may show `on (Unlocked)`. A `lock.*` entity uses the translation for its own domain. Missing labels leave the raw value visible. `unknown` and `unavailable` appear as reported.

Numeric states include the reported unit when available, such as `70.2 °F`. The reading keeps its original digits. When you select `unit_of_measurement` explicitly, the unit appears once in the `attributes` column. **Include exposed entity context** controls whether the automatic device context is sent.

When selected values are available, the built-in representation adds a compact `attributes` column containing JSON for configured entities.

Custom prompt and exposed-device templates receive raw states in `exposed_entities`. An entity has an `attributes` mapping when one or more selected values are currently available for that request.

```jinja
{% for entity in exposed_entities %}
  {{ entity.entity_id }}: {{ entity.attributes | default({}) }}
{% endfor %}
```

The provided `exposed_entities` variable respects Assist exposure, caller permissions and the active Guest policy. **Administrator-authored custom templates are trusted configuration**, however: they can also use Home Assistant template helpers such as `states(...)` to read state outside that filtered variable. Review prompt and exposed-device templates before enabling them for Guest conversations; see [Guest Mode](guest-mode.md).
