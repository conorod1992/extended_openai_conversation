#!/usr/bin/env bash
set -euo pipefail
set -o pipefail

TEST_PATHS=(
  tests_real_ha/test_exact_action_timing_esphome.py
  tests_real_ha/test_quiet_hours_identity_shutdown.py
  tests/test_bounded_backup_serialization.py
  tests_real_ha/test_backup_processing_boundary.py
  tests_real_ha/test_service_receipt_compatibility.py
  tests_real_ha/test_receipt_resources_and_unordered_identity.py
  tests_real_ha/test_execution_result_lifecycle_contracts.py
  tests_real_ha/test_service_effect_identity.py
  tests_real_ha/test_prepared_effect_recovery.py
  tests_real_ha/test_quiet_hours_generation_recovery.py
  tests_real_ha/test_quiet_hours_scheduling.py
  tests_real_ha/test_archive_record_integrity.py
  tests_real_ha/test_conversation_runtime_lifecycle.py
  tests_real_ha/test_archive_private_activity.py
  tests_real_ha/test_acceptance_lifecycle.py
  tests_real_ha/test_action_failure_safety.py
  tests_real_ha/test_action_target_safety.py
  tests_real_ha/test_ai_task_composition_remediation.py
  tests_real_ha/test_conversation_contract_remediation.py
  tests_real_ha/test_ai_task_lifecycle.py
  tests_real_ha/test_ai_task_runtime.py
  tests_real_ha/test_ai_task_replay_lifecycle.py
  tests_real_ha/test_assist_origin_context.py
  tests_real_ha/test_assist_streaming_speech_processing.py
  tests_real_ha/test_assist_voice_identity_precedence.py
  tests_real_ha/test_browser_backend_acceptance.py
  tests_real_ha/test_config_entry_disable_enable.py
  tests_real_ha/test_config_flow.py
  tests_real_ha/test_config_flow_edges.py
  tests_real_ha/test_config_flow_lifecycle_contracts.py
  tests_real_ha/test_entry_point_contract_matrix.py
  tests_real_ha/test_effect_receipts.py
  tests_real_ha/test_entity_registry_customization.py
  tests_real_ha/test_entity_registry_disabled.py
  tests_real_ha/test_exposed_attribute_catalog_acceptance.py
  tests_real_ha/test_frontend_asset_registration.py
  tests_real_ha/test_ha_llm_tool_acceptance.py
  tests_real_ha/test_ha_runtime_mutation.py
  tests_real_ha/test_intercom_voice_acceptance.py
  tests_real_ha/test_management_backend_acceptance.py
  tests_real_ha/test_deleted_user_memory_edit.py
  tests_real_ha/test_native_indirect_mixed_exposure.py
  tests_real_ha/test_native_indirect_target_resolution.py
  tests_real_ha/test_native_multi_indirect_target_union.py
  tests_real_ha/test_native_automation_acceptance.py
  tests_real_ha/test_compatible_setup.py
  tests_real_ha/test_native_measurements.py
  tests_real_ha/test_native_recorder_acceptance.py
  tests_real_ha/test_native_registry_state_disagreement.py
  tests_real_ha/test_native_service_disappearance.py
  tests_real_ha/test_native_service_schema_rejection.py
  tests_real_ha/test_native_target_disappearance.py
  tests_real_ha/test_native_unavailable_target.py
  tests_real_ha/test_partial_platform_setup_retry.py
  tests_real_ha/test_persistent_memory_runtime_recovery.py
  tests_real_ha/test_provider_input_history.py
  tests_real_ha/test_provider_boundary_contracts.py
  tests_real_ha/test_request_rules_script_semantics.py
  tests_real_ha/test_runtime_reauthentication.py
  tests_real_ha/test_security_routing_boundaries.py
  tests_real_ha/test_state_transition_contracts.py
  tests_real_ha/test_template_shutdown_acceptance.py
  tests_real_ha/test_service_registry_acceptance.py
  tests_real_ha/test_script_function_variables.py
  tests_real_ha/test_persistence_lifecycle_remediation.py
  tests_real_ha/test_usage_period_statistics.py
  tests_real_ha/test_user_ownership_privacy.py
  tests_real_ha/test_privacy_ownership_remediation.py
  tests_real_ha/test_user_permission_acceptance.py
)

case "${EOAI_UPCOMING_PROFILE:-full}" in
  smoke)
    TEST_PATHS=(
      tests_real_ha/test_acceptance_lifecycle.py::test_real_ha_setup_loads_platforms_agent_and_runtime
      tests_real_ha/test_acceptance_lifecycle.py::test_real_ha_unload_reload_cleans_and_recreates_runtime
      tests_real_ha/test_acceptance_lifecycle.py::test_real_ha_public_conversation_api_can_complete_locally
      tests_real_ha/test_config_entry_disable_enable.py
      tests_real_ha/test_frontend_asset_registration.py
      tests_real_ha/test_ha_llm_tool_acceptance.py::test_real_ha_llm_tool_catalog_add_reload_and_dispatch
      tests_real_ha/test_native_recorder_acceptance.py::test_energy_filters_real_assist_read_and_guest_boundaries
    )
    ;;
  full)
    # Resolve ESPHome from the selected Core for the full lifecycle suite.
    ESPHOME_MANIFEST="$(python -c 'from pathlib import Path; import homeassistant; print(Path(homeassistant.__file__).parent / "components/esphome/manifest.json")')"
    python ci/install_ha_dependencies.py --manifest "$ESPHOME_MANIFEST"
    ;;
  *)
    echo "Unknown upcoming HA profile: $EOAI_UPCOMING_PROFILE" >&2
    exit 2
    ;;
esac

# Initialize HA's HTTP client alias before pytest autoloads plugins.
python ci/run_ha_dev_pytest.py --core-sha "${EXPECTED_HA_CORE_SHA:?}" "${TEST_PATHS[@]}"   -v   --asyncio-mode=auto   --timeout=60   --durations=30   --junitxml=real-ha-junit.xml   2>&1 | tee real-ha-pytest.log
