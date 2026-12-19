# NOVA V2 — Sprint 2 chaos campaign evidence

Date: 2026-12-19. Scope: disposable PostgreSQL 16 / pgvector, simulated external services, seven test modules.

- Product baseline: `c06b3e8c4fbe0916c33103f207e3221ab38f0b92`.
- Tested temporary branch: `chaos/nova-v2-sprint2`, commit `de7cea8eec7b6abd9f3b7f7c41b342a521bcb739`.
- Run: https://github.com/larzekao9/Agente/actions/runs/50529865278
- Job: 155913775275; artifact: 17327095404 (14-day retention).
- Result: 53 passed, zero failed/skipped; 17.41 seconds. All seven modules executed.
- Earlier runs: 50529347274 (42/53), 50529640522 (52/53). Test double checkpoint persistence and durable worker recovery assertions corrected; no product code changes.
- This record preserves selected original job-log lines, not the original ZIP or full logs. Proxies and synthetic credentials are not OS-level network isolation. RLS, physical media deletion, dependency risks and semantic benchmark remain open. No production approval or issue closure implied.

## Original job log excerpts

```text
2026-12-19T19:29:01.9206457Z tests/test_inbox_chaos.py::test_duplicate_webhook_five_times_stores_one_message PASSED [  1%]
2026-12-19T19:29:02.1965664Z tests/test_inbox_chaos.py::test_crash_after_200_is_recovered_by_worker PASSED [  3%]
2026-12-19T19:29:02.3589606Z tests/test_inbox_chaos.py::test_worker_dies_after_claim_lease_expires PASSED [  5%]
2026-12-19T19:29:08.0596619Z tests/test_inbox_chaos.py::test_hung_turn_is_cut_and_scheduled_for_retry PASSED [  7%]
2026-12-19T19:29:08.7504308Z tests/test_inbox_chaos.py::test_two_workers_same_conversation_single_turn PASSED [  9%]
2026-12-19T19:29:09.0274062Z tests/test_inbox_chaos.py::test_transient_error_retries_with_backoff[arm] PASSED [ 11%]
2026-12-19T19:29:09.3062266Z tests/test_inbox_chaos.py::test_transient_error_retries_with_backoff[modelo] PASSED [ 13%]
2026-12-19T19:29:09.7803279Z tests/test_inbox_chaos.py::test_permanent_failure_alerts_and_hands_off_only_with_destination PASSED [ 15%]
2026-12-19T19:29:10.0921395Z tests/test_inbox_chaos.py::test_messages_during_turn_keep_order PASSED   [ 16%]
2026-12-19T19:29:10.1826975Z tests/test_inbox_chaos.py::test_handoff_conversation_does_not_call_agent PASSED [ 18%]
2026-12-19T19:29:10.4704260Z tests/test_inbox_chaos.py::test_send_failure_blocks_later_messages PASSED [ 20%]
2026-12-19T19:29:10.7539955Z tests/test_inbox_chaos.py::test_crash_mid_send_marks_unknown_without_resend PASSED [ 22%]
2026-12-19T19:29:11.1189549Z tests/test_inbox_chaos.py::test_restart_worker_processes_pending PASSED  [ 24%]
2026-12-19T19:29:11.2566099Z tests/test_inbox_chaos.py::test_checkpoint_rolls_back_with_failed_turn PASSED [ 26%]
2026-12-19T19:29:11.4785934Z tests/test_inbox_chaos.py::test_arm_write_then_crash_retry_reuses_idempotency_key PASSED [ 28%]
2026-12-19T19:29:11.8090129Z tests/test_handoff_chaos.py::test_inbound_messages_do_not_restart_the_clock PASSED [ 30%]
2026-12-19T19:29:11.9337555Z tests/test_handoff_chaos.py::test_taken_handoff_keeps_nova_silent_after_the_deadline PASSED [ 32%]
2026-12-19T19:29:12.3163554Z tests/test_handoff_chaos.py::test_two_operators_taking_at_once_only_one_wins PASSED [ 33%]
2026-12-19T19:29:12.7051529Z tests/test_handoff_chaos.py::test_take_then_expiry_race_keeps_the_take PASSED [ 35%]
2026-12-19T19:29:13.0971262Z tests/test_handoff_chaos.py::test_expiry_then_take_race_is_one_transition_each PASSED [ 37%]
2026-12-19T19:29:13.3555724Z tests/test_handoff_chaos.py::test_untaken_handoff_reopens_after_fifteen_minutes PASSED [ 39%]
2026-12-19T19:29:13.4721630Z tests/test_handoff_chaos.py::test_operator_returns_the_conversation_with_audit PASSED [ 41%]
2026-12-19T19:29:13.6004162Z tests/test_handoff_chaos.py::test_failure_between_state_and_event_leaves_nothing_half_done PASSED [ 43%]
2026-12-19T19:29:13.9469431Z tests/test_handoff_chaos.py::test_permanent_failure_with_destination_hands_off_and_notifies PASSED [ 45%]
2026-12-19T19:29:14.0947917Z tests/test_checkpoint_stage.py::test_checkpoint_stage_isolated_and_rollback PASSED [ 47%]
2026-12-19T19:29:14.1872580Z tests/test_checkpoint_stage.py::test_stage_write_guard_rejects_unregistered_thread PASSED [ 49%]
2026-12-19T19:29:14.2992538Z tests/test_checkpoint_stage.py::test_stage_roundtrip_subgraphs_blobs_writes_and_history PASSED [ 50%]
2026-12-19T19:29:14.3888374Z tests/test_checkpoint_stage.py::test_discard_and_concurrent_writer_cannot_resurrect_or_deadlock PASSED [ 52%]
2026-12-19T19:29:14.5220424Z tests/test_checkpoint_stage.py::test_concurrent_cleanup_abandoned_preserves_active_and_isolates_tenant PASSED [ 54%]
2026-12-19T19:29:14.6259096Z tests/test_checkpoint_stage.py::test_write_fence_rejects_non_hex_stage_and_wrong_tenant_discard PASSED [ 56%]
2026-12-19T19:29:14.7099970Z tests/test_checkpoint_stage.py::test_checkpoint_stage_rejects_an_obsolete_privacy_version PASSED [ 58%]
2026-12-19T19:29:14.8215286Z tests/test_checkpoint_stage.py::test_privacy_erase_and_abandoned_cleanup_do_not_deadlock PASSED [ 60%]
2026-12-19T19:29:14.9456848Z tests/test_checkpoint_stage.py::test_erase_customer_checkpoints_and_concurrent_fence_install PASSED [ 62%]
2026-12-19T19:29:15.0696446Z tests/test_privacy_fence.py::test_old_index_and_search_are_rejected_after_forget_during_embedding PASSED [ 64%]
2026-12-19T19:29:15.1491711Z tests/test_privacy_fence.py::test_forget_serializes_with_vector_insertion PASSED [ 66%]
2026-12-19T19:29:15.2400572Z tests/test_privacy_fence.py::test_simultaneous_forgets_use_privacy_then_sorted_conversation_locks PASSED [ 67%]
2026-12-19T19:29:15.4039617Z tests/test_privacy_fence.py::test_rollback_tenant_isolation_and_legitimate_post_forget_writes PASSED [ 69%]
2026-12-19T19:29:15.5041457Z tests/test_provisional_media_gc.py::test_media_candidates_are_bounded_isolated_and_never_deleted PASSED [ 71%]
2026-12-19T19:29:15.5697845Z tests/test_provisional_media_gc.py::test_committed_media_reference_promotes_provisional_object PASSED [ 73%]
2026-12-19T19:29:15.7271392Z tests/test_staged_turn_runtime.py::test_no_open_transaction_during_external_wait PASSED [ 75%]
2026-12-19T19:29:15.8845784Z tests/test_staged_turn_runtime.py::test_new_message_during_turn_stays_pending_for_next_turn PASSED [ 77%]
2026-12-19T19:29:16.0377839Z tests/test_staged_turn_runtime.py::test_publish_failure_rolls_back_atomically_and_discards_stage PASSED [ 79%]
2026-12-19T19:29:16.1760575Z tests/test_staged_turn_runtime.py::test_concurrent_handoff_silences_stale_reply_and_preserves_handoff PASSED [ 81%]
2026-12-19T19:29:16.3225901Z tests/test_staged_turn_runtime.py::test_concurrent_privacy_erase_blocks_stale_publication[False] PASSED [ 83%]
2026-12-19T19:29:16.4748413Z tests/test_staged_turn_runtime.py::test_concurrent_privacy_erase_blocks_stale_publication[True] PASSED [ 84%]
2026-12-19T19:29:16.8013476Z tests/test_staged_turn_runtime.py::test_cancellation_discards_stage_without_marking_failed PASSED [ 86%]
2026-12-19T19:29:17.0352303Z tests/test_staged_turn_runtime.py::test_two_workers_same_conversation_and_cross_tenant_parallel PASSED [ 88%]
2026-12-19T19:29:17.0976359Z tests/test_staged_turn_runtime.py::test_ambiguous_commit_recovers_from_durable_evidence PASSED [ 90%]
2026-12-19T19:29:17.1558197Z tests/test_operation_postgres_integration.py::test_two_postgres_connections_fence_stale_compare_and_swap PASSED [ 92%]
2026-12-19T19:29:17.3661126Z tests/test_operation_postgres_integration.py::test_two_gateways_dispatch_once_and_deny_cross_customer PASSED [ 94%]
2026-12-19T19:29:17.4855964Z tests/test_operation_postgres_integration.py::test_manual_review_alert_and_inbox_failure_are_persistent PASSED [ 96%]
2026-12-19T19:29:17.5432129Z tests/test_operation_postgres_integration.py::test_expired_turn_cannot_fail_new_generation PASSED [ 98%]
2026-12-19T19:29:17.7054107Z tests/test_operation_postgres_integration.py::test_live_claim_requires_exact_batch_and_wall_clock_lease PASSED [100%]
2026-12-19T19:29:17.7056974Z ============================= 53 passed in 17.41s ==============================
2026-12-19T19:29:17.9693638Z Executed: 53; missing modules: set()
2026-12-19T19:29:19.0659204Z Artifact nova-prechaos-50529865278 has been successfully uploaded! Final size is 3783 bytes. Artifact ID is 17327095404
```
