#!/usr/bin/env bash
set -euo pipefail

wire_tests=(
  tests/test_openai_sdk_wire.py
  tests/test_provider_output_classification.py tests/test_provider_output_budget.py tests/test_responses_stream_order.py
  tests/test_responses_history_coherence.py
  tests_stress/test_provider_real_connection_pool.py::test_explicit_prompt_cache_crosses_supported_sdk_wire
  tests/test_openai_sdk_malformed_wire.py tests/test_openai_sdk_error_matrix.py
  tests/test_openai_sdk_catalog_matrix.py tests/test_openai_sdk_multicall_wire.py
  tests/test_openai_sdk_ha_compatibility.py tests/test_openai_compat.py
)

if [[ -n "${EXPECTED_HA_CORE_SHA:-}" ]]; then
  python ci/run_ha_dev_pytest.py --core-sha "$EXPECTED_HA_CORE_SHA" -q "${wire_tests[@]}" \
    tests_real_ha/test_provider_wire_e2e.py tests_real_ha/test_ai_task_provider_wire.py \
    tests_real_ha/test_runtime_reauthentication.py tests_real_ha/test_usage_accounting_failure_recovery.py
else
  python -m pytest -q "${wire_tests[@]}"
fi
