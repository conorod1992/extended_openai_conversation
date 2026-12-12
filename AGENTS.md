# Documentation and user-facing claims

Apply this guidance to documentation, setup and recovery messages, help text,
confirmation dialogs, translations and release notes.

- Describe the behaviour a user can observe in the version being documented.
  Trace claims about privacy, permissions, execution, retention, deletion,
  persistence, backups and recovery to the code that actually handles the
  operation. Add regression tests for consequential promises where practical.
  Record useful evidence in the change or its tests.
- Distinguish what EOAI controls from what Home Assistant, HACS, the provider
  and other systems control. Say what a check establishes and what remains
  unverified. For example, listing models does not establish access to a
  particular deployment.
- Keep claims as narrow as the evidence. Check failure, interruption and
  delayed completion before using absolute terms such as “always”, “never”
  or “permanently”. Do not infer a rollback from a failed acknowledgement.
- Omit unsupported claims. If uncertainty affects whether someone should
  proceed, explain it **before** the decision and give a useful next step.
  Review existing wording when a change alters a previously documented
  behaviour.
