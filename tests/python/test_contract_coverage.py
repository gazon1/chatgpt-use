"""What the suite decides of the contract, and who owns the rest (issue #12).

`docs/contract/contract.json` is the inventory of the public contract (issue
#13). Every part of it is either decided by a test in this tree, or owned by an
issue that has not landed yet. This file is that map, and the tests at the
bottom keep it honest: a new part of the contract fails the suite until
someone says who decides it, a decided part has to name a test that exists,
and an owned part has to name an issue the repository knows.

The map is the answer to the acceptance criterion "the pytest suite covers all
public contracts listed in the migration contract inventory": the suite covers
what it says it covers, and the rest is named, with its owner.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

import chatgpt_use
from chatgpt_use.domain.enums import DelegationMode
from chatgpt_use.domain.errors import Submitted
from chatgpt_use.domain.models import ReceiptState, valid_request_id
from chatgpt_use.domain.packets import DelegationPacket, DelegationVerdict

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
CONTRACT_PATH = ROOT / "docs" / "contract" / "contract.json"
PLAN_PATH = ROOT / "docs" / "migration-plan.md"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

#: The parts of the contract the Python suite decides today, and the tests
#: that decide them. Every entry names a test that has to exist: a `file.py`
#: and a `test_name`, the way pytest addresses a test. A key may be a node of
#: the contract tree: it covers every leaf below it.
COVERED: dict[str, tuple[str, ...]] = {
    "cli.about": ("test_cli_contract.py::test_root_about_is_the_contract_about",),
    "cli.commands": (
        "test_cli_contract.py::test_every_contract_command_exists",
        "test_cli_contract.py::test_the_cli_has_no_command_the_contract_lacks",
    ),
    "cli.name": ("test_contract_coverage.py::test_the_cli_and_the_package_are_the_contract_names",),
    "cli.version": ("test_cli_contract.py::test_version_matches_the_contract",),
    "contract_version": (
        "test_contract_coverage.py::test_the_contract_version_is_the_one_the_code_declares",
    ),
    "delegation.modes": (
        "test_contract_coverage.py::test_the_delegation_modes_are_the_contract_modes",
    ),
    "delegation.packet_fields": (
        "test_contract_coverage.py::test_the_packet_carries_exactly_the_contract_fields",
        "test_contract_envelopes.py::test_the_delegation_packet_fields_are_the_contract_fields",
        "test_property_domain.py::test_a_delegation_packet_survives_the_json_round_trip",
    ),
    "delegation.verdicts": (
        "test_contract_coverage.py::test_the_delegation_verdicts_are_the_contract_verdicts",
    ),
    "envelopes.ask_json": (
        "test_contract_envelopes.py::test_the_ask_envelopes_are_the_contract_envelopes",
    ),
    "envelopes.ask_output_schema": (
        "test_receipts_lifecycle.py::test_the_ask_output_schema_envelopes_are_the_contract_envelopes",
    ),
    "envelopes.cancel": (
        "test_receipts_lifecycle.py::test_the_cancel_envelopes_match_the_contract",
        "test_receipts_lifecycle.py::test_the_cancel_without_a_conversation_envelope_is_the_contract_envelope",
    ),
    "envelopes.resume": (
        "test_receipts_lifecycle.py::test_the_resume_envelopes_match_the_contract",
    ),
    "envelopes.status": (
        "test_receipts_lifecycle.py::test_the_status_shape_is_the_contract_shape",
    ),
    "errors.kinds": (
        "test_contract_envelopes.py::test_every_contract_error_kind_carries_its_status",
    ),
    "errors.submitted": (
        "test_contract_coverage.py::test_the_submitted_values_are_the_contract_values",
    ),
    "exit_codes.by_status": (
        "test_domain.py::test_exit_codes_are_the_contract_exit_codes",
        "test_property_domain.py::test_every_error_kind_is_a_status_and_an_exit_code",
    ),
    "exit_codes.reserved": (
        "test_cli_contract.py::test_a_usage_error_exits_with_the_reserved_code",
    ),
    "package.name": (
        "test_contract_coverage.py::test_the_cli_and_the_package_are_the_contract_names",
    ),
    "package.version": ("test_cli_contract.py::test_version_matches_the_contract",),
    "oauth": (
        "test_mcp_oauth.py::test_the_discovery_document_is_the_contract_document",
        "test_mcp_oauth.py::test_the_protected_resource_document_is_the_contract_document",
        "test_mcp_oauth.py::test_the_registration_is_the_contract_registration",
        "test_mcp_oauth.py::test_the_rfc7636_vector_completes_the_flow",
        "test_mcp_oauth.py::test_the_authorization_code_becomes_an_access_token",
        "test_mcp_oauth.py::test_a_replayed_code_is_refused",
        "test_mcp_oauth.py::test_the_wrong_verifier_is_refused",
        "test_mcp_oauth.py::test_the_wrong_password_is_refused",
        "test_mcp_oauth.py::test_the_refresh_token_issues_a_new_access_token",
        "test_oauth_refresh_rotation.py::test_a_refresh_token_cannot_be_spent_by_two_requests_at_once",
        "test_oauth_refresh_rotation.py::test_a_refresh_token_is_not_reissued_when_it_is_replayed",
        "test_oauth_client_limits.py::test_the_registry_holds_at_most_the_contract_limit",
        "test_oauth_client_limits.py::test_a_registration_over_the_limit_is_refused",
        "test_oauth_client_limits.py::test_an_unused_registration_expires",
        "test_oauth_client_limits.py::test_a_registration_that_is_used_is_kept",
        "test_mcp_oauth.py::test_the_client_registers",
        "test_mcp_oauth.py::test_the_authorization_form_is_served",
        "test_mcp_oauth.py::test_the_form_submission_redirects_with_a_code",
        "test_mcp_oauth.py::test_the_token_endpoint_issues_a_token",
        "test_mcp_oauth.py::test_the_mcp_route_wants_an_access_token",
        "test_mcp_oauth.py::test_the_shared_secret_is_not_a_bearer_in_oauth_mode",
        "test_mcp_oauth.py::test_the_token_query_is_not_a_bearer_in_oauth_mode",
        "test_mcp_oauth.py::test_the_issuer_is_the_address_the_operator_configured",
        "test_mcp_oauth.py::test_a_host_nobody_allowed_is_refused",
        "test_mcp_oauth.py::test_the_protected_resource_of_the_mcp_alias_is_served",
        "test_mcp_oauth.py::test_the_authorize_body_over_the_limit_is_refused",
        "test_mcp_oauth.py::test_the_authorize_body_over_the_limit_is_refused_without_a_content_length",
        "test_mcp_oauth.py::test_the_body_limit_does_not_change_the_ordinary_answers",
        "test_mcp_oauth.py::test_a_trusted_proxy_publishes_its_address_behind_a_real_server",
        "test_mcp_oauth.py::test_a_token_for_this_resource_is_accepted",
        "test_mcp_oauth.py::test_an_authorization_for_another_resource_is_refused",
        "test_mcp_oauth.py::test_a_token_for_another_resource_is_refused",
        "test_mcp_oauth.py::test_the_refresh_keeps_the_resource",
        "test_mcp_oauth.py::test_a_token_without_a_binding_is_refused",
        "test_mcp_oauth.py::test_the_lives_are_the_contract_lives",
        "test_mcp_oauth.py::test_an_expired_authorization_code_is_refused",
        "test_mcp_oauth.py::test_an_expired_access_token_is_refused",
        "test_mcp_oauth.py::test_an_expired_refresh_token_is_refused",
    ),
    "mcp.http_server": (
        "test_mcp_http_contract.py::test_the_handshake_answers_with_the_version_the_client_asked_for",
        "test_mcp_http_contract.py::test_the_handshake_falls_back_to_the_servers_own_version",
        "test_mcp_http_contract.py::test_the_handshake_reports_the_server_of_the_contract",
        "test_mcp_http_contract.py::test_the_tool_list_is_the_catalog_of_the_contract",
        "test_mcp_http_contract.py::test_a_tool_call_answers_with_the_result_of_the_contract",
        "test_mcp_http_contract.py::test_the_read_only_profile_refuses_a_mutating_tool",
        "test_mcp_http_contract.py::test_a_notification_is_answered_with_no_body",
        "test_mcp_http_contract.py::test_a_body_that_is_not_json_is_a_parse_error",
        "test_mcp_http_contract.py::test_an_unknown_method_is_a_method_not_found",
        "test_mcp_http_contract.py::test_a_request_without_a_method_is_an_invalid_params_error",
        "test_mcp_http_contract.py::test_an_unknown_path_is_a_not_found",
        "test_mcp_http_contract.py::test_the_root_alias_is_gone",
        "test_mcp_http_contract.py::test_bad_arguments_are_a_tool_error_and_not_a_protocol_error",
        "test_mcp_http_contract.py::test_a_request_without_a_token_is_refused",
        "test_mcp_http_contract.py::test_a_body_over_the_limit_is_refused",
        "test_mcp_remote.py::test_a_tool_result_is_the_mcp_result_of_the_contract",
        "test_mcp_remote.py::test_a_tool_error_is_the_mcp_error_of_the_contract",
        "test_mcp_remote.py::test_no_token_configured_accepts_everything",
        "test_mcp_remote.py::test_the_oauth_gate_refuses_an_unauthenticated_post",
        "test_mcp_remote.py::test_the_handshake_is_the_contract_handshake",
        "test_mcp_remote.py::test_an_optional_argument_the_caller_left_out_takes_its_default",
        "test_mcp_remote.py::test_an_explicit_null_optional_argument_is_a_tool_error",
        "test_mcp_remote.py::test_an_argument_of_the_wrong_type_is_a_tool_error",
        "test_mcp_remote.py::test_a_missing_required_argument_is_a_tool_error",
        "test_mcp_remote.py::test_an_unknown_tool_is_a_tool_error_without_the_structured_view",
        "test_mcp_remote.py::test_the_token_mode_refuses_a_post_without_reading_its_body",
        "test_mcp_remote.py::test_the_token_mode_refuses_a_wrong_bearer_without_reading_its_body",
        "test_mcp_remote.py::test_the_token_mode_refuses_a_wrong_query_token_without_reading_its_body",
        "test_mcp_remote.py::test_the_token_mode_lets_the_right_bearer_through",
        "test_mcp_remote.py::test_the_token_mode_lets_the_right_query_token_through",
        "test_mcp_remote.py::test_unauthorised_posts_do_not_take_the_body_slots",
        "test_mcp_remote.py::test_a_post_to_an_unknown_path_is_answered_without_reading_its_body",
        "test_mcp_remote.py::test_slow_posts_to_an_unknown_path_do_not_hold_the_mcp_route",
        "test_mcp_remote.py::test_the_oauth_mode_answers_an_unauthenticated_post_with_its_own_401",
        "test_mcp_remote.py::test_the_body_limit_and_the_call_cap_are_the_contract",
        "test_mcp_remote.py::test_an_over_limit_body_is_refused_while_it_streams",
        "test_mcp_remote.py::test_the_queue_of_waiting_requests_is_bounded",
        "test_remote_lifecycle.py::test_a_call_without_a_name_is_the_contract_error",
        "test_remote_lifecycle.py::test_only_the_published_url_is_served",
        "test_mcp_oauth.py::test_the_client_registers",
        "test_mcp_oauth.py::test_the_authorization_form_is_served",
        "test_mcp_oauth.py::test_the_token_endpoint_issues_a_token",
        "test_mcp_oauth.py::test_the_mcp_route_wants_an_access_token",
    ),
    "mcp.stdio_server": (
        "test_mcp_protocol.py::test_the_sdk_client_completes_the_handshake",
        "test_mcp_protocol.py::test_the_sdk_client_reads_the_tool_catalog",
        "test_mcp_protocol.py::test_the_sdk_client_calls_a_tool_and_gets_the_envelope",
        "test_mcp_protocol.py::test_the_sdk_client_sees_the_invalid_arguments_as_a_tool_error",
        "test_mcp_protocol.py::test_the_sdk_client_pings_the_server",
        "test_mcp_protocol.py::test_the_tool_catalog_is_the_catalog_of_the_contract",
        "test_mcp_protocol.py::test_the_protocol_versions_are_the_ones_the_contract_fixes",
        "test_mcp_protocol.py::test_the_handshake_is_the_handshake_of_the_contract",
        "test_mcp_protocol.py::test_the_handshake_falls_back_to_the_version_the_contract_fixes",
        "test_mcp_protocol.py::test_the_handshake_answers_with_the_version_the_client_asked_for",
        "test_mcp_protocol.py::test_a_ping_is_the_ping_of_the_contract",
        "test_mcp_protocol.py::test_a_tool_result_is_the_result_of_the_contract",
        "test_mcp_protocol.py::test_a_bad_argument_is_the_error_of_the_contract",
        "test_mcp_protocol.py::test_an_empty_prompt_is_rejected",
        "test_mcp_protocol.py::test_too_many_images_are_rejected",
        "test_mcp_protocol.py::test_a_timeout_below_the_minimum_is_rejected",
        "test_mcp_protocol.py::test_a_timeout_above_the_maximum_is_rejected",
        "test_mcp_protocol.py::test_a_missing_required_argument_is_rejected",
        "test_mcp_protocol.py::test_an_unknown_tool_is_rejected",
        "test_mcp_protocol.py::test_a_line_that_is_not_json_is_dropped",
        "test_mcp_protocol.py::test_a_notification_is_never_answered",
        "test_mcp_protocol.py::test_an_unknown_notification_is_not_answered",
        "test_mcp_protocol.py::test_an_unknown_method_is_a_method_not_found",
        "test_mcp_protocol.py::test_a_wrong_jsonrpc_version_is_not_answered",
        "test_mcp_protocol.py::test_a_cancelled_call_gets_no_response",
        "test_mcp_protocol.py::test_a_cancelled_call_does_not_stop_the_next_one",
        "test_mcp_protocol.py::test_a_call_with_a_progress_token_reports_the_progress",
        "test_mcp_protocol.py::test_a_call_without_a_progress_token_reports_no_progress",
        "test_mcp_protocol.py::test_a_progress_token_that_is_not_a_string_or_a_number_is_refused",
        "test_mcp_protocol.py::test_the_progress_interval_is_the_one_the_contract_fixes",
        "test_mcp_protocol.py::test_a_string_timeout_is_rejected",
        "test_mcp_protocol.py::test_the_runner_receives_the_validated_arguments",
        "test_mcp_protocol.py::test_the_runner_receives_every_argument_of_the_tool",
    ),
    "tools.bash_policy": (
        "test_tools.py::test_the_policy_lists_are_the_contract_lists",
        "test_tools.py::test_dangerous_patterns_are_blocked_in_every_gated_mode",
        "test_tools.py::test_dangerous_mode_gates_nothing",
        "test_tools.py::test_trusted_allows_the_network_but_safe_does_not",
        "test_tools.py::test_safe_blocks_substitution_and_the_network",
        "test_tools.py::test_the_secret_env_filter_keeps_the_markers_out",
        "test_tools.py::test_dangerous_mode_inherits_the_whole_environment",
    ),
    "tools.catalog": (
        "test_tools.py::test_the_catalog_is_the_contract_catalog",
        "test_tools.py::test_a_copied_spec_cannot_mutate_the_catalog",
    ),
    "tools.limits": (
        "test_tools.py::test_write_file_refuses_content_over_the_character_limit",
        "test_tools.py::test_write_file_accepts_multibyte_content_at_the_byte_limit",
        "test_tools.py::test_write_file_refuses_content_over_the_byte_limit",
    ),
    "tools.permission_modes": (
        "test_tools.py::test_dangerous_patterns_are_blocked_in_every_gated_mode",
        "test_tools.py::test_a_plain_command_passes_every_mode",
    ),
    "tools.profiles": (
        "test_tools.py::test_the_read_only_profile_is_the_contract_profile",
        "test_tools.py::test_the_full_profile_offers_every_tool",
        "test_tools.py::test_an_unknown_profile_is_refused",
    ),
    "tools.mcp_result": (
        "test_mcp_remote.py::test_a_tool_result_is_the_mcp_result_of_the_contract",
        "test_mcp_remote.py::test_a_tool_error_is_the_mcp_error_of_the_contract",
    ),
    "tools.result": (
        "test_tools.py::test_the_result_cap_and_its_note_are_the_contract",
        "test_tools.py::test_a_result_over_the_cap_is_truncated_with_the_note",
    ),
    "delegation.prompts": ("test_delegation.py::test_every_mode_prompt_is_the_contract_prompt",),
    "delegation.packet": ("test_delegation.py::test_the_sample_packet_is_the_contract_packet",),
    "delegation.rules": (
        "test_delegation.py::test_the_parser_tolerates_prose_around_a_fenced_block",
        "test_delegation.py::test_the_parser_reads_a_bare_balanced_object",
        "test_delegation.py::test_an_empty_goal_is_refused",
        "test_delegation.py::test_a_reply_without_a_packet_is_refused",
    ),
    "paths.auth": ("test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",),
    "paths.conversations": ("test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",),
    "paths.home": (
        "test_paths.py::test_the_home_directory_comes_from_the_environment",
        "test_paths.py::test_home_is_home_and_nothing_else",
    ),
    "paths.ledger": ("test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",),
    "paths.projects": ("test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",),
    "paths.receipts": (
        "test_paths.py::test_a_receipt_stays_inside_the_requests_directory",
        "test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",
    ),
    "paths.state_dir": ("test_paths.py::test_the_state_dir_follows_the_home_directory",),
    "paths.surface_lock": ("test_paths.py::test_the_surface_lock_follows_home_on_every_platform",),
    "paths.throttle": ("test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",),
    "paths.update_check_cache": (
        "test_paths.py::test_every_contract_path_is_the_path_the_tool_uses",
    ),
    "paths.cancel_marker": (
        "test_receipts_lifecycle.py::test_an_mcp_owner_is_asked_through_its_marker_not_signalled",
    ),
    "receipts.fields": (
        "test_contract_envelopes.py::test_the_receipt_is_the_contract_receipt",
        "test_property_domain.py::test_a_receipt_keeps_its_own_fields",
    ),
    "receipts.id_rules": (
        "test_domain.py::test_the_request_id_rules_are_the_contract_rules",
        "test_property_domain.py::test_only_the_contract_alphabet_is_accepted",
        "test_contract_coverage.py::test_the_request_id_length_is_the_contract_length",
    ),
    "receipts.may_send_rule": (
        "test_property_domain.py::test_only_a_proven_unsent_request_frees_its_id",
        "test_property_domain.py::test_a_submitted_request_is_never_resendable_again",
        "test_failure_corpus.py::test_an_ambiguous_submit_is_typed_and_never_resent",
    ),
    "receipts.states": (
        "test_domain.py::test_the_reported_states_are_the_contract_states",
        "test_property_domain.py::test_the_reported_state_is_always_a_contract_state",
    ),
    "receipts.submission_semantics": (
        "test_property_domain.py::test_a_submission_is_never_downgraded",
    ),
    "serve": (
        "test_http_protocol.py::test_the_models_route_answers_with_the_contract_body",
        "test_http_protocol.py::test_the_messages_route_answers_with_the_contract_message",
        "test_http_protocol.py::test_the_system_text_and_the_messages_become_one_prompt",
        "test_http_protocol.py::test_the_tools_are_advertised_in_the_prompt",
        "test_http_protocol.py::test_a_body_that_is_not_json_is_a_bad_request",
        "test_http_protocol.py::test_a_request_without_a_model_is_a_bad_request",
        "test_http_protocol.py::test_a_request_with_malformed_messages_is_a_bad_request",
        "test_http_protocol.py::test_a_message_without_a_role_is_a_bad_request",
        "test_http_protocol.py::test_a_message_with_a_content_that_is_not_text_is_a_bad_request",
        "test_http_protocol.py::test_an_unknown_field_is_ignored",
        "test_http_protocol.py::test_an_unknown_endpoint_is_a_not_found",
        "test_http_protocol.py::test_a_channel_failure_is_a_message_with_the_error_text",
        "test_http_protocol.py::test_a_tool_use_answer_is_a_tool_use_message",
        "test_http_protocol.py::test_the_sse_stream_has_the_events_of_the_contract_in_order",
        "test_http_protocol.py::test_a_coerced_field_is_a_bad_request",
        "test_http_protocol.py::test_a_model_that_is_not_a_string_is_a_bad_request",
        "test_http_protocol.py::test_a_message_with_content_blocks_is_accepted",
        "test_http_protocol.py::test_the_transcript_keeps_the_roles_of_the_messages",
        "test_http_protocol.py::test_a_tool_block_of_a_message_reaches_the_channel",
        "test_http_protocol.py::test_a_body_that_is_too_large_is_a_bad_request",
        "test_http_protocol.py::test_the_prompt_carries_the_whole_tool_protocol",
        "test_http_protocol.py::test_the_protocol_prompt_names_the_task_of_the_request",
        "test_http_protocol.py::test_every_field_the_contract_calls_ignored_is_ignored_rather_than_refused",
    ),
}

#: The parts that need a command that has not been ported yet, and the issue
#: that owns them.
#:
#: The protocol layers are the split of the acceptance criteria: the stdio MCP
#: server, the MCP HTTP server and the Anthropic-compatible endpoint are in
#: the tree and are decided by their protocol tests (`test_mcp_protocol.py`,
#: `test_mcp_http_contract.py`, `test_http_protocol.py`). What is behind
#: the protocol — the browser channel — is #15's business and is not part of
#: the wire the contract fixes.
PENDING = {
    "environment": "#15 — the runtime environment",
    "output": "#16 — the per-command output shapes",
}

#: The leaves that are prose about the contract, not behavior.
PROSE = {"note", "notes"}


def _leaves(node: object, prefix: str = "") -> list[str]:
    """Every leaf of the contract tree, as a dotted path."""
    if isinstance(node, dict):
        paths: list[str] = []
        for key, value in node.items():
            paths.extend(_leaves(value, f"{prefix}{key}."))
        return paths
    return [prefix.rstrip(".")]


def _nodes() -> set[str]:
    """Every node of the contract tree, as a dotted path."""
    nodes: set[str] = set()
    for leaf in _leaves(CONTRACT):
        parts = leaf.split(".")
        for index in range(1, len(parts) + 1):
            nodes.add(".".join(parts[:index]))
    return nodes


def _covers(key: str, leaf: str) -> bool:
    """Does `key` decide (or own) `leaf`?"""
    return leaf == key or leaf.startswith(f"{key}.")


def test_every_part_of_the_contract_is_decided_or_owned() -> None:
    for leaf in _leaves(CONTRACT):
        if leaf.rsplit(".", 1)[-1] in PROSE:
            continue
        decided = any(_covers(key, leaf) for key in COVERED)
        owned = any(_covers(key, leaf) for key in PENDING)
        assert decided or owned, f"{leaf} is neither decided by a test nor owned by an issue"


def test_the_map_does_not_contradict_itself() -> None:
    """A part cannot be decided by a test and owned by an issue at once."""
    for covered in COVERED:
        for pending in PENDING:
            assert not _covers(pending, covered), f"{covered} is also owned: {pending}"
            assert not _covers(covered, pending), f"{pending} is also decided: {covered}"


def test_the_map_names_nothing_the_contract_does_not_have() -> None:
    nodes = _nodes()
    for key in (*COVERED, *PENDING):
        assert key in nodes, key


def test_every_decided_part_points_to_a_test_that_exists(
    test_names: Callable[[Path], set[str]],
) -> None:
    """A decided part is only decided if the test it names is really there."""
    for key, node_ids in COVERED.items():
        assert node_ids, f"{key} names no test"
        for node_id in node_ids:
            file_name, _, test_name = node_id.partition("::")
            assert test_name, f"{key}: {node_id} names no test"
            path = TESTS / file_name
            assert path.is_file(), f"{key}: {file_name} does not exist"
            assert test_name in test_names(path), f"{key}: {node_id} does not exist"


def test_every_pending_part_names_the_issue_that_owns_it() -> None:
    """An owned part names an issue the repository knows."""
    known = {int(number) for number in re.findall(r"#(\d+)", PLAN_PATH.read_text(encoding="utf-8"))}
    for key, owner in PENDING.items():
        match = re.match(r"#(\d+)\b", owner)
        assert match is not None, f"{key} names no issue: {owner}"
        assert int(match.group(1)) in known, f"{key} names an issue the plan does not know: {owner}"


def test_the_cli_and_the_package_are_the_contract_names() -> None:
    assert CONTRACT["cli"]["name"] == CONTRACT["package"]["name"] == "chatgpt-use"


def test_the_contract_version_is_the_one_the_code_declares() -> None:
    """The JSON inventory and the code must bump together.

    This used to read `src/contract.rs`, because the Rust tree generated the
    JSON. The Rust tree is gone, so the constant lives in the shipped package
    and the coupling is the import rather than a regex over another language.
    """
    assert CONTRACT["contract_version"] == chatgpt_use.CONTRACT_VERSION


def test_the_delegation_modes_are_the_contract_modes() -> None:
    assert [mode.value for mode in DelegationMode] == CONTRACT["delegation"]["modes"]


def test_the_delegation_verdicts_are_the_contract_verdicts() -> None:
    assert [verdict.value for verdict in DelegationVerdict] == CONTRACT["delegation"]["verdicts"]


def test_the_packet_carries_exactly_the_contract_fields() -> None:
    assert set(DelegationPacket.model_fields) == set(CONTRACT["delegation"]["packet_fields"])


def test_the_submitted_values_are_the_contract_values() -> None:
    assert [submitted.value for submitted in Submitted] == CONTRACT["errors"]["submitted"]


def test_the_receipt_states_are_the_contract_states() -> None:
    """The receipt states the contract names are the ones the domain knows."""
    contract_states = {entry["receipt_state"] for entry in CONTRACT["receipts"]["states"]}
    assert {state.value for state in ReceiptState} == contract_states


def test_the_request_id_length_is_the_contract_length() -> None:
    rules = CONTRACT["receipts"]["id_rules"]
    assert valid_request_id("a" * rules["max_length"])
    assert not valid_request_id("a" * (rules["max_length"] + 1))
    assert not valid_request_id(rules["must_not_start_with"] + "a")
