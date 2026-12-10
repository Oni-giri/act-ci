# ACT-50 test map: every Level 1 test that used a Jinja page or form, and its replacement

Found by tracing a full Level 1 run on integ/react-ui 5e2dcab (before anything was deleted): every request that reached a Jinja page, form POST or /runs/{id}/live handler, by test. Parametrized cases are folded into [*].

**S** = security test: it must keep an equivalent (access without a password, CSRF, origin, bearer refusal, masking, secrets never echoed).

Replacement kinds: `admin-api` (same check through /admin/api), `page` (same page URL now serves the app's index.html behind the access check), `browser` (tests/browser), `deleted` (only checked Jinja HTML/JS that no longer exists; say what covers the behaviour now), `kept` (unchanged).

## tests/test_admin_access.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_api_and_mcp_still_work_from_anywhere_with_a_token` | GET /tokens | S | page + admin-api: same name (bearer refused on /tokens and /admin/api/session) |
| `test_direct_connections_from_this_computer_are_allowed[*]` | GET /tokens | S | page + admin-api: same name (`_status` probes GET /tokens and GET /admin/api/session, same status) |
| `test_every_admin_page_and_form_is_refused_to_jobs` | GET /, GET /activity, GET /impact, GET /repos, GET /repos/{repo_id}/limits, GET /repos/{repo_id}/schedules, GET /runs, GET /runs/{run_id}, GET /runs/{run_id}/live, GET /tokens, POST /impact/settings, POST /queue/drain, POST /repos, POST /repos/clear-cache, POST /repos/git-credential, POST /repos/{repo_id}/delete, POST /repos/{repo_id}/edit, POST /repos/{repo_id}/limits, POST /repos/{repo_id}/limits/accept, POST /repos/{repo_id}/schedules, POST /repos/{repo_id}/schedules/{schedule_id}/delete, POST /repos/{repo_id}/schedules/{schedule_id}/edit, POST /runs/clear-logs, POST /runs/trigger, POST /runs/{run_id}/cancel, POST /runs/{run_id}/rerun-failed, POST /runs/{run_id}/run-again, POST /tokens, POST /tokens/{token_id}/queue, POST /tokens/{token_id}/revoke | S | page + admin-api: same name (every SPA_PAGE_PATTERNS URL, ui_router and backup_router routes, every ADMIN_API_ROUTERS route with a valid CSRF token; an unknown page URL gets the plain 404; POST /admin/api/tokens works locally) |
| `test_jobs_and_other_computers_are_refused_whatever_headers_they_send[*]` | GET /tokens | S | page + admin-api: same name (via `_status`) |
| `test_listed_login_proxies_are_allowed_by_connection_address_only` | GET /tokens | S | page + admin-api: same name (via `_status`) |
| `test_only_local_host_names_are_allowed[*]` | GET /tokens | S | page + admin-api: same name (via `_status`) |
| `test_refused_message_explains_what_to_do` | GET / | S | page + admin-api: same name (GET / and /admin/api/session) |
| `test_requests_passed_on_by_a_proxy_are_refused[*]` | GET /tokens | S | page + admin-api: same name (via `_status`) |
| `test_with_a_password_everyone_must_log_in` | GET /tokens, POST /tokens | S | page + admin-api: same name (GET /tokens -> 303 /login; GET and POST /admin/api/tokens -> 401 login_required) |

## tests/test_admin_api.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_every_html_page_refuses_frames` | GET /, GET /activity, GET /backup, GET /github, GET /impact, GET /repos, GET /runs, GET /runs/{run_id}, GET /runs/{run_id}/live, GET /tokens | S | page: same name (every SPA_PAGE_PATTERNS URL, the 404 not-found page, the 503 missing-build page, login.html; frame-ancestors 'none' may be part of the page's own CSP) |
| `test_log_and_report_reads_use_the_shared_pool` | GET /runs/{run_id}/live |  | admin-api: same name (GET /admin/api/runs/{id}/report on a run with a failed step replaces /live) |
| `test_signed_out_gets_json_401_even_for_get` | GET /runs/{run_id} | S | kept: page redirect check unchanged |

## tests/test_admin_api_foundation.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_every_admin_api_response_carries_the_build_id` | GET /runs |  | page: same name (pages now carry X-Act-CI-Build too) |
| `test_shell_counts_only_the_newest_500_runs` | GET /runs |  | admin-api: same name (compared with the old sidebar calculation `_old_sidebar` only) |
| `test_shell_matches_the_pages_sidebar_on_bench_data` | GET /runs |  | admin-api: test_shell_matches_the_old_sidebar_on_bench_data (Jinja HTML half deleted; /admin/api/shell JSON checked against `_old_sidebar`) |
| `test_shell_on_an_empty_server` | GET /runs |  | admin-api: same name (Jinja half deleted) |

## tests/test_admin_api_repos.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_repos_matches_the_server_page` | GET /repos |  | admin-api: test_repo_rows_list_secret_names_only (Jinja half deleted) |

## tests/test_admin_api_runs.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_runs_list_matches_the_jinja_page` | GET /runs |  | admin-api: test_runs_list_matches_the_shared_view (Jinja half deleted; newest-first order checked) |

## tests/test_artifacts.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_run_page_lists_artifacts_and_downloads_them` | GET /runs/{run_id} |  | admin-api: test_run_report_lists_artifacts_and_the_admin_downloads_them (GET /admin/api/runs/{run_id}/report; download still GET /runs/{run_id}/artifacts/{file_id}) |
| `test_run_page_without_artifacts_has_no_artifacts_card` | GET /runs/{run_id} |  | admin-api: test_run_report_without_artifacts_lists_no_files (GET /admin/api/runs/{run_id}/report) |

## tests/test_backup_restore.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admin_page_downloads_a_backup_and_logs_it` | GET /activity, GET /backup |  | admin-api: same name (page + GET /admin/api/backup, /admin/api/activity; download CSRF token from /admin/api/session) |
| `test_download_is_admin_only` | GET /backup | S | page + admin-api: same name (bearer, other computer, signed out on /backup, /admin/api/backup and POST /backup/download) |
| `test_download_needs_post_and_a_csrf_token` | GET /backup | S | kept: same name (token from /admin/api/session; missing, forged, other session's and cross-site tokens refused) |
| `test_failed_download_shows_why_and_frees_the_gate` | GET /backup |  | kept: same name (token from /admin/api/session) |
| `test_only_one_download_at_a_time` | GET /backup |  | admin-api: same name (busy from GET /admin/api/backup) |

## tests/test_cancel_outdated.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_cancel_outdated_replaces_only_same_repo_and_group` | GET /runs, GET /runs/{run_id} |  | admin-api: same test (group and replaced_by_run_id from GET /admin/api/runs and /admin/api/runs/{run_id}) |

## tests/test_cancel_outdated_branches.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admin_ui_trigger_without_group_uses_the_branch_group` | GET /repos, POST /runs/trigger |  | admin-api: same test (POST /admin/api/runs) |
| `test_mcp_trigger_and_settings_in_ui_api_and_mcp` | GET /repos, POST /repos/{repo_id}/edit |  | admin-api: same test (PUT /admin/api/repos/{id}, GET /admin/api/repos); "cancels outdated" text: frontend Repos.tsx row marks |

## tests/test_default_branch_secrets.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admin_marks_secrets_on_the_repos_page` | GET /repos, POST /repos, POST /repos/{repo_id}/edit | S | admin-api: same test (POST/PUT /admin/api/repos, GET /admin/api/repos lists names and marks, secret value in no response); "1 default branch only" text: frontend/src/pages/repos/repos.test.tsx, tests/browser/test_repos.py |

## tests/test_dep_cache.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admins_can_see_and_clear_the_cache` | GET /repos, POST /repos/clear-cache |  | admin-api: same test (GET /admin/api/repos dependency_cache, POST /admin/api/dependency-cache/clear incl. CSRF and bearer refusal); "4.0 KB of 10.0 MB": frontend/src/pages/repos/repos.test.tsx |

## tests/test_dind_default.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_repos_page_explains_the_risk_where_docker_is_turned_on` | GET /repos |  | admin-api: renamed test_repos_page_gets_the_docker_switch_only_where_docker_is_turned_on (defaults.allow_dind_jobs); switch shown/hidden: frontend/src/pages/repos/repos.test.tsx. GAP: no frontend test checks the risk note text ("take over the server", "master key") |

## tests/test_drain_mode.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_drain_from_admin_ui_and_mcp` | GET /runs, POST /queue/drain |  | admin-api: test_drain_from_admin_api_and_mcp (PUT /admin/api/queue/drain, GET /admin/api/queue; CSRF and bearer refusal kept) |

## tests/test_failed_tests.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_run_page_has_no_summary_for_passed_runs` | GET /runs/{run_id} |  | admin-api: test_run_report_has_no_summary_for_passed_runs (GET /admin/api/runs/{run_id}/report) |
| `test_run_page_shows_the_summary_as_text` | GET /runs/{run_id} |  | admin-api: test_run_report_gives_the_summary_as_text (GET /admin/api/runs/{run_id}/report: plain text, not HTML) |
| `test_secrets_are_masked_in_the_summary` | GET /runs/{run_id} | S | admin-api: same test (GET /admin/api/runs/{run_id}/report and /admin/api/runs/{run_id}) |

## tests/test_fair_queue.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_settings_in_ui_api_and_mcp` | GET /repos, POST /repos, POST /repos/{repo_id}/edit, POST /tokens, POST /tokens/{token_id}/queue |  | admin-api: same test (PUT/POST /admin/api/repos, POST /admin/api/tokens, PUT /admin/api/tokens/{id}/queue incl. CSRF refusal) |

## tests/test_feature_interactions.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_a_missing_artifact_file_is_left_out_of_pages_and_cleaned_up` | GET /runs/{run_id} |  | admin-api: test_a_missing_artifact_file_is_left_out_of_listings_and_cleaned_up (GET /admin/api/runs/{run_id}/report) |
| `test_backup_has_the_new_tables_and_no_artifact_files_and_restore_drops_missing_ones` | GET /runs/{run_id} |  | admin-api: same test (GET /admin/api/runs/{run_id}/report) |
| `test_kept_reports_are_masked_with_the_runs_secrets` | GET /runs/{run_id} | S | admin-api: same test (GET /admin/api/runs/{run_id}/report: failures text and artifact names) |

## tests/test_github_fork_approval.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_approval_page_records_who_approved_which_commit` | GET /github, POST /github/commits/{commit_id}/approve |  | admin-api: test_approval_records_who_approved_which_commit (GET /admin/api/github, POST /admin/api/github/commits/{id}/approve; CSRF and bearer refusals kept) |
| `test_github_page_is_refused_to_other_computers` | GET /github | S | page + admin-api: same name (GET /github and /admin/api/github) |

## tests/test_github_statuses.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_github_settings_page_saves_through_the_form` | GET /github, POST /github/repos/{repo_id}, POST /github/settings |  | admin-api: test_github_settings_save_through_the_admin_api (PUT /admin/api/github/settings, PUT /admin/api/github/repos/{id}) |

## tests/test_github_webhook.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_turning_the_webhook_on_opens_nothing_else` | GET /, GET /github, GET /repos, GET /runs, GET /runs/{run_id}, GET /tokens |  | page + admin-api: same name (page URLs and /admin/api reads and POST /admin/api/runs refused from outside) |

## tests/test_insights.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_accepting_a_suggestion_is_manual_and_keeps_the_cpu_limit` | GET /repos/{repo_id}/limits, POST /repos/{repo_id}/limits/accept |  | admin-api: same name (GET/POST /admin/api/repos/{id}/limits[/accept]) |
| `test_impact_counts_runs_that_reused_a_result` | GET /impact |  | admin-api: same name (GET /admin/api/impact) |
| `test_impact_page_settings_and_assumptions` | GET /impact, POST /impact/settings |  | admin-api: test_impact_settings_save_through_the_admin_api (PUT /admin/api/impact/settings); the assumptions copy is only in frontend/src/pages/admin/Impact.tsx (browser test_impact_period_settings_and_estimate checks "Set a rate...") |

## tests/test_job_network.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admin_sets_a_repositorys_networks_on_the_repos_page` | GET /repos, POST /repos, POST /repos/{repo_id}/edit |  | admin-api: same test (POST/PUT /admin/api/repos, defaults.server_job_networks) |

## tests/test_level1_core_security.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_audit_log_records_reads_writes_and_forbids_update_or_delete` | DELETE /activity, GET /activity, POST /activity | S | page + admin-api: same name (GET /admin/api/activity entries; DELETE/POST /activity 405; POST/PUT/PATCH/DELETE /admin/api/activity 405) |
| `test_secrets_encrypted_at_rest_and_never_in_api_or_logs` | GET /repos, GET /runs/{run_id} | S | admin-api: same name (GET /admin/api/repos, /runs, /runs/{id}, /runs/{id}/report, /runs/{id}/logs) |
| `test_tokens_shown_once_hashed_at_rest_last_used_revocation_and_admin_unreachable` | GET /, GET /activity, GET /repos, GET /runs, GET /tokens, POST /repos, POST /runs/trigger, POST /tokens, POST /tokens/{token_id}/revoke | S | admin-api: same name (POST /admin/api/tokens value once, GET /admin/api/tokens prefix only, POST /admin/api/tokens/{id}/revoke; bearer refused on pages and /admin/api even with a CSRF token) |

## tests/test_level1_runner_and_ui.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_needs_attention_tab_clears_superseded_failures` | GET /runs |  | admin-api: test_needs_attention_clears_superseded_failures (GET /admin/api/runs?status=, /admin/api/shell counts); tab looks: tests/browser/test_runs.py::test_tabs_icons_counts_columns_and_marks |
| `test_optional_admin_password_login_logout_and_lockout` | GET /repos, GET /runs/{run_id}/live | S | page + admin-api: same name (/admin/api 401 login_required; /logout CSRF with the /admin/api/session token: missing or forged -> 403) |
| `test_optional_dind_jobs_disabled_by_default_and_enabled_when_configured` | GET /repos, POST /repos | S | admin-api: same name (GET /admin/api/repos defaults.allow_dind_jobs, POST /admin/api/repos) |
| `test_web_ui_pages_filters_forms_and_csrf` | GET /, GET /repos, GET /runs, GET /runs/{run_id}, GET /runs/{run_id}/live, POST /repos, POST /runs/trigger, POST /runs/{run_id}/cancel | S | page + admin-api: test_web_ui_pages_admin_api_filters_and_csrf (POST /admin/api/repos with missing/forged token -> csrf_invalid, bad Origin -> origin_rejected; POST /admin/api/runs, GET /admin/api/runs filters, POST /admin/api/runs/{id}/cancel; Omakase HTML checks dropped) |

## tests/test_live_logs.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_a_secret_split_at_every_position_from_the_pages_cursor` | GET /runs/{run_id} | S | admin-api: test_a_secret_split_at_every_position_from_the_first_cursor (GET /admin/api/runs/{id}/logs, no cursor then its cursor) |
| `test_nothing_sent_holds_the_raw_masker_fingerprint` | GET /runs/{run_id} | S | admin-api: same test (run details, report and /logs bodies and cursors) |
| `test_one_kilobyte_of_new_output_in_a_two_mib_step_is_a_small_update` | GET /runs/{run_id} |  | admin-api: same test (starts from /logs with no cursor) |
| `test_the_masker_tag_is_the_one_inside_every_cursor` | GET /runs/{run_id} | S | admin-api: same test (cursor from /logs) |
| `test_the_page_gives_cursors_only_while_the_run_is_active` | GET /runs/{run_id} |  | admin-api: test_the_first_logs_request_gives_every_step_a_cursor (page cursors are gone) |
| `test_the_page_loads_finished_steps_again_when_a_secret_is_added` | GET /runs/{run_id} | S | admin-api: same test (Page follows needsLoad in frontend/src/lib/logMerge.ts; also logMerge.test.ts) |
| `test_the_page_starts_from_exactly_the_masked_text` | GET /runs/{run_id} | S | admin-api: test_the_first_load_is_exactly_the_masked_text (GET /admin/api/runs/{id}/logs, no cursor) |
| `test_the_page_stops_loading_after_the_run_ends` | GET /runs/{run_id} |  | admin-api: same test (Page follows needsLoad) |

## tests/test_log_chunks.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_masking_covers_text_split_across_chunks` | GET /runs/{run_id}, GET /runs/{run_id}/live | S | admin-api: same test (/admin/api/runs/{id}/logs and /report, plus API v1 and MCP) |

## tests/test_log_reads.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_log_reads_and_their_responses_stay_off_the_event_loop` | GET /runs/{run_id}, GET /runs/{run_id}/live |  | admin-api: same test (/logs and /report) |
| `test_log_responses_keep_their_exact_format[*]` | GET /runs/{run_id}, GET /runs/{run_id}/live |  | admin-api: same test (/logs and /report bodies equal JSONResponse's) |
| `test_missing_and_empty_logs` | GET /runs/{run_id}, GET /runs/{run_id}/live |  | admin-api: same test (empty and missing steps from /logs; 404 from /logs, /report, details) |
| `test_only_a_few_log_reads_run_at_once_and_failed_logins_never_wait` | GET /runs, GET /runs/{run_id}, GET /runs/{run_id}/live | S | admin-api: same test (/logs, /report; GET /runs page and /admin/api/runs answer meanwhile; bad bearer still 401 at once) |
| `test_secrets_stay_masked_wherever_the_text_is_split` | GET /runs/{run_id}, GET /runs/{run_id}/live | S | admin-api: same test (/logs and /report of a failed step, plus API v1 and MCP) |
| `test_server_answers_other_requests_during_a_slow_log_read[*]` | GET /runs/{run_id}, GET /runs/{run_id}/live |  | admin-api: same test, cases logs and report |

## tests/test_log_retention.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_clear_old_logs_keeps_runs_and_recent_or_active_logs` | GET /runs, POST /runs/clear-logs |  | admin-api: same test (GET /admin/api/log-retention, POST /admin/api/log-retention/clear; CSRF kept) |
| `test_clear_old_logs_rejects_out_of_range_days` | GET /repos, POST /runs/clear-logs |  | admin-api: same test (422, value never echoed) |
| `test_runs_page_reads_no_log_text_and_stays_off_the_event_loop` | GET /, GET /runs |  | admin-api: test_runs_data_reads_no_log_text_and_stays_off_the_event_loop (GET /admin/api/runs with filters, /runs/{run_id}, /shell, /log-retention) |

## tests/test_omakase_copy.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_each_sidebar_page_has_its_own_icon` | GET /runs |  | deleted: covered by frontend/src/components/AppShell.test.tsx "gives each page its own icon, ..." |
| `test_status_strip_is_links_without_tab_roles` | GET /runs |  | deleted: covered by tests/browser/test_runs.py::test_tabs_icons_counts_columns_and_marks and ::test_tabs_and_labels_follow_the_url_while_the_list_loads (status links, aria-current) |

## tests/test_rerun_failed.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_fork_pull_request_runs_cant_be_rerun` | GET /runs/{run_id} |  | admin-api: same test (GET /admin/api/runs/{run_id}/actions, POST .../rerun-failed refused) |
| `test_run_page_button_links_and_errors` | GET /runs/{run_id}, POST /runs/{run_id}/rerun-failed |  | admin-api: test_admin_rerun_failed_actions_links_and_errors (POST /admin/api/runs/{run_id}/rerun-failed, /actions, rerun links in /admin/api/runs/{run_id}; CSRF kept). The `?error=` escaping check is gone with the Jinja page: React renders errors as text |

## tests/test_resource_limits.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_limits_page_says_when_limits_are_not_enforced` | GET /repos/{repo_id}/limits |  | admin-api: same test (GET /admin/api/repos/{id}/limits server.enforced); "Not enforced" text: tests/browser/test_repos.py::test_limits_page |
| `test_ui_limits_page_sets_and_clears_and_repo_edit_keeps_limits` | GET /repos, GET /repos/{repo_id}/limits, POST /repos/{repo_id}/edit, POST /repos/{repo_id}/limits |  | admin-api: renamed test_admin_limits_set_and_clear_and_repo_edit_keeps_limits (PUT /admin/api/repos/{id}/limits, PUT /admin/api/repos/{id}, CSRF and bearer refusal) + page |

## tests/test_reuse_results.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_reuse_is_off_by_default_and_set_per_repository` | GET /repos, POST /repos/{repo_id}/edit |  | admin-api: same test (GET /admin/api/repos, PUT /admin/api/repos/{repo_id}; CSRF and range kept) |
| `test_run_again_always_runs_and_keeps_the_run_settings` | GET /runs, GET /runs/{run_id}, POST /runs/{run_id}/run-again |  | admin-api: same test (reused fields from GET /admin/api/runs and /runs/{run_id}, POST /admin/api/runs/{run_id}/run-again; CSRF kept) |

## tests/test_review3_fixes.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_default_branch_secrets_are_marked_when_saved` | GET /repos, POST /repos, POST /repos/{repo_id}/edit | S | admin-api: same test (POST /admin/api/repos, PUT /admin/api/repos/{repo_id}; also checks the secret values are not in the responses) |
| `test_fork_run_page_has_no_rerun_commit_form` | GET /runs/{run_id}, POST /runs/trigger |  | admin-api: test_fork_run_has_no_rerun_commit (can_rerun_commit false in GET /admin/api/runs/{run_id}/actions, POST /admin/api/runs refused) |
| `test_same_repo_pr_run_keeps_rerun_commit_form` | GET /runs/{run_id} |  | admin-api: test_same_repo_pr_run_keeps_rerun_commit (can_rerun_commit true) |

## tests/test_review_fixes.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_csrf_session_cookie_binding_ttl_and_origin_enforcement` | GET /repos, POST /repos, POST /tokens | S | admin-api: same name (POST /admin/api/repos and /tokens: other session's, missing, form-field or forged token -> csrf_invalid; bad Origin/Referer/null -> origin_rejected; Safari null cases pass) + the /logout form's session and origin checks |

## tests/test_run_jobs.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_ui_trigger_with_job_and_partial_labels` | GET /runs, GET /runs/{run_id}, POST /runs/trigger | S | admin-api: test_admin_trigger_with_job_and_partial_fields (POST /admin/api/runs: CSRF, bearer refusal and unsafe job names refused without echo; job and partial in /admin/api/runs and /runs/{run_id}) |

## tests/test_run_metrics.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_runner_records_timing_and_sampled_metrics_in_api_and_ui` | GET /runs/{run_id} |  | admin-api: test_runner_records_timing_and_sampled_metrics_in_api_and_admin_api (GET /admin/api/runs/{run_id}); the "Sampled" labels are only in RunParts.tsx, no vitest |

## tests/test_run_page_live.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_live_json_gives_the_script_what_it_needs` | GET /runs/{run_id}/live |  | admin-api: test_run_details_and_logs_give_the_page_what_it_needs |
| `test_live_script_updates_in_place_and_writes_logs_as_text` | GET /runs/{run_id} |  | deleted: covered by tests/browser/test_runs.py::test_live_updates_keep_selected_text_and_scroll_position and ::test_failed_running_and_last_steps_start_open_then_the_users_choice_wins, frontend/src/lib/logMerge.test.ts, structure.test.ts (no dangerouslySetInnerHTML) |
| `test_run_page_marks_jobs_and_steps_for_in_place_updates` | GET /runs/{run_id} | S | admin-api: test_run_data_has_ids_for_in_place_updates_and_hostile_text_only_as_data (JSON, nosniff, page holds none of it) + frontend/src/structure.test.ts |

## tests/test_runner_build.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_runner_build_is_off_by_default_and_set_per_repository` | GET /repos, POST /repos, POST /repos/{repo_id}/edit |  | admin-api: same test (POST/PUT /admin/api/repos); "builds image" text: frontend/src/pages/repos/repos.test.tsx |

## tests/test_scheduler_3c.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_ui_runs_and_run_detail_live_3c_fields` | GET /runs, GET /runs/{run_id}, GET /runs/{run_id}/live |  | admin-api: test_admin_api_runs_and_run_details_3c_fields (GET /admin/api/runs, GET /admin/api/runs/{run_id}); the labels ("Measured (cgroup v2)", "OOM killed", "pending slot") are only in React, no vitest |

## tests/test_schedules.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_admin_ui_adds_changes_and_removes_schedules` | GET /repos, GET /repos/{repo_id}/schedules, POST /repos/{repo_id}/schedules, POST /repos/{repo_id}/schedules/{schedule_id}/delete, POST /repos/{repo_id}/schedules/{schedule_id}/edit |  | admin-api: renamed test_admin_adds_changes_and_removes_schedules (POST/PUT/DELETE /admin/api/repos/{id}/schedules, CSRF and bearer refusal) + page |
| `test_scheduled_runs_are_marked_in_the_runs_ui` | GET /repos/{repo_id}/schedules, GET /runs, GET /runs/{run_id} |  | admin-api: renamed test_scheduled_runs_are_marked_for_the_runs_pages (GET /admin/api/runs, /admin/api/runs/{id} triggered_by, schedules last_run_id) |

## tests/test_slot_status.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_one_ready_slot` | GET /repos |  | admin-api: same test (GET /admin/api/repos slots); display: frontend/src/pages/repos/repos.test.tsx, tests/browser/test_repos.py |
| `test_several_slots_show_their_own_state` | GET /repos |  | admin-api: same test (GET /admin/api/repos slots); display: frontend/src/pages/repos/repos.test.tsx |
| `test_slots_show_runner_off_when_worker_is_not_running` | GET /repos |  | admin-api: same test (GET /admin/api/repos slots); "Runner off": tests/browser/test_repos.py |
| `test_unavailable_slot_shows_reason` | GET /repos |  | admin-api: same test (GET /admin/api/repos slots: reason sent as JSON text; React escapes it) |

## tests/test_spa.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_missing_build_returns_503_and_the_api_keeps_working` | GET /runs |  | page: same name (page URLs give 503 without a build; /api and /admin/api keep working) |
| `test_no_page_urls_by_default_so_jinja_keeps_every_page` | GET /runs |  | page: test_the_app_serves_every_admin_page (every page URL serves index.html) and test_no_server_rendered_page_is_left_but_login |
| `test_page_url_does_not_swallow_downloads` | GET /runs/{run_id}/live |  | page: same name (artifact download still reaches its route); /live removal: test_the_old_live_endpoint_is_gone |

## tests/test_step_time_and_container_ram.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_api_and_mcp_return_step_durations_and_container_peaks` | GET /runs/{run_id}/live |  | admin-api: same test (GET /admin/api/runs/{id}) |
| `test_live_script_updates_durations_and_container_table` | GET /runs/{run_id} |  | admin-api: test_polled_run_details_update_durations_and_container_peaks (no frontend test of the RAM card) |
| `test_run_page_shows_step_durations_and_labelled_ram` | GET /runs/{run_id} |  | admin-api: test_run_details_give_step_durations_and_both_ram_peaks |

## tests/test_ui_bench_harness.py

| Test | Jinja routes used | S | Replacement |
| --- | --- | --- | --- |
| `test_jinja_page_definitions_match_the_seeded_app` | GET /activity, GET /backup, GET /github, GET /impact, GET /repos, GET /repos/{repo_id}/limits, GET /repos/{repo_id}/schedules, GET /runs, GET /runs/{run_id}, GET /tokens |  | page: test_react_page_urls_serve_the_app_in_the_seeded_app; pages/jinja.json removed, its numbers kept in scripts/ui_bench/baseline/jinja.json (test_the_jinja_page_set_is_gone_but_its_numbers_are_kept, test_comparison_puts_react_next_to_jinja_and_checks_the_gates) |

## Not found by the trace (no request, but tied to the Jinja UI)

| Test | What | S | Replacement |
| --- | --- | --- | --- |
| `tests/test_omakase_copy.py` template-file tests (`TEMPLATES.glob`) | reads templates/*.html | | kept: login.html plus frontend/index.html (2 stylesheet links); the select test now checks the app uses Omakase's Select, never a bare `<select>` |
| `tests/test_step_time_and_container_ram.py` `_format_duration` import | Jinja filter | | deleted test_format_duration: covered by frontend/src/lib/runFormat.test.ts "step durations" |
| `tests/test_run_jobs.py` `_filter_attention_runs` import | alias removed; use admin_views.filter_attention_runs | | kept: test_partial_pass_does_not_clear_needs_you uses admin_views.filter_attention_runs |
| `tests/test_admin_access.py` `ui_router` import | still exists (login/logout/healthz/files) | S | kept: ui_router (login, logout, healthz, ui-assets, artifact download) and backup_router are listed with the page URLs and /admin/api routes |
| `tests/browser/*` `TEST_PAGES`, `REPLACED_POST_ROUTES`, `/spa-smoke` pages | test-only workaround before the switch | | deleted: the browser tests serve the real build unchanged; smoke and shell tests use real pages and a real unknown URL (404 + "Page not found" in the shell); new tests/browser/test_page_urls.py (every SPA_PAGE_PATTERNS page on a full load, old query links, refresh, /api /admin/api /ui-assets never index.html); `--browser-name` runs them in chromium, firefox or webkit |
| `tests/test_ui_bench_harness.py` | Jinja page definitions | | React only now: react.json checked against the app and the Jinja baseline (test_react_page_definitions_use_the_baseline_names_and_urls) |


## Upgrade from 0.4.1

`tests/test_upgrade_from_0_4_1.py` opens `tests/upgrade_0_4_1.sql`, a database the real 0.4.1 code (4cf534f, schema 22) filled (rebuild it with `tests/make_upgrade_0_4_1_fixture.py`), and checks: the schema matches a new database; every page URL serves index.html; every `GET /admin/api` route (found from the app's routes) answers 200 JSON with no secret value in it and logs masked; triggering runs, editing a repository (secrets kept), saving a schedule, revoking a token, artifact download (and a clean 404 for a missing file), password login, and the old `/api/v1` tokens.
