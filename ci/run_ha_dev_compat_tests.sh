#!/usr/bin/env bash
set -euo pipefail

TEST_PATHS=(
  tests/test_audit_provider_replay_history.py
  tests/test_responses_history_coherence.py
  tests/test_support_report.py
  tests_real_ha/test_management_backend_acceptance.py::test_support_preview_requires_admin_and_explicit_capture_opt_in
  tests_real_ha/test_provider_wire_e2e.py::test_interrupted_response_next_request
  tests_real_ha/test_provider_wire_e2e.py::test_completed_error_never_publishes_output
  tests_real_ha/test_fixture_store_isolation.py::test_immediate_eoai_saves_reach_disk
  tests_real_ha/test_fixture_store_isolation.py::test_failed_edit_never_piggybacks_on_unrelated_save
  tests_real_ha/test_fixture_store_isolation.py::test_checkpoint_cannot_hide_the_result_of_an_explicit_save
  tests_real_ha/test_quiet_hours_acceptance.py::test_active_limit_change_respects_the_same_manual_volume
  tests_real_ha/test_native_automation_acceptance.py::test_native_add_automation_validates_reloads_and_triggers_once
  tests_real_ha/test_native_automation_acceptance.py::test_failed_native_automation_reload_restores_original_bytes
  tests_real_ha/test_native_automation_acceptance.py::test_native_editor_preserves_legacy_keys_and_initially_disabled_state
  tests_real_ha/test_config_flow.py::test_ai_task_native_forms_protect_overlapping_edits
  tests_real_ha/test_compatible_setup.py
  tests_real_ha/test_native_measurements.py
  tests_real_ha/test_historical_state_compatibility.py
  tests_real_ha/test_service_receipt_compatibility.py
  tests_real_ha/test_service_target_exclusions.py
  tests_real_ha/test_target_registry_mutation_race.py
  tests_real_ha/test_targeted_history_and_prompt.py::test_missing_translations_preserve_raw_state_and_units
  tests_real_ha/test_evaluation_and_lookups.py
  tests_real_ha/test_optional_dependencies.py
  tests_real_ha/test_followup_audit_contracts.py::test_guest_permissions_follow_real_child_device_area
  tests_real_ha/test_native_recorder_acceptance.py::test_energy_filters_real_assist_read_and_guest_boundaries
  tests_real_ha/test_provider_boundary_contracts.py::test_replay_rejection_leaves_next_turn_provider_history_complete
  tests/test_conversation_archive.py
  tests/test_memory.py
  tests/test_knowledge.py
  tests/test_function_groups.py
  tests/test_request_rules_runtime.py
  tests/test_ai_task.py
  tests/test_ai_task_migration.py
  tests/test_ai_task_model_options.py
  tests/test_ai_task_optional_compositions.py
  tests/test_ai_task_privacy.py
  tests/test_ai_task_web_search.py
  tests/test_legacy_web_transport_adapters.py
  tests/test_archive_privacy_calendar.py
  tests/test_backend_failure_context.py
  tests/test_broadcast_permissions.py
  tests/test_config_flow_coverage.py
  tests/test_configuration_lifecycle_hardening.py
  tests/test_conversation_entry_ownership.py
  tests/test_conversation_orchestration.py
  tests/test_conversation_lifecycle.py
  tests/test_conversation_runtime_coverage.py
  tests/test_conversation_security_boundaries.py
  tests/test_energy_filtering.py
  tests/test_entity_attachments.py
  tests/test_entity_content_conversion.py
  tests/test_entity_response_serialization.py
  tests/test_entity_schema_helpers.py
  tests/test_exposed_attributes.py
  tests/test_exposed_entities.py
  tests/test_exposed_entity_attributes.py
  tests/test_function_union_fidelity.py
  tests/test_skill_file_template_fidelity.py
  tests/test_frontend_asset_registration.py
  tests/test_ha_actions.py
  tests/test_ha_actions_coverage.py
  tests/test_ha_llm_management.py
  tests/test_ha_llm_tools.py
  tests/test_ha_llm_tools_coverage.py
  tests/test_ha_permissions.py
  tests/test_ha_tool_result_compat.py
  tests/test_identity.py
  tests/test_intercom.py
  tests/test_intercom_runtime_contracts.py
  tests/test_memory_conservative_duplicates.py
  tests/test_native_action_execution_bounds.py
  tests/test_native_function_execution_budget.py
  tests/test_native_function_schema_contracts.py
  tests/test_process_service.py
  tests/test_reauthentication.py
  tests/test_scope_resolution.py
  tests/test_service_handlers.py
  tests/test_setup_cleanup_ownership.py
  tests/test_voice_identity_runtime.py
)

# Use fixtures from the installed dev runtime, rather than autoloading the
# stable-release plugin (whose private HA imports may no longer exist).
CORE_SHA="${EXPECTED_HA_CORE_SHA:-}"
if [[ -s /opt/eoai-ci/ha-core-sha ]]; then
  CORE_SHA="$(cat /opt/eoai-ci/ha-core-sha)"
fi
export EXPECTED_HA_CORE_SHA="$CORE_SHA"
python ci/run_ha_dev_pytest.py --core-sha "${CORE_SHA:?}" "${TEST_PATHS[@]}" \
  -p ci.pytest_ha_compatibility -v --asyncio-mode=auto --timeout=30
