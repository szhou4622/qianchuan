import json
import asyncio
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.error import URLError
from unittest.mock import patch

from services.qianchuan_open_api.client import (
    ApiResponse,
    EndpointRateLimiter,
    QianchuanOpenApiClient,
)
from services.qianchuan_open_api.errors import (
    ApiRateLimitError,
    ApiRequestError,
    ApiWriteOutcomeUnknown,
    OfficialApiWriteDisabled,
)
from services.qianchuan_open_api.normalizers import (
    normalize_account,
    normalize_control_task,
    normalize_material,
    normalize_plan,
    stable_material_set,
)
from api.promotion_targets import target_eligibility
from services.qianchuan_open_api.service import (
    CONTROL_TASK_METRIC_FIELDS,
    QianchuanOfficialApiService,
    material_report_filter_context,
)
from services.qianchuan_open_api.token_provider import (
    AccessTokenBundle,
    DefaultTokenProvider,
    DpapiTokenProvider,
    InjectedTokenProvider,
    api_configuration_status,
    begin_api_authorization,
    clear_api_tokens_keep_credentials,
    exchange_authorization_code,
    _load_saved_bundle,
    _oauth_callback_query,
    _relay_json_request,
    poll_api_authorization,
    save_api_credentials,
    save_token_bundle,
)
from services.qianchuan_open_api.runtime import (
    get_official_api_service,
    replace_official_api_service_for_tests,
)
from services.qianchuan_open_api.runtime_settings import (
    persist_official_api_runtime,
)
from services.promotion_capability import check_target_capability
from services.control_task_cycle import stop_cycle_state
from services.official_api_collection import (
    _ACCOUNT_RATE_LIMITED,
    _account_backoff_remaining,
    _adaptive_worker_limit,
    _bulk_upsert_rows,
    _collect_target_safely,
    _collection_phase_plan,
    _control_snapshot,
    _fair_order_targets,
    _fixed_cadence_due,
    _guard_control_snapshot_after_confirmed_stop,
    _material_snapshot,
    _merge_material_report,
    _metric,
    _metric_values_changed,
    _observe_collection_results,
    _observe_account_result,
    _official_api_error_detail,
    _reset_adaptive_collection_state_for_tests,
    _rotating_maintenance_phase,
    _should_escalate_application_backoff,
    _set_account_backoff,
    _target_is_due,
    collect_target,
    run_collection_cycle,
    _supported_material_metrics,
    request_official_api_collection,
)
from services.official_api_execution import (
    OfficialApiRegulationStopService,
    OfficialApiRetargetingService,
    _MaterialRetargetEvidenceCheckError,
    _cached_material_retarget_evidence,
    _configured_control_task_base_name,
    classify_stop_status,
    _material_is_writable,
    _retarget_params,
    _unique_control_task_name,
    _verify_control_task,
    _verify_control_task_eventually,
)
from services.official_api_reconciliation import (
    _finish,
    _notify_reconciled_auto_stop,
    _verify_one,
    resolve_stop_idempotency_key,
)
from services.official_api_controller import OfficialApiController
from unittest.mock import MagicMock, Mock
from utils.sqlite_store import SQLiteStore, init_sqlite_schema


class _PagedClient(QianchuanOpenApiClient):
    def __init__(self, pages):
        super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))
        self.pages = list(pages)

    def get(self, endpoint, query=None, *, advertiser_id=""):
        page = int((query or {}).get("page") or 1)
        return self.pages[page - 1]


class _CaptureClient:
    def __init__(self, tasks=None):
        self.tasks = list(tasks or [])
        self.posts = []

    def get_all_pages(self, endpoint, query, **kwargs):
        self.last_pages = (endpoint, dict(query or {}), dict(kwargs or {}))
        if "control_task/list" in endpoint:
            return self.tasks, ["req-list"]
        return [], []

    def post(self, endpoint, body, *, advertiser_id=""):
        self.posts.append((endpoint, body, str(advertiser_id)))
        return ApiResponse(
            data={"task_id": 9876543210123456789},
            raw={"code": 0},
            request_id="req-write",
        )


class _ReportConfigClient(_CaptureClient):
    def get(self, endpoint, query=None, *, advertiser_id=""):
        self.last_get = (endpoint, dict(query or {}), str(advertiser_id))
        return ApiResponse(
            data={
                "custom_config_datas": [
                    {
                        "data_topic": (query or {}).get("data_topics", [""])[0],
                        "metrics": [{"field": "stat_cost_for_roi2", "unit": 3}],
                    }
                ]
            },
            raw={"code": 0},
            request_id="req-report-config",
        )


class OfficialApiCollectionMetricTests(unittest.TestCase):

    def test_runtime_restores_persisted_card_confirm_write_permission_after_restart(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-runtime-write-") as root, patch.dict(
            os.environ,
            {"QCSCKP_SESSION_OWNER": "card-owner"},
        ), patch(
            "services.qianchuan_open_api.runtime_settings.QIANCHUAN_RUNTIME_SETTINGS_FILE",
            os.path.join(root, "runtime.json"),
        ):
            persist_official_api_runtime(
                allow_live_writes=True,
                apply_runtime=False,
            )
            replace_official_api_service_for_tests(None)
            try:
                service = get_official_api_service()
                self.assertTrue(service.allow_writes)
            finally:
                replace_official_api_service_for_tests(None)

    def test_runtime_does_not_inherit_another_local_users_write_permission(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-runtime-isolation-") as root, patch(
            "services.qianchuan_open_api.runtime_settings.QIANCHUAN_RUNTIME_SETTINGS_FILE",
            os.path.join(root, "runtime.json"),
        ):
            with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-a"}):
                persist_official_api_runtime(
                    allow_live_writes=True,
                    apply_runtime=False,
                )
            replace_official_api_service_for_tests(None)
            try:
                with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-b"}):
                    self.assertFalse(get_official_api_service().allow_writes)
            finally:
                replace_official_api_service_for_tests(None)

    def test_explicit_write_setting_is_not_blocked_by_unrelated_channel_page(self):
        service = QianchuanOfficialApiService(_CaptureClient(), allow_writes=True)
        with patch(
            "channel_runtime.require_writes_resumed",
            side_effect=AssertionError("global channel guard must not run"),
        ) as obsolete_guard:
            service._require_writes()
        obsolete_guard.assert_not_called()

    def test_regular_ui_has_no_version_diagnostics_page(self):
        root = os.path.dirname(os.path.dirname(__file__))
        index = open(
            os.path.join(root, "static", "index.html"),
            encoding="utf-8",
        ).read()
        license_page = open(
            os.path.join(root, "static", "license.html"),
            encoding="utf-8",
        ).read()
        self.assertNotIn("channel-settings", index)
        self.assertNotIn("版本与诊断", index)
        self.assertNotIn("channel_settings.html", license_page)

    def test_endpoint_rate_limits_follow_verified_quota_budget(self):
        limiter = EndpointRateLimiter()
        self.assertAlmostEqual(1 / 6, limiter.endpoint_intervals[
            "/open_api/v1.0/qianchuan/uni_promotion/ad/material/get/"
        ])
        self.assertAlmostEqual(1 / 20, limiter.endpoint_intervals[
            "/open_api/v1.0/qianchuan/report/uni_promotion/data/get/"
        ])
        self.assertAlmostEqual(0.5, limiter.account_interval)

    def test_waiting_live_plan_detail_is_rechecked_every_hot_cycle(self):
        plan = _collection_phase_plan(
            {
                "promotion_scene": "live",
                "platform_status": "waiting_live",
                "capability": {
                    "plan_detail_synced_at": "2026-08-24 20:00:00",
                    "report_metric_units": {"stat_cost_for_roi2": "3"},
                },
            },
            now=datetime(2026, 8, 24, 20, 1, 0),
        )
        self.assertTrue(plan["refresh_plan_detail"])
        self.assertTrue(plan["force_plan_detail"])
        self.assertEqual("plan_detail", _rotating_maintenance_phase(plan))

    def test_structured_api_error_keeps_endpoint_code_and_request_id(self):
        error = ApiRateLimitError(
            "系统请求频率超限",
            code="40110",
            request_id="req-visible",
            endpoint="/open_api/example/",
            http_status=429,
        )
        detail = _official_api_error_detail(error)
        self.assertIn("系统请求频率超限", detail)
        self.assertIn("接口 /open_api/example/", detail)
        self.assertIn("错误码 40110", detail)
        self.assertIn("HTTP 429", detail)
        self.assertIn("request_id req-visible", detail)

    def test_official_controller_reports_real_collection_health(self):
        controller = OfficialApiController()
        controller._running = True
        with patch(
            "services.official_api_controller.official_api_session_status",
            return_value={"available": True, "message": "已授权"},
        ), patch(
            "services.official_api_controller.official_api_catalog_status",
            return_value={"running": False},
        ), patch(
            "services.official_api_controller.get_collection_queue_health",
            return_value={
                "leased": 0,
                "queued": 1,
                "last_success_at": "2026-08-21 21:29:10",
                "next_due_at": "2026-08-21 21:33:17",
                "active_material_count": 2222,
            },
        ):
            status = controller.status()
        self.assertTrue(status["officialApiMode"])
        self.assertFalse(status["collectionActive"])
        self.assertEqual(2222, status["activeMaterialCount"])
        self.assertEqual("2026-08-21 21:33:17", status["nextDueAt"])
        self.assertIn("正常监控", status["message"])
    def test_five_minute_deadline_is_anchored_to_cycle_start(self):
        started = datetime(2026, 8, 19, 12, 0, 0)
        finished = started + timedelta(seconds=164)
        self.assertEqual(
            datetime(2026, 8, 19, 12, 5, 0),
            _fixed_cadence_due(started, 300, now=finished),
        )
        overrun = started + timedelta(seconds=350)
        self.assertEqual(
            overrun + timedelta(seconds=5),
            _fixed_cadence_due(started, 300, now=overrun),
        )

    def test_hot_cycle_rotates_only_one_low_frequency_phase(self):
        self.assertEqual(
            "products",
            _rotating_maintenance_phase(
                {
                    "refresh_plan_detail": True,
                    "refresh_report_config": True,
                    "refresh_products": True,
                    "refresh_control_history": True,
                }
            ),
        )

    def test_retarget_task_hot_snapshot_keeps_spend_and_conversion_metrics(self):
        row = _control_snapshot(
            {
                "task_id": "1873507215275220",
                "status": "PROCESSING",
                "budget": "100",
                "duration": "24",
                "material_ids": ["7643772216392564762"],
                "raw": {
                    "stats_info": {
                        "stat_cost_for_roi2_assist": "23.45",
                        "total_pay_order_count_for_roi2_assist": "3",
                        "total_pay_order_gmv_include_coupon_for_roi2_assist": "88.60",
                        "total_prepay_and_pay_order_roi2_assist": "3.778",
                    }
                },
            },
            target={
                "target_uid": "target-1",
                "account_uid": "account-1",
                "aadvid": "1001",
                "ad_id": "2001",
                "promotion_scene": "product",
                "plan_system": "global",
            },
            request_id="control-hot-request",
            units={
                "stat_cost_for_roi2_assist": "3",
                "total_pay_order_count_for_roi2_assist": "4",
                "total_pay_order_gmv_include_coupon_for_roi2_assist": "3",
                "total_prepay_and_pay_order_roi2_assist": "3",
            },
        )
        self.assertEqual(23.45, row["stat_cost_for_roi2_assist"])
        self.assertEqual(3.0, row["total_pay_order_count_for_roi2_assist"])
        self.assertEqual(
            88.60, row["total_pay_order_gmv_include_coupon_for_roi2_assist"]
        )
        self.assertEqual(3.778, row["total_prepay_and_pay_order_roi2_assist"])
        self.assertEqual(0, row["ad_delivery_type"])

    def test_control_snapshot_reads_value_value_str_zero_and_null(self):
        row = _control_snapshot(
            {
                "task_id": "task-seven-metrics",
                "status": "PROCESSING",
                "metrics": {
                    "stat_cost_for_roi2_assist": {"Value": 0},
                    "total_pay_order_count_for_roi2_assist": {"ValueStr": "3"},
                    "total_pay_order_gmv_include_coupon_for_roi2_assist": {"Value": "88.6"},
                    "total_prepay_and_pay_order_roi2_assist": {"ValueStr": "2.5"},
                    "total_order_settle_amount_for_roi2_1h_assist": {"Value": "70.2"},
                    "total_prepay_and_pay_settle_roi2_1h_assist": None,
                    "total_order_settle_count_for_roi2_1h_assist": {"ValueStr": "2"},
                },
                "raw": {},
            },
            target={
                "target_uid": "target-seven",
                "account_uid": "account-seven",
                "aadvid": "1001",
                "ad_id": "2001",
                "promotion_scene": "live",
                "plan_system": "chengfang",
            },
            request_id="control-seven-request",
            units={},
        )
        self.assertEqual(0.0, row["stat_cost_for_roi2_assist"])
        self.assertEqual(3.0, row["total_pay_order_count_for_roi2_assist"])
        self.assertEqual(88.6, row["total_pay_order_gmv_include_coupon_for_roi2_assist"])
        self.assertEqual(2.5, row["total_prepay_and_pay_order_roi2_assist"])
        self.assertEqual(70.2, row["total_order_settle_amount_for_roi2_1h_assist"])
        self.assertIsNone(row["total_prepay_and_pay_settle_roi2_1h_assist"])
        self.assertEqual(2.0, row["total_order_settle_count_for_roi2_1h_assist"])

    def test_assist_schema_contains_net_settled_order_count(self):
        with tempfile.TemporaryDirectory() as temp:
            database = os.path.join(temp, "assist-schema.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            columns = {
                str(row.get("name") or "")
                for row in store.execute(
                    "PRAGMA table_info(pmc_roi2_assist_task)", fetch=True
                )
            }
        self.assertIn("total_order_settle_count_for_roi2_1h_assist", columns)

    def test_product_material_metrics_use_product_report_fields(self):
        row = _material_snapshot(
            {
                "material_id": "3001",
                "material_name": "商品素材",
                "material_status": "DELIVERY_OK",
                "stats_info": {
                    "product_show_count_for_roi2": "1200",
                    "product_click_count_for_roi2": "36",
                    "product_cvr_rate_for_roi2": "0.03",
                    "product_convert_rate_for_roi2": "0.12",
                },
            },
            target={
                "target_uid": "target-product",
                "aadvid": "1001",
                "ad_id": "2001",
                "promotion_scene": "product",
                "plan_system": "global",
            },
            units={
                "product_show_count_for_roi2": "4",
                "product_click_count_for_roi2": "4",
                "product_cvr_rate_for_roi2": "3",
                "product_convert_rate_for_roi2": "3",
            },
            request_id="req-product",
        )
        self.assertEqual(1200.0, row["overall_show_count"])
        self.assertEqual(36.0, row["overall_click_count"])
        self.assertEqual(0.03, row["overall_ctr"])
        self.assertEqual(0.12, row["overall_conversion_rate"])

    def test_missing_metric_is_none_and_records_loss_of_current_evidence(self):
        self.assertIsNone(_metric({}, {"stat_cost_for_roi2": "3"}, "stat_cost_for_roi2"))
        self.assertTrue(
            _metric_values_changed(
                {"stat_cost": 88.5},
                {"stat_cost": None},
            )
        )

    def test_adaptive_concurrency_backs_off_on_429_and_recovers_gradually(self):
        _reset_adaptive_collection_state_for_tests()
        try:
            self.assertEqual(6, _adaptive_worker_limit(6))
            self.assertEqual(
                3,
                _observe_collection_results(
                    [{"success": False, "error_kind": "rate_limit"}]
                ),
            )
            self.assertEqual(
                1,
                _observe_collection_results(
                    [{"success": False, "error_kind": "rate_limit"}]
                ),
            )
            for _ in range(9):
                self.assertEqual(
                    1,
                    _observe_collection_results([{"success": True}]),
                )
            self.assertEqual(
                3,
                _observe_collection_results([{"success": True}]),
            )
            for _ in range(9):
                self.assertEqual(
                    3,
                    _observe_collection_results([{"success": True}]),
                )
            self.assertEqual(
                6,
                _observe_collection_results([{"success": True}]),
            )
        finally:
            _reset_adaptive_collection_state_for_tests()

    def test_only_successful_batches_recover_global_concurrency(self):
        _reset_adaptive_collection_state_for_tests()
        try:
            self.assertEqual(
                3,
                _observe_collection_results(
                    [{"success": False, "error_kind": "rate_limit"}]
                ),
            )
            for _ in range(9):
                self.assertEqual(
                    3,
                    _observe_collection_results(
                        [{"success": False, "error_kind": "permission"}]
                    ),
                )
            self.assertEqual(
                3,
                _observe_collection_results(
                    [{"success": False, "error_kind": "network"}]
                ),
            )
            for _ in range(9):
                self.assertEqual(
                    3,
                    _observe_collection_results([{"success": True}]),
                )
            self.assertEqual(
                6,
                _observe_collection_results([{"success": True}]),
            )
        finally:
            _reset_adaptive_collection_state_for_tests()

    def test_application_backoff_requires_distinct_rate_limited_accounts(self):
        _reset_adaptive_collection_state_for_tests()
        try:
            self.assertFalse(
                _should_escalate_application_backoff(
                    "account-a", now_monotonic=100.0
                )
            )
            self.assertFalse(
                _should_escalate_application_backoff(
                    "account-a", now_monotonic=101.0
                )
            )
            self.assertTrue(
                _should_escalate_application_backoff(
                    "account-b", now_monotonic=102.0
                )
            )
        finally:
            _reset_adaptive_collection_state_for_tests()

    def test_persisted_retry_after_rehydrates_account_degradation(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "quota-restart.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            with patch(
                "services.official_api_collection._owner_key",
                return_value="quota-owner",
            ):
                _reset_adaptive_collection_state_for_tests()
                _set_account_backoff("1001", 90, db=store)
                _reset_adaptive_collection_state_for_tests()
                self.assertGreater(
                    _account_backoff_remaining("1001", db=store), 0
                )
                self.assertIn("1001", _ACCOUNT_RATE_LIMITED)
                for _ in range(10):
                    _observe_account_result("1001", rate_limited=False)
                self.assertNotIn("1001", _ACCOUNT_RATE_LIMITED)
            _reset_adaptive_collection_state_for_tests()

    def test_account_fair_order_prevents_one_large_account_from_starving_others(self):
        targets = [
            {"target_uid": "a-1", "aadvid": "account-a"},
            {"target_uid": "a-2", "aadvid": "account-a"},
            {"target_uid": "a-3", "aadvid": "account-a"},
            {"target_uid": "b-1", "aadvid": "account-b"},
            {"target_uid": "c-1", "aadvid": "account-c"},
            {"target_uid": "c-2", "aadvid": "account-c"},
        ]
        self.assertEqual(
            ["a-1", "b-1", "c-1", "a-2", "c-2", "a-3"],
            [row["target_uid"] for row in _fair_order_targets(targets)],
        )

    @patch("services.official_api_collection.collection_lifecycle.resource_pressure", return_value={"critical": False})
    def test_same_account_allows_two_parallel_targets(self, _resource_pressure):
        _reset_adaptive_collection_state_for_tests()
        active = 0
        max_active = 0
        lock = threading.Lock()

        def collect_one(target, *, db, **_kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                return {"success": True, "target_uid": target["target_uid"]}
            finally:
                with lock:
                    active -= 1

        store = Mock(config={"database": ":memory:"})
        try:
            with patch(
                "services.official_api_collection._ACTIVE_TARGET_UIDS", set()
            ), patch(
                "services.official_api_collection.collect_target",
                side_effect=collect_one,
            ), patch(
                "services.official_api_collection.patch_target_sync_state"
            ), patch(
                "services.official_api_collection.record_target_duration"
            ):
                threads = [
                    threading.Thread(
                        target=_collect_target_safely,
                        kwargs={
                            "target": {
                                "target_uid": f"same-account-{index}",
                                "aadvid": "account-1",
                            },
                            "db": store,
                            "interval_seconds": 300,
                        },
                    )
                    for index in range(3)
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=2)
            self.assertEqual(2, max_active)
            self.assertTrue(all(not thread.is_alive() for thread in threads))
        finally:
            _reset_adaptive_collection_state_for_tests()

    def test_low_frequency_phase_cache_keeps_five_minute_metrics_lightweight(self):
        now = datetime(2026, 8, 18, 21, 0, 0)
        target = {
            "promotion_scene": "product",
            "capability": {
                "report_metric_units": {"stat_cost_for_roi2": "3"},
                "report_config_synced_at": "2026-08-18 20:45:00",
                "product_catalog_synced_at": "2026-08-18 20:45:00",
            },
        }
        cached = _collection_phase_plan(target, now=now)
        self.assertFalse(cached["refresh_report_config"])
        self.assertFalse(cached["refresh_products"])
        expired = _collection_phase_plan(
            target,
            now=now + timedelta(minutes=16),
        )
        self.assertTrue(expired["refresh_report_config"])
        self.assertTrue(expired["refresh_products"])
        self.assertFalse(
            _collection_phase_plan(
                {**target, "promotion_scene": "live"},
                now=now + timedelta(hours=1),
            )["refresh_products"]
        )

    def test_cached_low_frequency_phases_still_collect_metrics_and_controls(self):
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        target = {
            "target_uid": "target-product",
            "account_uid": "account-product",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "product",
            "plan_system": "global",
            "capability": {
                "report_metric_units": {"stat_cost_for_roi2": "3"},
                "report_config_synced_at": now_text,
                "product_catalog_synced_at": now_text,
                "product_count": 7,
            },
        }
        service = MagicMock()
        service.get_plan_detail.return_value = (
            {
                "aavid": "1001",
                "ad_id": "2001",
                "marketing_goal": "VIDEO_PROM_GOODS",
                "adlab_scene": "UNI_PROJECT",
                "platform_status": "active",
            },
            ApiResponse(data={}, raw={"code": 0}, request_id="detail-request"),
        )
        service.list_plan_materials.return_value = ([], ["material-request"])
        service.list_control_tasks.return_value = ([], ["control-request"])
        store = MagicMock(config={"database": ":memory:"})
        store.transaction.return_value.__enter__.return_value = MagicMock()
        with patch(
            "services.official_api_collection.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_collection.init_sqlite_schema"
        ), patch(
            "services.official_api_collection.update_target_catalog_evidence"
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ) as patch_state, patch(
            "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
        ):
            result = collect_target(target, db=store)
        service.get_report_config.assert_not_called()
        service.list_plan_products.assert_not_called()
        service.list_plan_materials.assert_called_once()
        service.list_control_tasks.assert_called_once()
        self.assertEqual(7, result["product_count"])
        self.assertFalse(result["product_catalog_refreshed"])
        capability = patch_state.call_args.kwargs["capability_updates"]
        self.assertTrue(capability["retarget_execute"])
        self.assertTrue(capability["regulation_execute"])
        self.assertEqual("target-product", capability["retarget_target_uid"])

    def test_resumed_filtered_task_triggers_unfiltered_explicit_status_read(self):
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        target = {
            "target_uid": "target-live",
            "account_uid": "account-live",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "live",
            "plan_system": "global",
            "capability": {
                "report_metric_units": {
                    "stat_cost_for_roi2": "3",
                    "stat_cost_for_roi2_assist": "3",
                },
                "report_config_synced_at": now_text,
                "control_history_synced_at": now_text,
            },
        }
        service = MagicMock()
        service.get_plan_detail.return_value = (
            {
                "aavid": "1001",
                "ad_id": "2001",
                "marketing_goal": "LIVE_PROM_GOODS",
                "adlab_scene": "UNI_PROJECT",
                "platform_status": "active",
            },
            ApiResponse(data={}, raw={"code": 0}, request_id="detail-request"),
        )
        service.list_plan_materials.return_value = ([], ["material-request"])
        service.list_control_tasks.side_effect = [
            (
                [
                    {
                        "task_id": "3001",
                        "status": "PROCESSING",
                        "status_source": "api_filtered",
                        "metrics": {"stat_cost_for_roi2_assist": 10},
                    }
                ],
                ["control-active"],
            ),
            (
                [
                    {
                        "task_id": "3001",
                        "status": "PROCESSING",
                        "status_source": "api",
                        "metrics": {"stat_cost_for_roi2_assist": 10},
                    }
                ],
                ["control-explicit"],
            ),
        ]
        store = MagicMock(config={"database": ":memory:"})
        store.transaction.return_value.__enter__.return_value = MagicMock()

        def cycle_state(*_args, assist_row=None, **_kwargs):
            explicit = str((assist_row or {}).get("task_status_source") or "") == "api"
            return {
                "blocked": not explicit,
                "reason": "resumed_cycle_ready" if explicit else "resume_waiting_fresh_collection",
                "resume_at": "2026-09-02 10:00:00",
                "stop_completed_at": "2026-09-02 09:59:00",
            }

        with patch(
            "services.official_api_collection.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_collection.init_sqlite_schema"
        ), patch(
            "services.official_api_collection.update_target_catalog_evidence"
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ), patch(
            "services.official_api_collection._count_rows", return_value=0
        ), patch(
            "services.official_api_collection.stop_cycle_state",
            side_effect=cycle_state,
        ), patch(
            "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
        ), patch(
            "services.regulation_rule_runner.request_regulation_rule_evaluation"
        ):
            result = collect_target(target, db=store)
        self.assertTrue(result["success"])
        self.assertEqual(2, service.list_control_tasks.call_count)
        self.assertTrue(service.list_control_tasks.call_args_list[0].kwargs["active_only"])
        self.assertFalse(service.list_control_tasks.call_args_list[1].kwargs["active_only"])

    def test_selected_plan_detail_mismatch_disables_monitoring_and_writes(self):
        target = {
            "target_uid": "target-mismatch",
            "account_uid": "account-product",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "product",
            "plan_system": "global",
            "platform_status": "active",
            "capability": {},
        }
        service = MagicMock()
        service.get_plan_detail.return_value = (
            {
                "aavid": "different-account",
                "ad_id": "2001",
                "marketing_goal": "VIDEO_PROM_GOODS",
                "adlab_scene": "UNI_PROJECT",
                "platform_status": "active",
            },
            ApiResponse(data={}, raw={"code": 0}, request_id="detail-mismatch"),
        )
        store = MagicMock(config={"database": ":memory:"})
        with patch(
            "services.official_api_collection.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_collection.init_sqlite_schema"
        ), patch(
            "services.official_api_collection.record_target_verification_failure"
        ) as record_failure:
            with self.assertRaisesRegex(RuntimeError, "账户或计划不一致"):
                collect_target(target, db=store)
        record_failure.assert_called_once()
        self.assertEqual("target-mismatch", record_failure.call_args.args[0])

    def test_optional_catalog_failure_does_not_discard_five_minute_metrics(self):
        target = {
            "target_uid": "target-product",
            "account_uid": "account-product",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "product",
            "plan_system": "global",
            "platform_status": "active",
            "capability": {
                "marketing_goal": "VIDEO_PROM_GOODS",
                "report_metric_units": {
                    "stat_cost_for_roi2": "3",
                    "stat_cost_for_roi2_assist": "3",
                },
            },
        }
        service = MagicMock()
        service.list_plan_materials.return_value = (
            [
                {
                    "material_id": "3001",
                    "material_name": "素材1",
                    "raw": {"stats_info": {"stat_cost_for_roi2": "12.50"}},
                }
            ],
            ["material-hot-request"],
        )
        service.list_plan_products.side_effect = RuntimeError("catalog timeout")
        service.list_control_tasks.return_value = (
            [
                {
                    "task_id": "4001",
                    "status": "ENABLE",
                    "material_ids": ["3001"],
                    "raw": {
                        "stats_info": {"stat_cost_for_roi2_assist": "8.25"}
                    },
                }
            ],
            ["control-hot-request"],
        )
        store = MagicMock(config={"database": ":memory:"})
        store.transaction.return_value.__enter__.return_value = MagicMock()
        with patch(
            "services.official_api_collection.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_collection.init_sqlite_schema"
        ), patch(
            "services.official_api_collection._count_rows", return_value=0
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ) as patch_state, patch(
            "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
        ), patch(
            "services.regulation_rule_runner.request_regulation_rule_evaluation"
        ) as regulation_wake:
            result = collect_target(target, rotate_maintenance=True, db=store)

        self.assertTrue(result["success"])
        self.assertEqual(1, result["material_count"])
        self.assertEqual(1, result["control_task_count"])
        self.assertFalse(result["product_catalog_refreshed"])
        state_kwargs = patch_state.call_args.kwargs
        self.assertEqual("ok", state_kwargs["status"])
        self.assertIn(
            "products:catalog timeout",
            state_kwargs["capability_updates"]["maintenance_error"],
        )
        regulation_wake.assert_called_once_with("collection_completed", target_uids={"target-product"})

    def test_missing_material_is_soft_removed_and_paused_history_is_retained(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "soft-delete.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            store.insert(
                "promotion_target",
                {
                    "target_uid": "target-soft-delete",
                    "aadvid": "1001",
                    "ad_id": "2001",
                    "promotion_scene": "product",
                    "plan_system": "global",
                    "platform_status": "active",
                    "verification_state": "verified",
                    "monitor_eligible": 1,
                    "enabled": 1,
                    "capability_json": json.dumps(
                        {
                            "marketing_goal": "VIDEO_PROM_GOODS",
                            "report_metric_units": {"stat_cost_for_roi2": "3"},
                            "report_config_synced_at": now_text,
                            "plan_detail_synced_at": now_text,
                            "product_catalog_synced_at": now_text,
                            "control_history_synced_at": now_text,
                        }
                    ),
                },
            )
            store.insert(
                "pmc_promotion_material_latest",
                {
                    "aadvid": "1001",
                    "target_uid": "target-soft-delete",
                    "ad_id": "2001",
                    "promotion_scene": "product",
                    "plan_system": "global",
                    "material_id": "old-paused-material",
                    "stat_cost": 88.5,
                    "delivery_state": "delivering",
                },
            )
            service = MagicMock()
            service.list_plan_materials.return_value = (
                [
                    {
                        "material_id": "current-material",
                        "material_name": "当前素材",
                        "material_status": "DELIVERY_OK",
                        "stats_info": {"stat_cost_for_roi2": "12.5"},
                    }
                ],
                ["material-request"],
            )
            service.list_control_tasks.return_value = ([], ["control-request"])
            target = store.select_one(
                "promotion_target", where={"target_uid": "target-soft-delete"}
            )
            target["capability"] = json.loads(target["capability_json"])
            with patch(
                "services.official_api_collection.get_official_api_service",
                return_value=service,
            ), patch(
                "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
            ):
                first_result = collect_target(target, db=store)
                pending_row = store.select_one(
                    "pmc_promotion_material_latest",
                    where={
                        "target_uid": "target-soft-delete",
                        "material_id": "old-paused-material",
                    },
                )
                result = collect_target(target, db=store)
            self.assertTrue(first_result["success"])
            self.assertEqual("pending_inactive", pending_row["delivery_state"])
            self.assertTrue(result["success"])
            old_row = store.select_one(
                "pmc_promotion_material_latest",
                where={
                    "target_uid": "target-soft-delete",
                    "material_id": "old-paused-material",
                },
            )
            current_row = store.select_one(
                "pmc_promotion_material_latest",
                where={
                    "target_uid": "target-soft-delete",
                    "material_id": "current-material",
                },
            )
            self.assertEqual("removed", old_row["delivery_state"])
            self.assertEqual(88.5, old_row["stat_cost"])
            self.assertEqual("delivering", current_row["delivery_state"])

    def test_removed_material_reappears_as_delivering_on_next_cycle(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "resume-delivery.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            store.insert(
                "promotion_target",
                {
                    "target_uid": "target-resume",
                    "aadvid": "1001",
                    "ad_id": "2001",
                    "promotion_scene": "product",
                    "plan_system": "global",
                    "platform_status": "active",
                    "verification_state": "verified",
                    "monitor_eligible": 1,
                    "enabled": 1,
                    "capability_json": json.dumps(
                        {
                            "marketing_goal": "VIDEO_PROM_GOODS",
                            "report_metric_units": {"stat_cost_for_roi2": "3"},
                            "report_config_synced_at": now_text,
                            "plan_detail_synced_at": now_text,
                            "product_catalog_synced_at": now_text,
                            "control_history_synced_at": now_text,
                        }
                    ),
                },
            )
            store.insert(
                "pmc_promotion_material_latest",
                {
                    "aadvid": "1001",
                    "target_uid": "target-resume",
                    "ad_id": "2001",
                    "promotion_scene": "product",
                    "plan_system": "global",
                    "material_id": "resume-material",
                    "delivery_state": "removed",
                    "stat_cost": 5,
                },
            )
            service = MagicMock()
            service.list_plan_materials.return_value = (
                [
                    {
                        "material_id": "resume-material",
                        "material_name": "恢复投放素材",
                        "material_status": "DELIVERY_OK",
                        "audit_status": "PASS",
                        "stats_info": {"stat_cost_for_roi2": "9"},
                    }
                ],
                ["resume-request"],
            )
            service.list_control_tasks.return_value = ([], ["control-request"])
            target = store.select_one(
                "promotion_target", where={"target_uid": "target-resume"}
            )
            target["capability"] = json.loads(target["capability_json"])
            with patch(
                "services.official_api_collection.get_official_api_service",
                return_value=service,
            ), patch(
                "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
            ):
                result = collect_target(target, db=store)
            self.assertTrue(result["success"])
            saved = store.select_one(
                "pmc_promotion_material_latest",
                where={
                    "target_uid": "target-resume",
                    "material_id": "resume-material",
                },
            )
            self.assertEqual("delivering", saved["delivery_state"])
            self.assertEqual(9.0, saved["stat_cost"])

    def test_cross_day_hot_cycle_leaves_history_to_independent_backfill(self):
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        report_filter_context = {
            "anchor_id": "8001",
            "aggregate_smart_bid_type": "0",
            "ecp_app_id": "1",
        }
        target = {
            "target_uid": "target-recovery",
            "account_uid": "account-recovery",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "live",
            "plan_system": "global",
            "platform_status": "active",
            "last_sync_at": (datetime.now() - timedelta(days=2)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "capability": {
                "marketing_goal": "LIVE_PROM_GOODS",
                "report_metric_units": {"stat_cost_for_roi2": "3"},
                "report_config_synced_at": now_text,
                "plan_detail_synced_at": now_text,
                "product_catalog_synced_at": now_text,
                "control_history_synced_at": now_text,
                "material_report_filter_context": report_filter_context,
                "collection_error_at": "2026-09-02 00:01:00",
                "collection_error_kind": "unknown",
                "collection_error_detail": "旧错误",
                "collection_error_endpoint": "旧接口",
                "collection_error_code": "old-code",
                "collection_error_request_id": "old-request",
                "collection_retry_seconds": 300,
                "collection_consecutive_failures": 3,
            },
        }
        service = MagicMock()
        service.list_plan_materials.side_effect = [
            (
                [
                    {
                        "material_id": "today-material",
                        "material_status": "DELIVERY_OK",
                        "stats_info": {"stat_cost_for_roi2": "10"},
                    }
                ],
                ["today-request"],
            ),
            (
                [
                    {
                        "material_id": "yesterday-material",
                        "material_status": "PAUSED",
                        "stats_info": {"stat_cost_for_roi2": "80"},
                    }
                ],
                ["yesterday-request"],
            ),
        ]
        service.list_material_report.side_effect = [
            ([], ["today-report-request"]),
            ([], ["yesterday-report-request"]),
        ]
        service.list_control_tasks.return_value = ([], ["control-request"])
        store = MagicMock(config={"database": ":memory:"})
        store.select.return_value = []
        store.execute.side_effect = lambda sql, *_args, **_kwargs: (
            [{"count": 0}] if "COUNT(1) AS count" in str(sql) else []
        )
        store.transaction.return_value.__enter__.return_value = MagicMock()
        with patch(
            "services.official_api_collection.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_collection._count_rows", return_value=0
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ) as patch_state, patch(
            "services.official_api_collection._bulk_upsert_rows"
        ) as bulk_upsert, patch(
            "services.official_api_collection._patch_target_sync_in_transaction"
        ) as patch_atomic_state, patch(
            "services.retargeting_rule_runner.request_retargeting_rule_evaluation"
        ):
            result = collect_target(target, db=store)
        self.assertTrue(result["success"])
        self.assertEqual(1, service.list_plan_materials.call_count)
        service.list_material_report.assert_not_called()
        state = patch_state.call_args.kwargs["capability_updates"]
        self.assertTrue(state["material_sync_complete"])
        self.assertNotIn("material_backfill_state", state)
        self.assertNotIn("recovery_backfill_date", state)
        self.assertEqual("ok", patch_state.call_args.kwargs["status"])
        self.assertEqual("", patch_state.call_args.kwargs["error"])
        removed = set(patch_atomic_state.call_args.kwargs["capability_remove_keys"])
        self.assertTrue(
            {
                "collection_error_at",
                "collection_error_kind",
                "collection_error_detail",
                "collection_error_endpoint",
                "collection_error_code",
                "collection_error_request_id",
                "collection_retry_seconds",
                "collection_consecutive_failures",
            }.issubset(removed)
        )
        recovery_rows = [
            row
            for call in bulk_upsert.call_args_list
            if len(call.args) >= 3
            and call.args[1] == "pmc_material_metric_snapshot"
            for row in call.args[2]
            if row.get("stat_date") == yesterday
        ]
        self.assertEqual([], recovery_rows)

    def test_official_delivery_ok_material_is_writable(self):
        self.assertTrue(
            _material_is_writable(
                {"material_status": "DELIVERY_OK", "audit_status": "PASS"}
            )
        )

    def test_unknown_material_status_still_fails_closed(self):
        self.assertFalse(
            _material_is_writable(
                {"material_status": "", "audit_status": "PASS"}
            )
        )

    def test_control_task_verification_accepts_omitted_scene_from_filtered_list(self):
        service = Mock()
        service.list_control_tasks.return_value = (
            [
                {
                    "task_id": "1873324404257064",
                    "ad_id": "",
                    "scene": "",
                    "material_ids": ["7643772216392564762"],
                    "budget": 100,
                    "duration": 24,
                }
            ],
            ["req-list"],
        )
        task = _verify_control_task(
            service,
            aavid="1795110974060618",
            ad_id="1859333122962634",
            promotion_scene="product",
            task_id="1873324404257064",
            material_ids=["7643772216392564762"],
            budget=100,
            duration=24,
        )
        self.assertEqual("1873324404257064", task["task_id"])

    def test_control_task_verification_rejects_explicit_wrong_scene(self):
        service = Mock()
        service.list_control_tasks.return_value = (
            [
                {
                    "task_id": "1873324404257064",
                    "scene": "OTHER_SCENE",
                    "material_ids": ["7643772216392564762"],
                    "budget": 100,
                    "duration": 24,
                }
            ],
            ["req-list"],
        )
        with self.assertRaisesRegex(RuntimeError, "不是素材追投"):
            _verify_control_task(
                service,
                aavid="1795110974060618",
                ad_id="1859333122962634",
                promotion_scene="product",
                task_id="1873324404257064",
                material_ids=["7643772216392564762"],
                budget=100,
                duration=24,
            )

    def test_product_topic_drops_live_only_material_metrics(self):
        units = {
            "stat_cost_for_roi2": "0",
            "total_prepay_and_pay_order_roi2": "0",
            "live_show_count_for_roi2_v2": "0",
        }
        self.assertEqual(
            (
                "stat_cost_for_roi2",
                "total_prepay_and_pay_order_roi2",
                "live_show_count_for_roi2_v2",
            ),
            _supported_material_metrics(units),
        )

    def test_unknown_metrics_are_not_sent_to_material_endpoint(self):
        self.assertEqual(
            ("stat_cost_for_roi2",),
            _supported_material_metrics({"stat_cost_for_roi2": "0", "other": "0"}),
        )

    def test_material_list_uses_all_statuses_and_serial_pagination(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        service.list_plan_materials(
            "1001",
            "2001",
            start_date="2026-08-19",
            end_date="2026-08-19",
            fields=["stat_cost_for_roi2"],
        )
        _, query, kwargs = client.last_pages
        self.assertNotIn("material_status", query["filtering"])
        self.assertEqual(1, kwargs["parallel_workers"])

    def test_hot_material_list_requests_only_delivery_ok_and_passed_video(self):
        class _MaterialClient(_CaptureClient):
            def get_all_pages(self, endpoint, query, **kwargs):
                self.last_pages = (endpoint, dict(query), dict(kwargs))
                return [
                    {
                        "material_status": "DELIVERY_OK",
                        "audit_status": "PASS",
                        "material_info": {
                            "material_type": "VIDEO",
                            "video_material": {"material_id": "3001"},
                        },
                    },
                    {
                        "material_status": "DELIVERY_OK",
                        "audit_status": "REJECTED",
                        "material_info": {
                            "material_type": "VIDEO",
                            "video_material": {"material_id": "3002"},
                        },
                    },
                    {
                        "material_status": "DELETED",
                        "audit_status": "PASS",
                        "material_info": {
                            "material_type": "VIDEO",
                            "video_material": {"material_id": "3003"},
                        },
                    },
                ], ["material-page-1"]

        client = _MaterialClient()
        service = QianchuanOfficialApiService(client)
        rows, _ = service.list_plan_materials(
            "1001",
            "2001",
            start_date="2026-08-21",
            end_date="2026-08-21",
            fields=["stat_cost_for_roi2"],
            delivery_only=True,
            parallel_workers=3,
        )
        _, query, kwargs = client.last_pages
        self.assertEqual("DELIVERY_OK", query["filtering"]["material_status"])
        self.assertNotIn("order_field", query)
        self.assertEqual(3, kwargs["parallel_workers"])
        self.assertTrue(kwargs["verify_stability"])
        self.assertEqual(["3001"], [row["material_id"] for row in rows])

    def test_hot_control_list_requests_only_processing_scene2_tasks(self):
        client = _CaptureClient(tasks=[{"id": "3001", "task_status": None}])
        service = QianchuanOfficialApiService(client)
        rows, _ = service.list_control_tasks(
            "1001",
            ad_id="2001",
            marketing_goal="VIDEO_PROM_GOODS",
            start_time="2026-08-14 00:00:00",
            end_time="2026-08-22 23:59:59",
            active_only=True,
        )
        endpoint, query, _ = client.last_pages
        self.assertIn("control_task/list", endpoint)
        self.assertEqual("MATERIAL_ADD_BUDGET", query["scene"])
        self.assertEqual("PROCESSING", query["filtering"]["task_status"])
        self.assertEqual(list(CONTROL_TASK_METRIC_FIELDS), query["fields"])
        self.assertEqual("PROCESSING", rows[0]["status"])
        self.assertEqual("request_filter_inferred", rows[0]["status_source"])
        self.assertTrue(client.last_pages[2]["verify_stability"])
        self.assertEqual(1, client.last_pages[2]["parallel_workers"])
        self.assertEqual("3001", client.last_pages[2]["identity_getter"]({"id": "3001"}))

    def test_unfiltered_control_history_does_not_infer_missing_status(self):
        client = _CaptureClient(tasks=[{"id": "3001", "task_status": None}])
        service = QianchuanOfficialApiService(client)
        rows, _ = service.list_control_tasks(
            "1001",
            ad_id="2001",
            marketing_goal="VIDEO_PROM_GOODS",
            start_time="2026-08-14 00:00:00",
            end_time="2026-08-22 23:59:59",
            active_only=False,
        )
        self.assertEqual("", rows[0]["status"])
        self.assertEqual("missing", rows[0]["status_source"])

    def test_operation_log_pagination_uses_stable_log_identity(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        service.list_operation_logs(
            "1001",
            start_time="2026-09-01 00:00:00",
            end_time="2026-09-02 23:59:59",
        )
        endpoint, _, kwargs = client.last_pages
        self.assertIn("log_search", endpoint)
        self.assertTrue(kwargs["verify_stability"])
        self.assertEqual(1, kwargs["parallel_workers"])
        first = kwargs["identity_getter"](
            {
                "log_id": "log-1",
                "create_time": "2026-09-02 20:34:53",
                "object_id": "2001",
                "content_title": "修改",
                "content_log": [
                    "操作内容：素材追投，ID：3001",
                    "调控状态：调控中 -> 已暂停",
                ],
            }
        )
        same = kwargs["identity_getter"](
            {
                "log_id": "log-1",
                "create_time": "2026-09-02 20:34:53",
                "object_id": "2001",
                "content_title": "修改",
                "content_log": [
                    "操作内容：素材追投，ID：3001",
                    "调控状态：调控中 -> 已暂停",
                ],
            }
        )
        another_task = kwargs["identity_getter"](
            {
                "log_id": "log-1",
                "create_time": "2026-09-02 20:34:53",
                "object_id": "2001",
                "content_title": "修改",
                "content_log": [
                    "操作内容：素材追投，ID：3002",
                    "调控状态：调控中 -> 已暂停",
                ],
            }
        )
        self.assertTrue(first.startswith("log-1:"))
        self.assertEqual(first, same)
        self.assertNotEqual(first, another_task)

    def test_operation_log_page_accepts_shared_log_id_for_distinct_tasks(self):
        class _SharedLogClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))

            def get(self, endpoint, query=None, *, advertiser_id=""):
                rows = [
                    {
                        "log_id": "shared-log",
                        "create_time": "2026-09-02 20:34:53",
                        "object_id": "2001",
                        "content_title": "修改",
                        "content_log": [
                            f"操作内容：素材追投，ID：{task_id}",
                            "调控状态：调控中 -> 调控手动关闭",
                        ],
                    }
                    for task_id in ("3001", "3002", "3003", "3004")
                ]
                return ApiResponse(
                    data={
                        "list": rows,
                        "page_info": {"total_page": 1, "total_number": 4},
                    },
                    raw={},
                    request_id="shared-request",
                )

        rows, request_ids = QianchuanOfficialApiService(
            _SharedLogClient()
        ).list_operation_logs(
            "1001",
            start_time="2026-09-02 00:00:00",
            end_time="2026-09-02 23:59:59",
            object_type="AD",
            object_id="2001",
        )
        self.assertEqual(4, len(rows))
        self.assertEqual(["shared-request"], request_ids)
        self.assertEqual(
            ["3001", "3002", "3003", "3004"],
            [row["control_task_id"] for row in rows],
        )

    def test_operation_log_page_rejects_exact_composite_duplicate(self):
        class _ExactDuplicateClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))

            def get(self, endpoint, query=None, *, advertiser_id=""):
                row = {
                    "log_id": "shared-log",
                    "create_time": "2026-09-02 20:34:53",
                    "object_id": "2001",
                    "content_title": "修改",
                    "content_log": [
                        "操作内容：素材追投，ID：3001",
                        "调控状态：调控中 -> 已暂停",
                    ],
                }
                return ApiResponse(
                    data={
                        "list": [row, dict(row)],
                        "page_info": {"total_page": 1, "total_number": 2},
                    },
                    raw={},
                    request_id="duplicate-request",
                )

        with self.assertRaisesRegex(ApiRequestError, "重复记录"):
            QianchuanOfficialApiService(
                _ExactDuplicateClient()
            ).list_operation_logs(
                "1001",
                start_time="2026-09-02 00:00:00",
                end_time="2026-09-02 23:59:59",
                object_type="AD",
                object_id="2001",
            )

    def test_filtered_explicit_processing_is_not_unfiltered_resume_proof(self):
        client = _CaptureClient(tasks=[{"id": "3001", "task_status": "PROCESSING"}])
        rows, _ = QianchuanOfficialApiService(client).list_control_tasks(
            "1001",
            ad_id="2001",
            marketing_goal="LIVE_PROM_GOODS",
            start_time="2026-09-01 00:00:00",
            end_time="2026-09-03 23:59:59",
            active_only=True,
        )
        self.assertEqual("PROCESSING", rows[0]["status"])
        self.assertEqual("api_filtered", rows[0]["status_source"])

    def test_inferred_processing_cannot_confirm_a_resumed_cycle(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-inferred-resume-") as root:
            database = os.path.join(root, "cycle.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "pmc_regulation_run",
                {
                    "aavid": "1001",
                    "ad_id": "2001",
                    "target_uid": "target-1",
                    "assist_task_id": "3001",
                    "started_at": "2026-09-02 10:00:00",
                    "ended_at": "2026-09-02 10:00:01",
                    "status": 1,
                },
            )
            store.insert(
                "account_operation_event",
                {
                    "event_uid": "resume-inferred",
                    "aavid": "1001",
                    "ad_id": "2001",
                    "target_uid": "target-1",
                    "source": "qianchuan_open_api",
                    "action_type": "control_resume",
                    "regulate_task_id": "3001",
                    "status": "success",
                    "summary": "调控状态：已暂停 -> 调控中",
                    "occurred_at": "2026-09-02 10:01:00",
                },
            )
            guarded = _guard_control_snapshot_after_confirmed_stop(
                store,
                "target-1",
                {
                    "assist_task_id": "3001",
                    "ad_delivery_type": 0,
                    "ad_delivery_name": "PROCESSING",
                    "task_status_source": "request_filter_inferred",
                    "task_status_observed_at": "2026-09-02 10:02:00",
                    "data_source": "qianchuan_open_api",
                },
                observed_at="2026-09-02 10:02:00",
            )
            self.assertEqual(1, guarded["ad_delivery_type"])
            self.assertEqual("DISABLE", guarded["ad_delivery_name"])

    def test_confirmed_stop_overrides_processing_until_official_resume_event(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-cycle-guard-") as root:
            database = os.path.join(root, "cycle.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "pmc_regulation_run",
                {
                    "aavid": "1001",
                    "ad_id": "2001",
                    "target_uid": "target-1",
                    "assist_task_id": "3001",
                    "started_at": "2026-09-02 10:00:00",
                    "ended_at": "2026-09-02 10:00:01",
                    "status": 1,
                    "execution_state": "confirmed_succeeded",
                },
            )
            snapshot = {
                "assist_task_id": "3001",
                "ad_delivery_type": 0,
                "ad_delivery_name": "PROCESSING",
                "task_status_source": "api",
                "task_status_observed_at": "2026-09-02 10:05:00",
                "data_source": "qianchuan_open_api",
            }
            guarded = _guard_control_snapshot_after_confirmed_stop(
                store,
                "target-1",
                snapshot,
                observed_at="2026-09-02 10:05:00",
            )
            self.assertEqual(1, guarded["ad_delivery_type"])
            self.assertEqual("DISABLE", guarded["ad_delivery_name"])
            self.assertEqual("confirmed", guarded["reconciliation_status"])

            store.insert(
                "account_operation_event",
                {
                    "event_uid": "resume-1",
                    "platform_event_id": "platform-resume-1",
                    "aavid": "1001",
                    "ad_id": "2001",
                    "target_uid": "target-1",
                    "source": "qianchuan_open_api",
                    "action_type": "control_resume",
                    "regulate_task_id": "3001",
                    "status": "success",
                    "summary": "调控状态：已暂停 -> 调控中",
                    "occurred_at": "2026-09-02 10:06:00",
                },
            )
            resumed = _guard_control_snapshot_after_confirmed_stop(
                store,
                "target-1",
                {
                    **snapshot,
                    "task_status_observed_at": "2026-09-02 10:07:00",
                },
                observed_at="2026-09-02 10:07:00",
            )
            self.assertEqual(0, resumed["ad_delivery_type"])
            self.assertEqual("PROCESSING", resumed["ad_delivery_name"])

    def test_final_transaction_guard_blocks_snapshot_read_before_stop(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-control-fence-") as root:
            database = os.path.join(root, "fence.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            stale_snapshot = {
                "assist_task_id": "3001",
                "ad_delivery_type": 0,
                "ad_delivery_name": "PROCESSING",
                "task_status_source": "api",
                "task_status_observed_at": "2026-09-02 10:00:00",
                "data_source": "qianchuan_open_api",
            }
            store.insert(
                "pmc_regulation_run",
                {
                    "aavid": "1001",
                    "ad_id": "2001",
                    "target_uid": "target-1",
                    "assist_task_id": "3001",
                    "started_at": "2026-09-02 10:00:01",
                    "ended_at": "2026-09-02 10:00:02",
                    "status": 1,
                    "execution_state": "confirmed_succeeded",
                },
            )
            with store.transaction() as connection:
                connection.execute("BEGIN IMMEDIATE")
                state = stop_cycle_state(
                    store,
                    "target-1",
                    "3001",
                    assist_row=stale_snapshot,
                    observed_at="2026-09-02 10:00:00",
                    connection=connection,
                )
                guarded = _guard_control_snapshot_after_confirmed_stop(
                    store,
                    "target-1",
                    stale_snapshot,
                    observed_at="2026-09-02 10:00:00",
                    connection=connection,
                    cycle_state=state,
                )
            self.assertEqual(1, guarded["ad_delivery_type"])
            self.assertEqual("DISABLE", guarded["ad_delivery_name"])
            self.assertEqual("api_reconciliation", guarded["task_status_source"])
            self.assertEqual(
                "2026-09-02 10:00:02",
                guarded["task_status_observed_at"],
            )

    def test_material_report_uses_data_endpoint_and_required_video_filter(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        service.list_material_report(
            "1001",
            plan_system="chengfang",
            promotion_scene="live",
            start_date="2026-08-21",
            end_date="2026-08-21",
            metrics=["stat_cost_for_roi2"],
        )
        endpoint, query, kwargs = client.last_pages
        self.assertTrue(endpoint.endswith("/report/uni_promotion/data/get/"))
        self.assertEqual("OVERALL_ROI_LIVE_MATERIAL_VIDEO", query["data_topic"])
        self.assertEqual(
            [{"field": "roi2_material_type_v3", "operator": 7, "values": ["3"]}],
            query["filters"],
        )
        self.assertEqual("2026-08-21 00:00:00", query["start_time"])
        self.assertEqual(200, kwargs["page_size"])

    def test_material_report_uses_exact_required_dimensions_for_all_four_topics(self):
        cases = {
            ("chengfang", "live"): (
                "OVERALL_ROI_LIVE_MATERIAL_VIDEO",
                ["material_id", "roi2_material_video_name"],
            ),
            ("chengfang", "product"): (
                "OVERALL_ROI_PRODUCT_MATERIAL",
                ["material_id", "roi2_material_video_name"],
            ),
            ("global", "live"): (
                "SITE_PROMOTION_POST_DATA_VIDEO",
                [
                    "material_id",
                    "roi2_material_video_name",
                    "roi2_material_video_type",
                ],
            ),
            ("global", "product"): (
                "SITE_PROMOTION_PRODUCT_POST_DATA_VIDEO",
                ["material_id", "roi2_material_video_name"],
            ),
        }
        for (system, scene), (topic, dimensions) in cases.items():
            with self.subTest(plan_system=system, promotion_scene=scene):
                client = _CaptureClient()
                service = QianchuanOfficialApiService(client)
                service.list_material_report(
                    "1001",
                    plan_system=system,
                    promotion_scene=scene,
                    start_date="2026-09-01",
                    end_date="2026-09-01",
                    metrics=["stat_cost_for_roi2"],
                    filter_context=(
                        {
                            "anchor_id": "8001",
                            "aggregate_smart_bid_type": "0",
                            "ecp_app_id": "1",
                        }
                        if (system, scene) == ("global", "live")
                        else None
                    ),
                )
                endpoint, query, kwargs = client.last_pages
                self.assertTrue(endpoint.endswith("/report/uni_promotion/data/get/"))
                self.assertEqual(topic, query["data_topic"])
                self.assertEqual(dimensions, query["dimensions"])
                self.assertEqual(
                    {"material_id", "roi2_material_video_name"},
                    set(query["dimensions"]) & {
                        "material_id",
                        "roi2_material_video_name",
                    },
                )
                self.assertEqual(200, kwargs["page_size"])

    def test_global_live_required_video_type_dimension_is_not_replaced_by_filter(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        service.list_material_report(
            "1001",
            plan_system="global",
            promotion_scene="live",
            start_date="2026-09-01",
            end_date="2026-09-01",
            metrics=["stat_cost_for_roi2"],
            filter_context={
                "anchor_id": "8001",
                "aggregate_smart_bid_type": "0",
                "ecp_app_id": "1",
            },
        )
        _, query, _ = client.last_pages
        self.assertIn("roi2_material_video_type", query["dimensions"])
        self.assertEqual(
            [
                {"field": "anchor_id", "operator": 7, "values": ["8001"]},
                {
                    "field": "aggregate_smart_bid_type",
                    "operator": 7,
                    "values": ["0"],
                },
                {"field": "ecp_app_id", "operator": 7, "values": ["1"]},
            ],
            query["filters"],
        )

    def test_global_live_report_stops_before_api_when_plan_filters_are_missing(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        with self.assertRaisesRegex(ValueError, "缺少计划详情筛选证据"):
            service.list_material_report(
                "1001",
                plan_system="global",
                promotion_scene="live",
                start_date="2026-09-01",
                end_date="2026-09-01",
                metrics=["stat_cost_for_roi2"],
            )
        self.assertFalse(hasattr(client, "last_pages"))

    def test_global_live_report_context_comes_from_official_plan_detail(self):
        context = material_report_filter_context(
            {
                "raw": {
                    "anchor_info": {"anchor_id": 8001},
                    "delivery_setting": {"smart_bid_type": "SMART_BID_CUSTOM"},
                }
            }
        )
        self.assertEqual(
            {
                "anchor_id": "8001",
                "aggregate_smart_bid_type": "0",
                "ecp_app_id": "1",
            },
            context,
        )
        self.assertEqual(
            "7",
            material_report_filter_context(
                {
                    "raw": {
                        "anchor_id": "8002",
                        "smart_bid_type": "SMART_BID_CONSERVATIVE",
                    }
                }
            )["aggregate_smart_bid_type"],
        )

    def test_account_report_cannot_override_plan_scoped_zero_or_missing_metrics(self):
        merged = _merge_material_report(
            [
                {
                    "material_id": "3001",
                    "material_name": "素材1",
                    "stats_info": {"stat_cost_for_roi2": 0},
                }
            ],
            [
                {
                    "material_id": "3001",
                    "stats_info": {
                        "stat_cost_for_roi2": 3820.15,
                        "total_prepay_and_pay_order_roi2": 6.49,
                    },
                }
            ],
        )
        self.assertEqual(0, merged[0]["stats_info"]["stat_cost_for_roi2"])
        self.assertNotIn("total_prepay_and_pay_order_roi2", merged[0]["stats_info"])

    def test_ten_thousand_rows_keep_only_active_passed_materials(self):
        class _LargeMaterialClient(_CaptureClient):
            def get_all_pages(self, endpoint, query, **kwargs):
                rows = []
                for index in range(10_000):
                    active = index < 137
                    rows.append(
                        {
                            "material_status": "DELIVERY_OK" if active else "DELETED",
                            "audit_status": "PASS",
                            "material_info": {
                                "material_type": "VIDEO",
                                "video_material": {"material_id": str(50_000 + index)},
                            },
                        }
                    )
                return rows, ["large-page"]

        rows, _ = QianchuanOfficialApiService(
            _LargeMaterialClient()
        ).list_plan_materials(
            "1001",
            "2001",
            start_date="2026-08-21",
            end_date="2026-08-21",
            delivery_only=True,
            parallel_workers=3,
        )
        self.assertEqual(137, len(rows))
        self.assertTrue(
            all(row["material_status"] == "DELIVERY_OK" for row in rows)
        )

    def test_ten_thousand_active_rows_use_one_native_upsert_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "bulk-active.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            rows = [
                {
                    "aadvid": "1001",
                    "target_uid": "target-bulk",
                    "ad_id": "2001",
                    "material_id": str(70_000 + index),
                    "material_status": 1,
                    "delivery_state": "delivering",
                }
                for index in range(10_000)
            ]
            with store.transaction() as connection:
                written = _bulk_upsert_rows(
                    connection,
                    "pmc_promotion_material_latest",
                    rows,
                    unique_fields=("target_uid", "material_id"),
                )
            self.assertEqual(10_000, written)
            count = store.execute(
                "SELECT COUNT(1) AS count FROM pmc_promotion_material_latest "
                "WHERE target_uid=? AND delivery_state='delivering'",
                ("target-bulk",),
                fetch=True,
            )[0]["count"]
            self.assertEqual(10_000, count)

    def test_report_topic_without_supported_metrics_fails_closed(self):
        now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        target = {
            "target_uid": "target-unsupported",
            "account_uid": "account-unsupported",
            "aadvid": "1001",
            "ad_id": "2001",
            "promotion_scene": "product",
            "plan_system": "global",
            "platform_status": "active",
            "capability": {
                "marketing_goal": "VIDEO_PROM_GOODS",
                "report_metric_units": {"renamed_metric": "3"},
                "report_config_synced_at": now_text,
                "plan_detail_synced_at": now_text,
            },
        }
        with self.assertRaisesRegex(RuntimeError, "未找到可用素材指标"):
            collect_target(target, db=MagicMock(config={"database": ":memory:"}))

    def test_immediate_collection_request_is_deduplicated_and_starts_now(self):
        store = Mock()
        pending = set()
        wake = Mock()
        with patch(
            "services.official_api_collection.start_official_api_collection_background_thread"
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ) as patch_state, patch(
            "services.official_api_collection._ACTIVE_TARGET_UIDS", set()
        ), patch(
            "services.official_api_collection._PENDING_TARGET_UIDS", pending
        ), patch(
            "services.official_api_collection._WAKE", wake
        ):
            result = request_official_api_collection(
                ["target-1", "target-1", ""],
                db=store,
            )
        self.assertEqual(0, result["queued_count"])
        self.assertEqual(1, result["started_count"])
        self.assertEqual(["target-1"], result["target_uids"])
        self.assertEqual({"target-1"}, pending)
        patch_state.assert_called_once()
        wake.set.assert_called_once_with()

    def test_immediate_collection_does_not_duplicate_active_target(self):
        with patch(
            "services.official_api_collection.start_official_api_collection_background_thread"
        ), patch(
            "services.official_api_collection.patch_target_sync_state"
        ) as patch_state, patch(
            "services.official_api_collection._ACTIVE_TARGET_UIDS", {"target-1"}
        ), patch(
            "services.official_api_collection._PENDING_TARGET_UIDS", set()
        ):
            result = request_official_api_collection(["target-1"], db=Mock())
        self.assertEqual(0, result["started_count"])
        self.assertEqual(1, result["already_collecting_count"])
        patch_state.assert_not_called()

    def test_target_due_time_is_per_target_not_per_whole_cycle(self):
        now = datetime.now().replace(microsecond=0)
        self.assertTrue(
            _target_is_due(
                {"next_due_at": (now - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")},
                now=now,
            )
        )
        self.assertFalse(
            _target_is_due(
                {"next_due_at": (now + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")},
                now=now,
            )
        )

    def test_collection_cycle_runs_accounts_concurrently_and_contains_failure(self):
        targets = [{"target_uid": f"target-{index}"} for index in range(4)]
        active = 0
        max_active = 0
        lock = threading.Lock()

        def collect_one(target, *, db, interval_seconds, independent_controls=False):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.03)
                if target["target_uid"] == "target-2":
                    raise RuntimeError("isolated target failure")
                return {"success": True, "target_uid": target["target_uid"]}
            finally:
                with lock:
                    active -= 1

        with patch(
            "services.official_api_collection.schedulable_promotion_targets",
            return_value=targets,
        ), patch(
            "services.official_api_collection._collect_target_safely",
            side_effect=collect_one,
        ), patch(
            "services.official_api_collection.refresh_monitor_capacity"
        ):
            result = run_collection_cycle(
                db=Mock(config={"database": ":memory:"}),
                target_uids=[row["target_uid"] for row in targets],
                max_workers=2,
            )

        self.assertFalse(result["success"])
        self.assertEqual(4, result["target_count"])
        self.assertEqual(2, result["worker_count"])
        self.assertEqual(2, max_active)
        self.assertEqual(
            {"target-0", "target-1", "target-2", "target-3"},
            {row["target_uid"] for row in result["results"]},
        )

    def test_periodic_collection_submits_only_due_targets(self):
        now = datetime.now().replace(microsecond=0)
        targets = [
            {
                "target_uid": "due",
                "next_due_at": (now - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
            },
            {
                "target_uid": "later",
                "next_due_at": (now + timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S"),
            },
        ]
        with patch(
            "services.official_api_collection.schedulable_promotion_targets",
            return_value=targets,
        ), patch(
            "services.official_api_collection._collect_target_safely",
            return_value={"success": True, "target_uid": "due"},
        ) as collect_one, patch(
            "services.official_api_collection.refresh_monitor_capacity"
        ):
            result = run_collection_cycle(
                db=Mock(config={"database": ":memory:"}),
                max_workers=3,
            )
        self.assertEqual(1, result["target_count"])
        self.assertEqual("due", collect_one.call_args.args[0]["target_uid"])

    def test_periodic_collection_uses_one_wave_batches_for_prompt_new_work(self):
        targets = [
            {"target_uid": "account-a-1", "aadvid": "account-a"},
            {"target_uid": "account-a-2", "aadvid": "account-a"},
            {"target_uid": "account-a-3", "aadvid": "account-a"},
            {"target_uid": "account-b-1", "aadvid": "account-b"},
            {"target_uid": "account-c-1", "aadvid": "account-c"},
        ]
        with patch(
            "services.official_api_collection.schedulable_promotion_targets",
            return_value=targets,
        ), patch(
            "services.official_api_collection._target_is_due",
            return_value=True,
        ), patch(
            "services.official_api_collection._collect_target_safely",
            side_effect=lambda target, **_: {
                "success": True,
                "target_uid": target["target_uid"],
            },
        ) as collect_one, patch(
            "services.official_api_collection.refresh_monitor_capacity"
        ):
            result = run_collection_cycle(
                db=Mock(config={"database": ":memory:"}),
                max_workers=3,
                max_batch_size=3,
            )
        self.assertEqual(3, result["target_count"])
        self.assertEqual(3, collect_one.call_count)
        self.assertEqual(
            ["account-a-1", "account-b-1", "account-c-1"],
            [row["target_uid"] for row in result["results"]],
        )

    @patch("services.official_api_collection.collection_lifecycle.resource_pressure", return_value={"critical": False})
    def test_rate_limit_failure_is_isolated_and_retried_early(self, _resource_pressure):
        store = Mock()
        _reset_adaptive_collection_state_for_tests()
        try:
            with patch(
                "services.official_api_collection._ACTIVE_TARGET_UIDS", set()
            ), patch(
                "services.official_api_collection.collect_target",
                side_effect=ApiRateLimitError("rate limited"),
            ) as collect_one, patch(
                "services.official_api_collection.patch_target_sync_state"
            ) as patch_state, patch(
                "services.official_api_collection._set_retry_due"
            ) as set_retry:
                result = _collect_target_safely(
                    {
                        "target_uid": "rate-limited-target",
                        "aadvid": "account-rate-limited",
                    },
                    db=store,
                    interval_seconds=300,
                )
                deferred = _collect_target_safely(
                    {
                        "target_uid": "same-account-next-target",
                        "aadvid": "account-rate-limited",
                    },
                    db=store,
                    interval_seconds=300,
                )
            self.assertFalse(result["success"])
            self.assertEqual(120, result["retry_seconds"])
            self.assertEqual("rate_limited", patch_state.call_args_list[1].kwargs["status"])
            self.assertTrue(deferred["deferred"])
            self.assertEqual("account_backoff", deferred["error_kind"])
            self.assertEqual(1, collect_one.call_count)
            self.assertEqual(2, set_retry.call_count)
            set_retry.assert_any_call(
                "rate-limited-target",
                delay_seconds=120,
                db=store,
            )
        finally:
            _reset_adaptive_collection_state_for_tests()

    @patch("services.official_api_collection.collection_lifecycle.resource_pressure", return_value={"critical": False})
    def test_repeated_rate_limit_uses_exponential_account_backoff(self, _resource_pressure):
        store = Mock()
        _reset_adaptive_collection_state_for_tests()
        try:
            with patch(
                "services.official_api_collection._ACTIVE_TARGET_UIDS", set()
            ), patch(
                "services.official_api_collection.collect_target",
                side_effect=ApiRateLimitError("rate limited again"),
            ), patch(
                "services.official_api_collection.patch_target_sync_state"
            ), patch(
                "services.official_api_collection._set_retry_due"
            ):
                result = _collect_target_safely(
                    {
                        "target_uid": "repeated-rate-limit",
                        "aadvid": "account-repeated-rate-limit",
                        "capability": {"collection_consecutive_failures": 1},
                    },
                    db=store,
                    interval_seconds=300,
                )
            self.assertEqual(240, result["retry_seconds"])
        finally:
            _reset_adaptive_collection_state_for_tests()


    def test_critical_memory_prevents_collection_before_account_rate_limit(self):
        _reset_adaptive_collection_state_for_tests()
        try:
            with patch("services.official_api_collection.collection_lifecycle.resource_pressure",
                       return_value={"critical": True, "commit_percent": 99}), patch(
                "services.official_api_collection._ACTIVE_TARGET_UIDS", set()
            ), patch("services.official_api_collection.collect_target") as collect_one, patch(
                "services.official_api_collection.patch_target_sync_state"
            ) as patch_state:
                result = _collect_target_safely(
                    {"target_uid": "memory-pressure-target", "aadvid": "memory-account"},
                    db=Mock(config={"database": ":memory:"}), interval_seconds=300)
            self.assertEqual("resource_pressure", result["error_kind"])
            self.assertEqual(30, result["retry_seconds"])
            self.assertTrue(result["deferred"])
            collect_one.assert_not_called()
            self.assertEqual("resource_pressure", patch_state.call_args.kwargs["status"])
        finally:
            _reset_adaptive_collection_state_for_tests()


class _PublicInfoClient(_CaptureClient):
    def get(self, endpoint, query=None, *, advertiser_id=""):
        self.last_get = (endpoint, dict(query or {}), str(advertiser_id))
        return ApiResponse(
            data=[
                {
                    "advertiser_id": "1782685702496260",
                    "advertiser_name": "松之选专卖店",
                }
            ],
            raw={"code": 0},
            request_id="req-public-info",
        )


class OfficialApiBackendTests(unittest.TestCase):
    @staticmethod
    def _seed_material_retarget_evidence(database, *, data_source="qianchuan_open_api"):
        init_sqlite_schema(database=database)
        store = SQLiteStore(database=database)
        store.insert(
            "qianchuan_account",
            {
                "account_uid": "account-1",
                "owner_username": "owner-a",
                "aavid": "10001",
                "account_name": "test",
            },
        )
        store.insert(
            "promotion_target",
            {
                "target_uid": "target-1",
                "account_uid": "account-1",
                "aadvid": "10001",
                "ad_id": "20002",
                "promotion_scene": "live",
                "plan_system": "global",
            },
        )
        store.insert(
            "pmc_roi2_assist_task",
            {
                "assist_task_id": "30003",
                "aadvid": "10001",
                "account_uid": "account-1",
                "ad_id": "20002",
                "target_uid": "target-1",
                "promotion_scene": "live",
                "plan_system": "global",
                "data_source": data_source,
            },
        )
        return store

    def test_cached_material_retarget_evidence_uses_exact_owner_chain(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-stop-evidence-") as root:
            database = os.path.join(root, "evidence.db")
            store = self._seed_material_retarget_evidence(database)
            with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "OWNER-A"}), patch(
                "utils.sqlite_store.DB_FILE", database
            ):
                self.assertTrue(
                    _cached_material_retarget_evidence(
                        aavid="10001", ad_id="20002", task_id="30003"
                    )
                )
                for kwargs in (
                    {"aavid": "99999", "ad_id": "20002", "task_id": "30003"},
                    {"aavid": "10001", "ad_id": "99999", "task_id": "30003"},
                    {"aavid": "10001", "ad_id": "20002", "task_id": "99999"},
                ):
                    with self.subTest(**kwargs):
                        self.assertFalse(_cached_material_retarget_evidence(**kwargs))
            with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-b"}), patch(
                "utils.sqlite_store.DB_FILE", database
            ):
                self.assertFalse(
                    _cached_material_retarget_evidence(
                        aavid="10001", ad_id="20002", task_id="30003"
                    )
                )
            store.execute(
                "UPDATE pmc_roi2_assist_task SET data_source='browser_legacy'"
            )
            with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-a"}), patch(
                "utils.sqlite_store.DB_FILE", database
            ):
                self.assertFalse(
                    _cached_material_retarget_evidence(
                        aavid="10001", ad_id="20002", task_id="30003"
                    )
                )

    def test_cached_material_retarget_evidence_rejects_stale_record(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-stop-stale-") as root:
            database = os.path.join(root, "evidence.db")
            store = self._seed_material_retarget_evidence(database)
            store.execute(
                "UPDATE pmc_roi2_assist_task SET updated_at=?",
                ((datetime.now() - timedelta(minutes=11)).strftime("%Y-%m-%d %H:%M:%S"),),
            )
            with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-a"}), patch(
                "utils.sqlite_store.DB_FILE", database
            ):
                self.assertFalse(
                    _cached_material_retarget_evidence(
                        aavid="10001", ad_id="20002", task_id="30003"
                    )
                )

    def test_cached_material_retarget_evidence_surfaces_query_failure(self):
        with patch.dict(os.environ, {"QCSCKP_SESSION_OWNER": "owner-a"}), patch(
            "utils.sqlite_store.SQLiteStore.execute",
            side_effect=RuntimeError("broken schema"),
        ):
            with self.assertRaisesRegex(
                _MaterialRetargetEvidenceCheckError, "场景证据查询失败"
            ):
                _cached_material_retarget_evidence(
                    aavid="10001", ad_id="20002", task_id="30003"
                )

    def test_stop_missing_scene_with_fresh_evidence_submits_once(self):
        service = Mock()
        service.update_control_status.return_value = ApiResponse(
            data={}, raw={"code": 0}, request_id="req-stop", request_uid="write-stop"
        )
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan", return_value={}
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={"task_id": "30003", "status": "PROCESSING"},
        ), patch(
            "services.official_api_execution._cached_material_retarget_evidence",
            return_value=True,
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            return_value=({}, True),
        ), patch(
            "services.official_api_reconciliation.enqueue_execution_reconciliation"
        ), patch(
            "services.official_api_reconciliation.start_official_api_reconciliation_background_thread"
        ):
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="global",
                    execution_uid="stop-missing-scene",
                )
            )
        self.assertTrue(result.success)
        self.assertEqual("submitted_verifying", result.step)
        service.update_control_status.assert_called_once()

    def test_stop_evidence_check_failure_is_distinct_and_never_submits(self):
        service = Mock()
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan", return_value={}
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={"task_id": "30003", "status": "PROCESSING"},
        ), patch(
            "services.official_api_execution._cached_material_retarget_evidence",
            side_effect=_MaterialRetargetEvidenceCheckError("broken schema"),
        ):
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="global",
                    execution_uid="stop-evidence-error",
                )
            )
        self.assertFalse(result.success)
        self.assertIn("场景证据校验异常", result.message)
        service.update_control_status.assert_not_called()

    def test_stop_missing_scene_without_fresh_evidence_never_submits(self):
        service = Mock()
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan", return_value={}
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={"task_id": "30003", "status": "PROCESSING"},
        ), patch(
            "services.official_api_execution._cached_material_retarget_evidence",
            return_value=False,
        ):
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="global",
                    execution_uid="stop-missing-evidence",
                )
            )
        self.assertFalse(result.success)
        self.assertIn("10分钟内的素材追投记录", result.message)
        service.update_control_status.assert_not_called()

    def test_stop_explicit_wrong_scene_never_submits(self):
        service = Mock()
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan", return_value={}
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={
                "task_id": "30003",
                "scene": "OTHER_SCENE",
                "status": "PROCESSING",
            },
        ):
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="global",
                    execution_uid="stop-wrong-scene",
                )
            )
        self.assertFalse(result.success)
        self.assertIn("不是素材追投调控任务", result.message)
        service.update_control_status.assert_not_called()

    def test_stop_rate_limit_does_not_retry_without_new_confirmation(self):
        service = Mock()
        def reject_once(*args, before_send, **kwargs):
            before_send()
            raise ApiRateLimitError("rate limited", retry_after=1)
        service.update_control_status.side_effect = reject_once
        runner = OfficialApiRegulationStopService()

        async def no_sleep(_seconds):
            return None

        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan",
            return_value={},
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={
                "task_id": "30003",
                "scene": "MATERIAL_ADD_BUDGET",
                "status": "PROCESSING",
            },
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            return_value=({}, True),
        ), patch(
            "services.official_api_reconciliation.enqueue_execution_reconciliation"
        ), patch(
            "services.official_api_reconciliation.start_official_api_reconciliation_background_thread"
        ), patch(
            "services.official_api_execution.asyncio.sleep",
            side_effect=no_sleep,
        ) as sleep, patch(
            "services.official_api_reconciliation.record_execution_submission_phase"
        ) as finish:
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="chengfang",
                    execution_uid="stop-retry-1",
                )
            )
        self.assertFalse(result.success)
        self.assertEqual("official_api", result.step)
        self.assertEqual(1, service.update_control_status.call_count)
        sleep.assert_not_called()
        finish.assert_called_once()

    def test_same_stop_cycle_reservation_allows_only_one_post(self):
        service = Mock()
        service.update_control_status.return_value = ApiResponse(
            data={}, raw={"code": 0}, request_id="req-stop", request_uid="write-stop"
        )
        posts = []
        def submit(*args, before_send, **kwargs):
            before_send()
            posts.append(args)
            return service.update_control_status.return_value
        service.update_control_status.side_effect = submit
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan", return_value={}
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={
                "task_id": "30003",
                "scene": "MATERIAL_ADD_BUDGET",
                "status": "PROCESSING",
            },
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            side_effect=[({}, True), ({"status": "verifying"}, False)],
        ), patch(
            "services.official_api_reconciliation.enqueue_execution_reconciliation"
        ), patch(
            "services.official_api_reconciliation.start_official_api_reconciliation_background_thread"
        ):
            first = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    execution_uid="shared-cycle-key",
                    control_cycle_key="cycle-1",
                )
            )
            second = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    execution_uid="shared-cycle-key",
                    control_cycle_key="cycle-1",
                )
            )
        self.assertEqual("submitted_verifying", first.step)
        self.assertEqual("verifying", second.step)
        self.assertEqual(1, len(posts))

    def test_confirmed_failure_retry_requires_new_user_confirmed_attempt(self):
        with tempfile.TemporaryDirectory(prefix="qcsckp-stop-retry-") as root:
            database = os.path.join(root, "retry.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "failed-stop-1",
                    "account_username": "owner-a",
                    "task_uid": "card-1",
                    "action_type": "stop",
                    "idempotency_key": "base-cycle",
                    "status": "confirmed_failed",
                },
            )
            with patch(
                "services.official_api_reconciliation.current_session_owner",
                return_value="owner-a",
            ):
                self.assertEqual(
                    "base-cycle",
                    resolve_stop_idempotency_key(
                        "base-cycle",
                        allow_confirmed_failed_retry=False,
                        db=store,
                    ),
                )
                self.assertEqual(
                    "base-cycle:attempt:2",
                    resolve_stop_idempotency_key(
                        "base-cycle",
                        allow_confirmed_failed_retry=True,
                        db=store,
                    ),
                )
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "unknown-stop-2",
                    "account_username": "owner-a",
                    "task_uid": "card-2",
                    "action_type": "stop",
                    "idempotency_key": "base-cycle:attempt:2",
                    "status": "unknown_requires_review",
                },
            )
            with patch(
                "services.official_api_reconciliation.current_session_owner",
                return_value="owner-a",
            ):
                self.assertEqual(
                    "base-cycle",
                    resolve_stop_idempotency_key(
                        "base-cycle",
                        allow_confirmed_failed_retry=True,
                        db=store,
                    ),
                )

    def test_stop_deterministic_failure_is_not_retried(self):
        service = Mock()
        service.update_control_status.side_effect = ApiRequestError(
            "invalid parameter",
            code="400154",
            request_id="req-invalid-stop",
        )
        runner = OfficialApiRegulationStopService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan",
            return_value={},
        ), patch(
            "services.official_api_execution._find_control_task",
            return_value={
                "task_id": "30003",
                "scene": "MATERIAL_ADD_BUDGET",
                "status": "PROCESSING",
            },
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            return_value=({}, True),
        ), patch(
            "services.official_api_reconciliation.finish_execution_intent"
        ):
            result = asyncio.run(
                runner.run(
                    aavid=10001,
                    ad_id=20002,
                    assist_task_id="30003",
                    stop_action="pause",
                    promotion_scene="live",
                    plan_system="chengfang",
                    execution_uid="stop-fail-1",
                )
            )
        self.assertFalse(result.success)
        self.assertIn("400154", result.message)
        self.assertEqual(1, service.update_control_status.call_count)

    def test_auto_stop_reconciliation_sends_terminal_notification(self):
        with tempfile.TemporaryDirectory() as temp:
            database = os.path.join(temp, "auto-stop-reconcile.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "pmc_roi2_assist_task",
                {
                    "assist_task_id": "30003",
                    "aadvid": "10001",
                    "ad_id": "20002",
                    "target_uid": "target-stop",
                    "ad_delivery_type": 0,
                    "ad_delivery_name": "PROCESSING",
                    "data_source": "qianchuan_open_api",
                },
            )
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "stop-recon-1",
                    "account_username": "stop-owner",
                    "task_uid": "auto-stop-execution",
                    "action_type": "stop",
                    "aavid": "10001",
                    "ad_id": "20002",
                    "control_task_id": "30003",
                    "idempotency_key": "auto-stop-execution",
                    "status": "verifying",
                    "lease_owner": "lease-1",
                    "fencing_token": 1,
                    "payload_json": json.dumps(
                        {
                            "promotion_scene": "live",
                            "expected_status": "PAUSE",
                            "execution_uid": "auto-stop-execution",
                        }
                    ),
                },
            )
            row = store.select_one(
                "execution_reconciliation",
                where={"reconciliation_uid": "stop-recon-1"},
            )
            with patch(
                "services.official_api_reconciliation._notify_reconciled_auto_stop"
            ) as notify:
                changed = _finish(
                    store,
                    row,
                    status="confirmed_succeeded",
                    verified={"task_id": "30003", "status": "DISABLE"},
                )
            self.assertTrue(changed)
            notify.assert_called_once()
            self.assertEqual(
                "confirmed_succeeded",
                notify.call_args.kwargs["status"],
            )
            stopped = store.select_one(
                "pmc_roi2_assist_task",
                where={"target_uid": "target-stop", "assist_task_id": "30003"},
            )
            self.assertEqual(1, stopped["ad_delivery_type"])
            self.assertEqual("DISABLE", stopped["ad_delivery_name"])
            self.assertEqual("confirmed", stopped["reconciliation_status"])
            reconciliation = store.select_one(
                "execution_reconciliation",
                where={"reconciliation_uid": "stop-recon-1"},
            )
            self.assertEqual("sent", reconciliation["card_update_state"])

    def test_auto_stop_notification_contains_final_evidence(self):
        store = Mock()
        store.execute.return_value = []
        store.select_one.return_value = {}
        with patch(
            "services.regulation_rule_runner._send_auto_stop_result_notification"
        ) as send:
            _notify_reconciled_auto_stop(
                store,
                {
                    "aavid": "10001",
                    "ad_id": "20002",
                    "control_task_id": "30003",
                    "account_username": "owner",
                    "request_id": "request-stop-1",
                    "task_uid": "auto-stop-1",
                },
                {"expected_status": "PAUSE", "promotion_scene": "live"},
                status="confirmed_succeeded",
                verified={"status": "DISABLE"},
                submitted_at="2026-09-02 10:00:00",
                confirmed_at="2026-09-02 10:00:03",
                verification_duration_seconds=3,
            )
        kwargs = send.call_args.kwargs
        self.assertEqual("DISABLE", kwargs["platform_status"])
        self.assertEqual("request-stop-1", kwargs["request_id"])
        self.assertEqual(3, kwargs["verification_duration_seconds"])
        self.assertEqual("auto-stop-1", kwargs["delivery_task_uid"])

    def test_stop_reconciliation_preserves_natural_expiry(self):
        with tempfile.TemporaryDirectory() as temp:
            database = os.path.join(temp, "natural-stop.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "pmc_roi2_assist_task",
                {
                    "assist_task_id": "30003",
                    "aadvid": "10001",
                    "ad_id": "20002",
                    "target_uid": "target-stop",
                    "ad_delivery_type": 0,
                    "ad_delivery_name": "PROCESSING",
                    "data_source": "qianchuan_open_api",
                },
            )
            store.insert(
                "pmc_regulation_run",
                {
                    "aavid": "10001",
                    "ad_id": "20002",
                    "target_uid": "target-stop",
                    "assist_task_id": "30003",
                    "started_at": "2026-09-02 10:00:00",
                    "ended_at": "2026-09-02 10:00:01",
                    "status": -1,
                    "step": "submitted_verifying",
                    "execution_uid": "natural-stop-execution",
                    "execution_state": "submitted_verifying",
                },
            )
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "natural-stop-recon",
                    "account_username": "stop-owner",
                    "task_uid": "natural-stop-execution",
                    "action_type": "stop",
                    "aavid": "10001",
                    "ad_id": "20002",
                    "control_task_id": "30003",
                    "idempotency_key": "natural-stop-execution",
                    "status": "verifying",
                    "lease_owner": "lease-1",
                    "fencing_token": 1,
                    "payload_json": json.dumps(
                        {
                            "execution_uid": "natural-stop-execution",
                            "expected_status": "PAUSE",
                        }
                    ),
                },
            )
            row = store.select_one(
                "execution_reconciliation",
                where={"reconciliation_uid": "natural-stop-recon"},
            )
            with patch(
                "services.official_api_reconciliation._notify_reconciled_auto_stop"
            ):
                self.assertTrue(
                    _finish(
                        store,
                        row,
                        status="confirmed_succeeded",
                        verified={"task_id": "30003", "status": "OFFLINE_TIME"},
                    )
                )
            task = store.select_one(
                "pmc_roi2_assist_task",
                where={"target_uid": "target-stop", "assist_task_id": "30003"},
            )
            run = store.select_one(
                "pmc_regulation_run",
                where={"execution_uid": "natural-stop-execution"},
            )
            self.assertEqual("OFFLINE_TIME", task["ad_delivery_name"])
            self.assertEqual("api", task["task_status_source"])
            self.assertEqual(2, run["status"])
            self.assertEqual("terminal_natural", run["step"])

    def test_stop_reconciliation_passes_final_status_request_id_and_timing_to_card(self):
        with tempfile.TemporaryDirectory() as temp:
            database = os.path.join(temp, "stop-card-reconcile.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "local_retarget_task",
                {
                    "task_uid": "stop-card-1",
                    "account_username": "stop-owner",
                    "action_type": "stop",
                    "status": "verifying",
                    "action_nonce": "nonce-stop-card-1",
                    "payload_json": "{}",
                    "expires_at": "2026-09-02 18:00:00",
                },
            )
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "stop-card-recon-1",
                    "account_username": "stop-owner",
                    "task_uid": "stop-card-1",
                    "action_type": "stop",
                    "aavid": "10001",
                    "ad_id": "20002",
                    "control_task_id": "30003",
                    "request_id": "request-stop-1",
                    "idempotency_key": "stop-card-recon-1",
                    "status": "verifying",
                    "lease_owner": "lease-1",
                    "fencing_token": 1,
                    "payload_json": json.dumps(
                        {
                            "promotion_scene": "live",
                            "expected_status": "PAUSE",
                            "execution_uid": "stop-card-recon-1",
                        }
                    ),
                },
            )
            row = store.select_one(
                "execution_reconciliation",
                where={"reconciliation_uid": "stop-card-recon-1"},
            )
            with patch(
                "services.local_feishu_bridge.finalize_reconciled_local_task"
            ) as finalize:
                changed = _finish(
                    store,
                    row,
                    status="confirmed_succeeded",
                    verified={"task_id": "30003", "status": "DISABLE"},
                )
            self.assertTrue(changed)
            result = finalize.call_args.kwargs["result"]
            self.assertEqual("DISABLE", result["platform_status"])
            self.assertEqual("request-stop-1", result["request_id"])
            self.assertTrue(result["submitted_at"])
            self.assertTrue(result["confirmed_at"])
            self.assertIsNotNone(result["verification_duration_seconds"])

    def test_reconciliation_repairs_legacy_group_uid_without_attempt_suffix(self):
        with tempfile.TemporaryDirectory() as temp:
            database = os.path.join(temp, "legacy-group-reconcile.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            base_uid = "card-1:group:1"
            attempt_uid = base_uid + ":attempt:1"
            store.insert(
                "pmc_retargeting_run",
                {
                    "aavid": "10001",
                    "ad_id": "20002",
                    "material_id": "30003",
                    "started_at": "2026-09-02 14:54:42",
                    "ended_at": "2026-09-02 14:54:47",
                    "status": 1,
                    "step": "submitted_verifying",
                    "message": "核验中",
                    "execution_uid": base_uid,
                    "execution_state": "submitted_verifying",
                },
            )
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "legacy-group-recon-1",
                    "account_username": "owner",
                    "task_uid": "",
                    "action_type": "retarget",
                    "aavid": "10001",
                    "ad_id": "20002",
                    "control_task_id": "40004",
                    "idempotency_key": attempt_uid,
                    "status": "verifying",
                    "lease_owner": "lease-1",
                    "fencing_token": 1,
                    "payload_json": json.dumps(
                        {"execution_uid": attempt_uid}
                    ),
                },
            )
            row = store.select_one(
                "execution_reconciliation",
                where={"reconciliation_uid": "legacy-group-recon-1"},
            )

            changed = _finish(
                store,
                row,
                status="confirmed_succeeded",
                verified={"task_id": "40004", "status": "PROCESSING"},
            )

            self.assertTrue(changed)
            run = store.select_one(
                "pmc_retargeting_run",
                where={"execution_uid": base_uid},
            )
            self.assertEqual("confirmed_succeeded", run["execution_state"])
            self.assertEqual("confirmed_succeeded", run["step"])

    def test_pause_verification_uses_disable_and_recognizes_natural_expiry(self):
        self.assertEqual(
            ("confirmed", "调控任务已暂停，平台状态为 DISABLE"),
            classify_stop_status("PAUSE", "DISABLE"),
        )
        self.assertEqual(
            ("terminal_natural", "调控任务已自然到期"),
            classify_stop_status("PAUSE", "OFFLINE_TIME"),
        )
        self.assertEqual("pending", classify_stop_status("PAUSE", "PROCESSING")[0])

    def test_persisted_token_without_expiry_is_not_trusted_forever(self):
        bundle = AccessTokenBundle(access_token="token", expires_at=0)
        self.assertFalse(bundle.usable())
        self.assertTrue(bundle.usable(allow_non_expiring=True))

    def test_successful_create_is_not_reported_failed_when_list_reconciliation_lags(self):
        service = Mock()
        service.list_plan_materials.return_value = (
            [
                {
                    "material_id": "7643772216392564762",
                    "material_status": "DELIVERY_OK",
                    "audit_status": "PASS",
                }
            ],
            ["req-material"],
        )
        response = ApiResponse(
            data={"task_id": "1873333931211978"},
            raw={"code": 0},
            request_id="req-create",
            request_uid="write-uid",
        )
        def create(*args, before_send, **kwargs):
            before_send()
            return response
        service.create_material_control_task.side_effect = create
        reconcile = Mock()
        runner = OfficialApiRetargetingService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan",
            return_value={},
        ), patch(
            "services.official_api_reconciliation.enqueue_execution_reconciliation",
            reconcile,
        ), patch(
            "services.official_api_execution._existing_reconciliation",
            return_value=None,
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            return_value=({}, True),
        ), patch("services.official_api_reconciliation.start_official_api_reconciliation_background_thread"):
            result = asyncio.run(
                runner.run(
                    aavid=1795110974060618,
                    ad_id=1859333122962634,
                    material_id="7643772216392564762",
                    retargeting={
                        "method": "volume",
                        "volume": {"total_budget_yuan": 100, "duration_hours": 24},
                    },
                    strategy_title="策略 1",
                    promotion_scene="product",
                    plan_system="global",
                    execution_uid="abdcf523-b1d0-45e5-992e-f023ffdc13e9",
                )
            )

        self.assertTrue(result.success)
        self.assertEqual("1873333931211978", result.regulate_task_id)
        self.assertEqual("submitted_verifying", result.step)
        self.assertIn("正在核验", result.message)
        service.create_material_control_task.assert_called_once()
        material_call = service.list_plan_materials.call_args
        self.assertEqual(
            material_call.kwargs["start_date"],
            material_call.kwargs["end_date"],
        )
        self.assertEqual(
            datetime.now().strftime("%Y-%m-%d"),
            material_call.kwargs["start_date"],
        )
        self.assertEqual([], material_call.kwargs["fields"])
        self.assertIs(True, material_call.kwargs["delivery_only"])
        reconcile.assert_called_once()
        call = reconcile.call_args.kwargs
        self.assertEqual("write-uid", call["request_uid"])
        self.assertEqual("req-create", call["request_id"])
        self.assertEqual("1873333931211978", call["control_task_id"])
        self.assertEqual("accepted", call["submission_phase"])
        self.assertEqual("abdcf523-b1d0-45e5-992e-f023ffdc13e9", call["idempotency_key"])
        self.assertEqual(["7643772216392564762"], call["verify_payload"]["material_ids"])
        self.assertEqual("100", call["verify_payload"]["budget"])
        self.assertEqual("24", call["verify_payload"]["duration"])

    def test_create_reconciliation_retries_incomplete_material_list_without_resubmitting(self):
        expected = {
            "task_id": "88",
            "ad_id": "456",
            "scene": "MATERIAL_ADD_BUDGET",
            "material_ids": ["1"],
            "budget": "100",
            "duration": "24",
        }
        with patch(
            "services.official_api_execution._verify_control_task",
            side_effect=[RuntimeError("material list incomplete"), expected],
        ) as verify:
            slept = []
            task = _verify_control_task_eventually(
                object(),
                aavid="123",
                ad_id="456",
                promotion_scene="product",
                task_id="88",
                material_ids=["1"],
                budget="100",
                duration="24",
                retry_delays=(0.25,),
                sleep=slept.append,
            )
        self.assertEqual("88", task["task_id"])
        self.assertEqual([0.25], slept)
        self.assertEqual(2, verify.call_count)

    def test_create_reconciliation_fails_after_bounded_read_only_retries(self):
        with patch(
            "services.official_api_execution._verify_control_task",
            side_effect=RuntimeError("still incomplete"),
        ) as verify:
            with self.assertRaisesRegex(RuntimeError, "still incomplete"):
                _verify_control_task_eventually(
                    object(),
                    retry_delays=(0, 0),
                    sleep=lambda _: None,
                )
        self.assertEqual(3, verify.call_count)

    def test_control_task_name_is_unique_per_feishu_execution_and_stable_for_retry(self):
        fixed = datetime(2026, 8, 12, 23, 36, 8)
        first = _unique_control_task_name(
            "策略 1", "66fda617-8e5e-4cc6-80d7-d206d53a0f79", now=fixed
        )
        retry = _unique_control_task_name(
            "策略 1", "66fda617-8e5e-4cc6-80d7-d206d53a0f79", now=fixed
        )
        second = _unique_control_task_name(
            "策略 1", "dec2bf2b-1e49-415b-96ed-b0bd891c09ac", now=fixed
        )
        self.assertEqual(first, retry)
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"-[0-9a-f]{8}$")
        self.assertLessEqual(len(first), 50)

    def test_control_task_name_uses_user_configured_name_before_unique_marker(self):
        base = _configured_control_task_base_name(
            {"task_name_suffix": "晚间高ROI素材追投"},
            "策略 1",
        )
        task_name = _unique_control_task_name(
            base,
            "66fda617-8e5e-4cc6-80d7-d206d53a0f79",
        )
        self.assertRegex(task_name, r"^晚间高ROI素材追投-[0-9a-f]{8}$")

    def test_control_task_name_falls_back_to_strategy_for_legacy_payload(self):
        self.assertEqual(
            "策略 1",
            _configured_control_task_base_name({}, "策略 1"),
        )

    def test_control_task_name_is_distinct_for_groups_of_same_card(self):
        first = _unique_control_task_name("策略 1", "card-uid:group:1")
        second = _unique_control_task_name("策略 1", "card-uid:group:2")
        self.assertNotEqual(first, second)

    def test_control_task_name_respects_platform_length_limit(self):
        name = _unique_control_task_name(
            "长" * 150, "66fda617-8e5e-4cc6-80d7-d206d53a0f79"
        )
        self.assertEqual(50, len(name))

    def test_control_task_name_without_execution_uid_also_stays_within_limit(self):
        name = _unique_control_task_name(
            "长" * 50,
            None,
            now=datetime(2026, 8, 13, 21, 45, 59, 123456),
        )
        self.assertEqual(50, len(name))
        self.assertRegex(name, r"-[0-9a-f]{8}$")

    def test_report_config_uses_official_data_topics_for_all_four_plan_classes(self):
        cases = {
            ("chengfang", "live"): "OVERALL_ROI_LIVE_MATERIAL_VIDEO",
            ("chengfang", "product"): "OVERALL_ROI_PRODUCT_MATERIAL",
            ("global", "live"): "SITE_PROMOTION_POST_DATA_VIDEO",
            ("global", "product"): "SITE_PROMOTION_PRODUCT_POST_DATA_VIDEO",
        }
        for plan_class, expected_topic in cases.items():
            client = _ReportConfigClient()
            service = QianchuanOfficialApiService(client)
            units, response = service.get_report_config(
                "1854823495704009",
                plan_system=plan_class[0],
                promotion_scene=plan_class[1],
            )
            self.assertEqual([expected_topic], client.last_get[1]["data_topics"])
            self.assertNotIn("marketing_goal", client.last_get[1])
            self.assertEqual("3", units["stat_cost_for_roi2"])
            self.assertEqual("req-report-config", response.request_id)

    @patch("services.qianchuan_open_api.token_provider.urlopen")
    def test_oauth_relay_request_uses_explicit_desktop_user_agent(self, mocked_urlopen):
        class _Response:
            status = 201

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b'{"success":true,"status":"pending"}'

        mocked_urlopen.return_value = _Response()
        status, result = _relay_json_request(
            "/oauth/session",
            {"state": "state-value", "poll_secret": "poll-secret"},
            base_url="https://callback.example.test",
        )
        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(status, 201)
        self.assertTrue(result["success"])
        self.assertEqual(request.get_header("User-agent"), "QCSCKP-Desktop/0.1.49")
        self.assertEqual(request.get_header("Accept"), "application/json")

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_api_credentials_are_saved_without_plaintext_secret(self, _unprotect, _protect):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            status = save_api_credentials("1869344049893595", "secret-value", path)
            self.assertTrue(status["configured"])
            self.assertFalse(status["authorized"])
            self.assertTrue(status["app_secret_saved"])
            with open(path, "r", encoding="utf-8") as handle:
                stored = handle.read()
            self.assertNotIn("secret-value", stored)
            self.assertNotIn("1869344049893595", stored)
            self.assertNotIn("app_secret", stored)

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_license_loss_clears_tokens_but_keeps_app_credentials(self, _unprotect, _protect):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_token_bundle(
                AccessTokenBundle(
                    access_token="access-sensitive",
                    refresh_token="refresh-sensitive",
                    app_id="1869344049893595",
                    app_secret="secret-value",
                    expires_at=time.time() + 3600,
                ),
                path,
            )
            clear_api_tokens_keep_credentials(path)
            bundle = _load_saved_bundle(path)
            self.assertEqual("", bundle.access_token)
            self.assertEqual("", bundle.refresh_token)
            self.assertEqual("1869344049893595", bundle.app_id)
            self.assertEqual("secret-value", bundle.app_secret)

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    def test_new_secret_can_replace_configuration_that_current_user_cannot_decrypt(
        self, _protect
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            with patch(
                "services.qianchuan_open_api.token_provider._unprotect",
                side_effect=lambda raw: raw,
            ):
                save_api_credentials("1869344049893595", "old-secret", path)

            calls = 0

            def fail_once(raw):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ValueError("foreign DPAPI ciphertext")
                return raw

            with patch(
                "services.qianchuan_open_api.token_provider._unprotect",
                side_effect=fail_once,
            ):
                status = save_api_credentials(
                    "1869344049893595", "new-secret", path
                )

            self.assertTrue(status["configured"])
            self.assertTrue(status["app_secret_saved"])

    def test_unreadable_foreign_configuration_returns_reentry_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "format": "qcsckp-oceanengine-token-dpapi-v1",
                        "ciphertext": "Zm9yZWlnbi1jaXBoZXJ0ZXh0",
                    },
                    handle,
                )
            with patch(
                "services.qianchuan_open_api.token_provider._unprotect",
                side_effect=ValueError("foreign DPAPI ciphertext"),
            ):
                status = api_configuration_status(path)

            self.assertFalse(status["configured"])
            self.assertFalse(status["authorized"])
            self.assertTrue(status["requires_reentry"])
            self.assertEqual(
                "unreadable_local_encryption", status["configuration_error"]
            )

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_begin_authorization_uses_saved_app_and_random_state(self, _unprotect, _protect):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            relay = lambda _endpoint, _payload: (201, {"success": True})
            first = begin_api_authorization(path, relay_request=relay)
            second = begin_api_authorization(path, relay_request=relay)
            self.assertIn("app_id=1869344049893595", first["url"])
            self.assertIn("material_auth=1", first["url"])
            self.assertNotEqual(first["url"], second["url"])
            self.assertTrue(api_configuration_status(path)["authorization_pending"])

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_default_authorization_uses_browser_capture_without_fixed_relay(
        self, _unprotect, _protect
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            auth = begin_api_authorization(path)
            self.assertTrue(auth["state"])
            status = api_configuration_status(path)
            self.assertTrue(status["authorization_pending"])
            self.assertEqual("", status["oauth_callback_url"])
            self.assertEqual("browser_navigation", status["oauth_capture_mode"])
            self.assertTrue(status["oauth_callback_managed_by_platform"])

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._discard_oauth_browser_callback")
    @patch(
        "services.qianchuan_open_api.token_provider._peek_oauth_browser_callback",
        return_value="auth_code=one-time-code&state=state-from-bundle",
    )
    @patch("services.qianchuan_open_api.token_provider.exchange_authorization_code")
    def test_poll_reads_callback_captured_from_authorization_browser(
        self,
        exchange,
        peek,
        discard,
        _unprotect,
        _protect,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            from services.qianchuan_open_api.token_provider import (
                _load_saved_bundle,
                save_token_bundle,
            )

            bundle = _load_saved_bundle(path)
            save_token_bundle(
                AccessTokenBundle(
                    access_token="",
                    app_id=bundle.app_id,
                    app_secret=bundle.app_secret,
                    oauth_state="state-from-bundle",
                    oauth_started_at=time.time(),
                ),
                path,
            )
            result = poll_api_authorization(path)
            self.assertTrue(result["completed"])
            peek.assert_called_once_with("state-from-bundle")
            exchange.assert_called_once_with(
                "auth_code=one-time-code&state=state-from-bundle", path,
                owner_username=bundle.owner_username,
            )
            discard.assert_called_once_with("state-from-bundle")

    def test_browser_capture_only_accepts_matching_state(self):
        valid = _oauth_callback_query(
            "expected-state",
            "https://user.example/callback?auth_code=one-time-code&state=expected-state",
        )
        wrong = _oauth_callback_query(
            "expected-state",
            "https://user.example/callback?auth_code=one-time-code&state=wrong-state",
        )
        self.assertIn("auth_code=one-time-code", valid)
        self.assertEqual("", wrong)

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_saved_configuration_takes_priority_over_development_token(self, _unprotect, _protect):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"QCSCKP_OE_ACCESS_TOKEN": "old-development-token"}
        ):
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            provider = DefaultTokenProvider()
            provider._dpapi = DpapiTokenProvider(path)
            with self.assertRaises(Exception):
                provider.get_token()

    @patch("services.qianchuan_open_api.token_provider.urlopen")
    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_authorization_callback_requires_matching_state(
        self, _unprotect, _protect, mocked_urlopen
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            auth = begin_api_authorization(
                path,
                relay_request=lambda _endpoint, _payload: (201, {"success": True}),
            )
            state = auth["url"].split("state=", 1)[1].split("&", 1)[0]
            with self.assertRaises(Exception):
                exchange_authorization_code(
                    "https://callback.invalid/?auth_code=valid-code&state=wrong",
                    path,
                )
            mocked_urlopen.assert_not_called()

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_authorization_code_exchange_uses_official_form_fields(
        self, _unprotect, _protect
    ):
        class _Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "code": 0,
                        "data": {
                            "access_token": "access-value",
                            "refresh_token": "refresh-value",
                            "expires_in": 86400,
                        },
                    }
                ).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            auth = begin_api_authorization(
                path,
                relay_request=lambda _endpoint, _payload: (201, {"success": True}),
            )
            state = auth["url"].split("state=", 1)[1].split("&", 1)[0]
            with patch(
                "services.qianchuan_open_api.token_provider.urlopen",
                return_value=_Response(),
            ) as mocked:
                exchange_authorization_code(
                    f"auth_code=one-time-code&state={state}",
                    path,
                )
            request = mocked.call_args.args[0]
            form = request.data.decode("utf-8")
            self.assertIn("auth_code=one-time-code", form)
            self.assertIn("app_id=1869344049893595", form)
            self.assertIn("secret=secret-value", form)
            self.assertNotIn("grant_type", form)

    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_poll_authorization_waits_without_exposing_credentials(self, _unprotect, _protect):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            captured = []

            def relay(endpoint, payload):
                captured.append((endpoint, dict(payload)))
                if endpoint == "/oauth/session":
                    return 201, {"success": True}
                return 202, {"success": True, "status": "pending"}

            begin_api_authorization(path, relay_request=relay)
            result = poll_api_authorization(path, relay_request=relay)
            self.assertFalse(result["completed"])
            poll_payload = captured[-1][1]
            self.assertNotIn("app_id", poll_payload)
            self.assertNotIn("app_secret", poll_payload)
            self.assertNotIn("secret-value", json.dumps(captured))

    @patch("services.qianchuan_open_api.token_provider.exchange_authorization_code")
    @patch("services.qianchuan_open_api.token_provider._protect", side_effect=lambda raw: raw)
    @patch("services.qianchuan_open_api.token_provider._unprotect", side_effect=lambda raw: raw)
    def test_poll_authorization_exchanges_ready_code_once(
        self, _unprotect, _protect, mocked_exchange
    ):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "official-api.json")
            save_api_credentials("1869344049893595", "secret-value", path)
            state_box = {}

            def relay(endpoint, payload):
                if endpoint == "/oauth/session":
                    state_box["state"] = payload["state"]
                    return 201, {"success": True}
                return 200, {
                    "success": True,
                    "status": "ready",
                    "state": state_box["state"],
                    "auth_code": "one-time-code",
                }

            begin_api_authorization(path, relay_request=relay)
            result = poll_api_authorization(path, relay_request=relay)
            self.assertTrue(result["completed"])
            mocked_exchange.assert_called_once()
            callback = mocked_exchange.call_args.args[0]
            self.assertIn("auth_code=one-time-code", callback)
            self.assertIn("state=", callback)

    def test_public_info_fills_missing_account_name(self):
        service = QianchuanOfficialApiService(_PublicInfoClient())
        rows = service.list_advertiser_public_info(["1782685702496260"])
        self.assertEqual("松之选专卖店", rows[0]["advertiser_name"])
        self.assertEqual(
            "/open_api/2/advertiser/public_info/",
            service.client.last_get[0],
        )
        self.assertEqual(
            ["1782685702496260"],
            service.client.last_get[1]["advertiser_ids"],
        )

    def test_multi_account_shop_names_are_enriched_from_public_info(self):
        service = QianchuanOfficialApiService(_CaptureClient())
        with patch.object(
            service,
            "list_authorized_accounts",
            return_value=[
                {
                    "advertiser_id": "55192491",
                    "advertiser_name": "店铺主体",
                    "role": "SHOP",
                    "shop_id": "55192491",
                }
            ],
        ), patch.object(
            service,
            "list_shop_advertisers",
            return_value=[
                {"advertiser_id": "10001", "advertiser_name": ""},
                {"advertiser_id": "10002", "advertiser_name": ""},
            ],
        ), patch.object(
            service,
            "list_advertiser_public_info",
            return_value=[
                {"advertiser_id": "10001", "advertiser_name": "账户甲"},
                {"advertiser_id": "10002", "advertiser_name": "账户乙"},
            ],
        ):
            rows, evidence = service.list_business_accounts()
        self.assertEqual(
            {"10001": "账户甲", "10002": "账户乙"},
            {row["advertiser_id"]: row["advertiser_name"] for row in rows},
        )
        self.assertTrue(evidence["account_names_complete"])

    def test_account_refresh_is_queued_while_catalog_worker_is_running(self):
        from services import official_api_catalog as catalog

        worker = unittest.mock.Mock()
        worker.is_alive.return_value = True
        with patch.object(catalog, "_THREAD", worker), patch.object(
            catalog, "_PENDING_ACCOUNT_UIDS", set()
        ), patch.object(catalog, "_PENDING_ALL", False):
            result = catalog.start_official_api_catalog_sync("account-uid-2")
            self.assertTrue(result["queued"])
            self.assertIn("account-uid-2", catalog._PENDING_ACCOUNT_UIDS)

    def test_business_account_chain_is_reused_for_sixty_seconds(self):
        service = QianchuanOfficialApiService(_CaptureClient())
        with patch.object(
            service,
            "list_authorized_accounts",
            return_value=[
                {
                    "advertiser_id": "10001",
                    "advertiser_name": "账户一",
                    "role": "ADVERTISER",
                }
            ],
        ) as load_accounts:
            first, _ = service.list_business_accounts()
            second, _ = service.list_business_accounts()
            self.assertEqual(first, second)
            load_accounts.assert_called_once_with()
            service.clear_business_account_cache()
            service.list_business_accounts()
            self.assertEqual(2, load_accounts.call_count)

    def test_fast_catalog_uses_list_classification_without_plan_detail_requests(self):
        from services import official_api_catalog as catalog

        fake_service = unittest.mock.Mock()
        fake_service.list_business_accounts.return_value = (
            [{"advertiser_id": "10001", "advertiser_name": "测试账户"}],
            {"complete": True},
        )
        fake_service.list_all_plans.return_value = (
            [
                {
                    "aavid": "10001",
                    "ad_id": "20001",
                    "plan_name": "直播全域",
                    "promotion_scene": "live",
                    "plan_system": "global",
                    "marketing_goal": "LIVE_PROM_GOODS",
                    "adlab_scene": "UNI_PROJECT",
                    "platform_status": "active",
                }
            ],
            {"complete": True, "classes": {}},
        )
        account = {
            "aavid": "10001",
            "account_uid": "account-1",
            "account_name": "测试账户",
            "owner_username": "owner",
        }
        captured = []
        with patch.object(catalog, "get_official_api_service", return_value=fake_service), patch.object(
            catalog, "ensure_qianchuan_account"
        ), patch.object(catalog, "list_promotion_targets", return_value=[]), patch.object(
            catalog, "upsert_promotion_target", side_effect=lambda payload, **_kwargs: captured.append(payload) or {"target_uid": "target-1"}
        ), patch("services.qianchuan_accounts.refresh_monitor_capacity"):
            result = catalog._sync_account(account, unittest.mock.Mock())
        self.assertTrue(result["complete"])
        self.assertEqual("global", captured[0]["plan_system"])
        self.assertEqual("live", captured[0]["promotion_scene"])
        self.assertFalse(captured[0]["verification_evidence_fresh"])
        self.assertEqual(1, result["details_deferred"])
        fake_service.get_plan_detail.assert_not_called()

    def test_fast_catalog_preserves_list_status_without_plan_detail_requests(self):
        from services import official_api_catalog as catalog

        fake_service = unittest.mock.Mock()
        fake_service.list_business_accounts.return_value = (
            [{"advertiser_id": "10001", "advertiser_name": "测试账户"}],
            {"complete": True},
        )
        fake_service.list_all_plans.return_value = (
            [{
                "aavid": "10001",
                "ad_id": "20001",
                "plan_name": "商品全域",
                "promotion_scene": "product",
                "plan_system": "global",
                "marketing_goal": "VIDEO_PROM_GOODS",
                "adlab_scene": "UNI_PROJECT",
                "platform_status": "active",
            }],
            {"complete": True, "classes": {}},
        )
        account = {
            "aavid": "10001",
            "account_uid": "account-1",
            "account_name": "测试账户",
            "owner_username": "owner",
        }
        captured = []
        with patch.object(catalog, "get_official_api_service", return_value=fake_service), patch.object(
            catalog, "ensure_qianchuan_account"
        ), patch.object(catalog, "list_promotion_targets", return_value=[]), patch.object(
            catalog,
            "upsert_promotion_target",
            side_effect=lambda payload, **_kwargs: captured.append(payload) or {"target_uid": "target-1"},
        ), patch("services.qianchuan_accounts.refresh_monitor_capacity"):
            result = catalog._sync_account(account, unittest.mock.Mock())
        self.assertTrue(result["complete"])
        self.assertEqual("active", captured[0]["platform_status"])
        fake_service.get_plan_detail.assert_not_called()

    def test_131_plan_fast_catalog_makes_zero_detail_requests(self):
        from services import official_api_catalog as catalog

        fake_service = unittest.mock.Mock()
        fake_service.list_business_accounts.return_value = (
            [{"advertiser_id": "10001", "advertiser_name": "大账户"}],
            {"complete": True},
        )
        plans = [
            {
                "aavid": "10001",
                "ad_id": str(20000 + index),
                "plan_name": f"计划{index}",
                "promotion_scene": "live" if index % 2 else "product",
                "plan_system": "chengfang" if index % 3 == 0 else "global",
                "marketing_goal": "LIVE_PROM_GOODS" if index % 2 else "VIDEO_PROM_GOODS",
                "adlab_scene": "OVERALL_PROJECT" if index % 3 == 0 else "UNI_PROJECT",
                "platform_status": "active",
            }
            for index in range(1, 132)
        ]
        fake_service.list_all_plans.return_value = (
            plans,
            {"complete": True, "classes": {}},
        )
        account = {
            "aavid": "10001",
            "account_uid": "account-1",
            "account_name": "大账户",
            "owner_username": "owner",
        }
        with patch.object(
            catalog, "get_official_api_service", return_value=fake_service
        ), patch.object(catalog, "ensure_qianchuan_account"), patch.object(
            catalog, "list_promotion_targets", return_value=[]
        ), patch.object(
            catalog,
            "upsert_promotion_target",
            side_effect=lambda payload, **_kwargs: {
                "target_uid": "target-" + str(payload["ad_id"])
            },
        ), patch(
            "services.qianchuan_accounts.refresh_monitor_capacity"
        ):
            result = catalog._sync_account(account, unittest.mock.Mock())
        self.assertEqual(131, result["plan_count"])
        self.assertEqual(131, result["details_deferred"])
        fake_service.get_plan_detail.assert_not_called()

    def test_single_shop_account_inherits_official_shop_name(self):
        service = QianchuanOfficialApiService(_CaptureClient())
        with patch.object(
            service,
            "list_authorized_accounts",
            return_value=[
                {
                    "advertiser_id": "55192491",
                    "advertiser_name": "松鲜鲜松之选专卖店",
                    "role": "SHOP",
                    "shop_id": "55192491",
                }
            ],
        ), patch.object(
            service,
            "list_shop_advertisers",
            return_value=[{"advertiser_id": "1782685702496260", "advertiser_name": ""}],
        ):
            rows, evidence = service.list_business_accounts()
        self.assertTrue(evidence["complete"])
        self.assertEqual(rows[0]["advertiser_name"], "松鲜鲜松之选专卖店")

    def test_user_selected_official_account_is_added_and_warmed(self):
        from services.official_api_catalog import add_authorized_account

        fake_service = unittest.mock.Mock()
        fake_service.list_business_accounts.return_value = (
            [
                {
                    "advertiser_id": "1782685702496260",
                    "advertiser_name": "松鲜鲜松之选专卖店",
                }
            ],
            {"complete": True},
        )
        saved = {
            "account_uid": "account-uid-1",
            "aavid": "1782685702496260",
            "account_name": "松鲜鲜松之选专卖店",
        }
        with patch(
            "services.official_api_catalog.get_official_api_service",
            return_value=fake_service,
        ), patch(
            "services.official_api_catalog.ensure_qianchuan_account",
            return_value=saved,
        ) as ensure, patch(
            "services.official_api_catalog.start_official_api_catalog_sync",
            return_value={"success": True, "running": True},
        ) as start_sync:
            result = add_authorized_account("1782685702496260")
        self.assertTrue(result["success"])
        ensure.assert_called_once()
        start_sync.assert_called_once_with("account-uid-1")

    def test_real_oceanengine_collection_keys_are_extracted(self):
        cases = {
            "adv_id_list": [{"adv_id": "123"}],
            "account_list": [{"account_id": "234"}],
            "ad_list": [{"ad_id": "456"}],
            "ad_material_infos": [{"material_info": {"material_type": "VIDEO"}}],
            "material_list": [{"material_id": "789"}],
            "product_list": [{"product_id": "321"}],
            "task_list": [{"task_id": "654"}],
            "log_list": [{"log_id": "987"}],
        }
        for key, expected in cases.items():
            with self.subTest(key=key):
                self.assertEqual(
                    QianchuanOpenApiClient.extract_items({key: expected}),
                    expected,
                )

    def test_real_material_wrapper_is_normalized(self):
        row = {
            "audit_status": "PASS",
            "material_status": "DELIVERY_OK",
            "material_select_type": "CUSTOM",
            "material_info": {
                "material_type": "VIDEO",
                "video_material": {
                    "material_id": 7673039307986386995,
                    "video_id": "video-1",
                    "title": "sample.mp4",
                },
            },
            "product_info": [{"product_id": 1234567890123456789}],
            "stats_info": {"stat_cost_for_roi2": 12.5},
        }
        material = normalize_material(row)
        self.assertEqual("7673039307986386995", material["material_id"])
        self.assertEqual("sample.mp4", material["material_name"])
        self.assertEqual("VIDEO", material["material_type"])
        self.assertEqual(["1234567890123456789"], material["product_ids"])
        self.assertEqual(12.5, material["stats_info"]["stat_cost_for_roi2"])

    def test_shop_advertiser_object_list_is_not_hidden_by_numeric_list(self):
        data = {
            "adv_id_list": [{"adv_id": "1782685702496260", "extra_permission": []}],
            "list": [1782685702496260],
        }
        self.assertEqual(
            QianchuanOpenApiClient.extract_items(data),
            data["adv_id_list"],
        )

    def test_enterprise_operator_is_expanded_to_qianchuan_accounts(self):
        service = QianchuanOfficialApiService(_CaptureClient())
        with patch.object(
            service,
            "list_authorized_accounts",
            return_value=[
                {
                    "advertiser_id": "1858078536393860",
                    "advertiser_name": "企业操作主体",
                    "role": "PLATFORM_ROLE_ENTERPRISE_BP_OPERATOR",
                    "shop_id": "",
                }
            ],
        ), patch.object(
            service,
            "list_enterprise_advertisers",
            return_value=[
                {
                    "advertiser_id": "1854823495704009",
                    "advertiser_name": "企业下千川账户",
                    "role": "QIANCHUAN",
                }
            ],
        ):
            rows, evidence = service.list_business_accounts()
        self.assertEqual(["1854823495704009"], [row["advertiser_id"] for row in rows])
        self.assertTrue(evidence["complete"])
        self.assertEqual("enterprise", evidence["subjects"][0]["type"])
        self.assertEqual(1, evidence["subjects"][0]["resolved"])

    def test_enterprise_account_list_fields_are_normalized(self):
        account = normalize_account(
            {
                "account_id": 1854823495704009,
                "account_name": "扬-YB-6050-直播-唐造女装旗舰店-F6.0",
                "account_type": "QIANCHUAN",
            }
        )
        self.assertEqual("1854823495704009", account["advertiser_id"])
        self.assertEqual(
            "扬-YB-6050-直播-唐造女装旗舰店-F6.0",
            account["advertiser_name"],
        )
        self.assertEqual("QIANCHUAN", account["role"])

    def test_explicit_frequency_message_is_treated_as_rate_limit(self):
        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            sleep=lambda _seconds: None,
        )
        with self.assertRaises(ApiRateLimitError):
            client._raise_api_error(
                {"code": 40100, "message": "System request frequency exceeded"},
                endpoint="/read/",
                http_status=200,
            )

    def test_code_40110_is_treated_as_rate_limit(self):
        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            sleep=lambda _seconds: None,
        )
        with self.assertRaises(ApiRateLimitError):
            client._raise_api_error(
                {"code": 40110, "message": "developer throttled"},
                endpoint="/read/",
                http_status=200,
            )

    def test_code_40100_without_frequency_evidence_is_not_rate_limit(self):
        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            sleep=lambda _seconds: None,
        )
        with self.assertRaises(ApiRequestError) as caught:
            client._raise_api_error(
                {"code": 40100, "message": "downstream dependency error"},
                endpoint="/read/",
                http_status=200,
            )
        self.assertNotIsInstance(caught.exception, ApiRateLimitError)

    def test_generic_rate_word_is_not_enough_to_mark_rate_limit(self):
        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            sleep=lambda _seconds: None,
        )
        with self.assertRaises(ApiRequestError) as caught:
            client._raise_api_error(
                {"code": 50000, "message": "conversion rate field invalid"},
                endpoint="/read/",
                http_status=200,
            )
        self.assertNotIsInstance(caught.exception, ApiRateLimitError)

    def test_shop_advertiser_adv_id_is_normalized_as_long_string(self):
        account = normalize_account({"adv_id": 1782685702496260})
        self.assertEqual(account["advertiser_id"], "1782685702496260")
        self.assertEqual(account["aavid"], "1782685702496260")

    def test_four_plan_classes_are_normalized_from_official_fields(self):
        matrix = {
            ("OVERALL_PROJECT", "LIVE_PROM_GOODS"): ("chengfang", "live"),
            ("OVERALL_PROJECT", "VIDEO_PROM_GOODS"): ("chengfang", "product"),
            ("UNI_PROJECT", "LIVE_PROM_GOODS"): ("global", "live"),
            ("UNI_PROJECT", "VIDEO_PROM_GOODS"): ("global", "product"),
        }
        for (adlab_scene, marketing_goal), expected in matrix.items():
            with self.subTest(adlab_scene=adlab_scene, marketing_goal=marketing_goal):
                plan = normalize_plan(
                    {
                        "ad_id": "9876543210123456789",
                        "adlab_scene": adlab_scene,
                        "marketing_goal": marketing_goal,
                        "status": "ENABLE",
                    },
                    advertiser_id="1234567890123456789",
                )
                self.assertEqual((plan["plan_system"], plan["promotion_scene"]), expected)

    def test_numeric_detail_scene_matches_official_list_scene(self):
        matrix = {
            (1, "LIVE_PROM_GOODS"): ("chengfang", "live"),
            (0, "VIDEO_PROM_GOODS"): ("global", "product"),
        }
        for (adlab_scene, marketing_goal), expected in matrix.items():
            with self.subTest(adlab_scene=adlab_scene):
                plan = normalize_plan(
                    {
                        "ad_id": "9876543210123456789",
                        "adlab_scene": adlab_scene,
                        "marketing_goal": marketing_goal,
                        "status": "DELIVERY_OK",
                    },
                    advertiser_id="1234567890123456789",
                )
                self.assertEqual(expected, (plan["plan_system"], plan["promotion_scene"]))

    def test_official_delivery_status_enums_drive_monitor_eligibility(self):
        expected = {
            "DELIVERY_OK": "active",
            "DISABLE": "paused",
            "SYSTEM_DISABLE": "paused",
            "ROI2_DISABLE": "paused",
            "TIME_DONE": "ended",
        }
        for status, normalized in expected.items():
            with self.subTest(status=status):
                plan = normalize_plan(
                    {
                        "ad_id": "9876543210123456789",
                        "adlab_scene": "UNI_PROJECT",
                        "marketing_goal": "VIDEO_PROM_GOODS",
                        "status": status,
                        "opt_status": "ENABLE",
                    },
                    advertiser_id="1234567890123456789",
                )
                self.assertEqual(normalized, plan["platform_status"])

    def test_enabled_live_plan_can_be_monitored_before_broadcast(self):
        plan = normalize_plan(
            {
                "ad_id": "9876543210123456789",
                "adlab_scene": "OVERALL_PROJECT",
                "marketing_goal": "LIVE_PROM_GOODS",
                "status": "LIVE_ROOM_OFF",
                "opt_status": "ENABLE",
            },
            advertiser_id="1234567890123456789",
        )
        self.assertEqual("waiting_live", plan["platform_status"])
        eligibility = target_eligibility(
            promotion_scene="live",
            plan_system="chengfang",
            platform_status=plan["platform_status"],
            verification_state="verified",
            capability={"retarget_supported": True, "stop_supported": True},
        )
        self.assertTrue(eligibility["monitor_eligible"])
        self.assertFalse(eligibility["retarget_eligible"])
        self.assertFalse(eligibility["stop_eligible"])

    def test_disabled_offline_live_plan_stays_ineligible(self):
        plan = normalize_plan(
            {
                "ad_id": "9876543210123456789",
                "adlab_scene": "UNI_PROJECT",
                "marketing_goal": "LIVE_PROM_GOODS",
                "status": "LIVE_ROOM_OFF",
                "opt_status": "DISABLE",
            },
            advertiser_id="1234567890123456789",
        )
        self.assertEqual("paused", plan["platform_status"])

    def test_plan_list_forwards_explicit_chengfang_scene(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client)
        service.list_plans(
            "1854823495704009",
            marketing_goal="LIVE_PROM_GOODS",
            adlab_scene="OVERALL_PROJECT",
        )
        self.assertEqual("OVERALL_PROJECT", client.last_pages[1]["adlab_scene"])

    def test_all_plan_catalog_queries_four_explicit_classes(self):
        service = QianchuanOfficialApiService(_CaptureClient())
        calls = []
        progress = []

        def fake_list(_advertiser_id, *, marketing_goal, adlab_scene, filtering=None, **_kwargs):
            calls.append((marketing_goal, adlab_scene, (filtering or {}).get("smart_bid_type")))
            return [], [f"req-{len(calls)}"]

        with patch.object(service, "list_plans", side_effect=fake_list):
            rows, evidence = service.list_all_plans(
                "1854823495704009",
                progress_callback=lambda item: progress.append(dict(item)),
            )

        self.assertEqual([], rows)
        self.assertEqual(
            {
                (goal, scene, bid_type)
                for goal, scene in (
                    ("LIVE_PROM_GOODS", "OVERALL_PROJECT"),
                    ("VIDEO_PROM_GOODS", "OVERALL_PROJECT"),
                    ("LIVE_PROM_GOODS", "UNI_PROJECT"),
                    ("VIDEO_PROM_GOODS", "UNI_PROJECT"),
                )
                for bid_type in ("SMART_BID_CUSTOM", "SMART_BID_CONSERVATIVE")
            },
            set(calls),
        )
        self.assertEqual(8, len(calls))
        self.assertEqual(
            {
                "chengfang_live",
                "chengfang_product",
                "global_live",
                "global_product",
            },
            set(evidence["classes"]),
        )
        self.assertTrue(evidence["complete"])
        self.assertEqual(8, len(progress))
        self.assertEqual(0, progress[0]["completed_classes"])
        self.assertEqual(4, progress[-1]["completed_classes"])
        self.assertEqual(4, progress[-1]["class_total"])

    def test_all_plan_catalog_includes_conservative_bid_plans(self):
        # The real endpoint returns only SMART_BID_CUSTOM when the filter is
        # omitted, so a catalog built without it silently drops 放量 plans.
        live_rows = {
            "SMART_BID_CUSTOM": [{"ad_id": 1804998056156301, "name": "控成本计划",
                                  "adlab_scene": "UNI_PROJECT", "marketing_goal": "LIVE_PROM_GOODS"}],
            "SMART_BID_CONSERVATIVE": [{"ad_id": 1804998056156302, "name": "放量计划",
                                        "adlab_scene": "UNI_PROJECT", "marketing_goal": "LIVE_PROM_GOODS"}],
        }

        class Client(_CaptureClient):
            def __init__(self):
                super().__init__()
                self.queries = []

            def get_all_pages(self, endpoint, query, **kwargs):
                self.queries.append(dict(query))
                if query.get("adlab_scene") != "UNI_PROJECT" or query.get("marketing_goal") != "LIVE_PROM_GOODS":
                    return [], ["req-empty"]
                bid_type = (query.get("filtering") or {}).get("smart_bid_type", "SMART_BID_CUSTOM")
                return list(live_rows[bid_type]), ["req-" + bid_type]

        client = Client()
        rows, evidence = QianchuanOfficialApiService(client).list_all_plans("1854823495704009")

        self.assertEqual({"1804998056156301", "1804998056156302"}, {row["ad_id"] for row in rows})
        self.assertTrue(evidence["complete"])
        live = evidence["classes"]["global_live"]
        self.assertEqual(2, live["count"])
        self.assertEqual({"SMART_BID_CUSTOM": {"complete": True, "count": 1},
                          "SMART_BID_CONSERVATIVE": {"complete": True, "count": 1}}, live["bid_types"])
        self.assertEqual(["req-SMART_BID_CUSTOM", "req-SMART_BID_CONSERVATIVE"], live["request_ids"])
        self.assertTrue(all("smart_bid_type" in (query.get("filtering") or {}) for query in client.queries))

    def test_failed_bid_type_keeps_read_plans_but_catalog_is_partial(self):
        service = QianchuanOfficialApiService(_CaptureClient())

        def fake_list(_advertiser_id, *, marketing_goal, adlab_scene, filtering=None, **_kwargs):
            if (filtering or {}).get("smart_bid_type") == "SMART_BID_CONSERVATIVE":
                if (marketing_goal, adlab_scene) == ("LIVE_PROM_GOODS", "UNI_PROJECT"):
                    raise ApiRequestError("系统请求频率超限", code="40100")
                return [], ["req-conservative"]
            if (marketing_goal, adlab_scene) == ("LIVE_PROM_GOODS", "UNI_PROJECT"):
                return [{"ad_id": "1804998056156301", "plan_system": "global", "promotion_scene": "live"}], ["req-c"]
            return [], ["req-custom"]

        with patch.object(service, "list_plans", side_effect=fake_list):
            rows, evidence = service.list_all_plans("1854823495704009")

        # Plans already read are kept, but nothing may be marked missing.
        self.assertEqual(["1804998056156301"], [row["ad_id"] for row in rows])
        self.assertFalse(evidence["complete"])
        live = evidence["classes"]["global_live"]
        self.assertFalse(live["complete"])
        self.assertEqual(1, live["count"])
        self.assertTrue(live["bid_types"]["SMART_BID_CUSTOM"]["complete"])
        self.assertFalse(live["bid_types"]["SMART_BID_CONSERVATIVE"]["complete"])
        self.assertIn("放量计划", live["error"])
        self.assertIn("系统请求频率超限", live["error"])
        self.assertTrue(evidence["classes"]["global_product"]["complete"])

    def test_live_plan_list_ad_info_wrapper_is_normalized(self):
        plan = normalize_plan(
            {
                "ad_info": {
                    "id": 1804998056156307,
                    "name": "直播全域计划",
                    "adlab_scene": "UNI_PROJECT",
                    "marketing_goal": "LIVE_PROM_GOODS",
                    "status": "ENABLE",
                },
                "product_info": [{"id": 999}],
                "room_info": [{"id": 888}],
            },
            advertiser_id="1782685702496260",
        )
        self.assertEqual("1804998056156307", plan["ad_id"])
        self.assertEqual("直播全域计划", plan["plan_name"])
        self.assertEqual("global", plan["plan_system"])
        self.assertEqual("live", plan["promotion_scene"])
        self.assertEqual("active", plan["platform_status"])

    def test_official_api_capability_is_valid_for_batch_retarget(self):
        verified_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        capability = {
            "source": "qianchuan_open_api",
            "retarget_execute": True,
            "retarget_scene": "product",
            "retarget_plan_system": "chengfang",
            "retarget_probe_version": "official-open-api-v1",
            "retarget_verified_at": verified_at,
            "retarget_target_uid": "target-1",
            "retarget_aavid": "123",
            "retarget_ad_id": "456",
            "retarget_batch_execute": True,
            "retarget_batch_probe_version": "official-open-api-v1",
            "retarget_batch_verified_at": verified_at,
        }
        ok, reason = check_target_capability(
            {
                "target_uid": "target-1",
                "aadvid": "123",
                "ad_id": "456",
                "capability_json": json.dumps(capability),
            },
            action="retarget",
            promotion_scene="product",
            plan_system="chengfang",
            require_batch=True,
        )
        self.assertTrue(ok, reason)

    def test_long_ids_are_strings_in_normalized_models(self):
        plan = normalize_plan(
            {
                "ad_id": 9876543210123456789,
                "marketing_goal": "LIVE_PROM_GOODS",
                "adlab_scene": "OVERALL_PROJECT",
                "status": "ENABLE",
            },
            advertiser_id=1234567890123456789,
        )
        self.assertEqual(plan["aavid"], "1234567890123456789")
        self.assertEqual(plan["ad_id"], "9876543210123456789")
        self.assertEqual(plan["plan_system"], "chengfang")
        self.assertEqual(plan["promotion_scene"], "live")

    def test_object_arrays_normalize_material_and_product_ids(self):
        material = normalize_material(
            {
                "material_id": "90071992547409931",
                "material_type": "VIDEO",
                "products": [{"product_id": 90071992547409933}],
            }
        )
        task = normalize_control_task(
            {
                "task_id": 90071992547409935,
                "scene": "MATERIAL_ADD_BUDGET",
                "materials": [
                    {"material_id": 90071992547409931},
                    {"material_id": "90071992547409932"},
                ],
            }
        )
        self.assertEqual(material["product_ids"], ["90071992547409933"])
        self.assertEqual(
            task["material_ids"],
            ["90071992547409931", "90071992547409932"],
        )

    def test_pagination_rejects_repeated_pages(self):
        page = ApiResponse(
            data={"list": [{"id": "1"}], "page_info": {"has_more": True}},
            raw={},
            request_id="r1",
        )
        client = _PagedClient([page, page])
        with self.assertRaises(ApiRequestError):
            client.get_all_pages("/open_api/v1.0/test/", {}, page_size=1)

    def test_pagination_without_completion_evidence_fails_closed(self):
        page = ApiResponse(
            data={"list": [{"id": "1"}]},
            raw={},
            request_id="r-no-page-info",
        )
        with self.assertRaisesRegex(ApiRequestError, "未返回可验证的分页信息"):
            _PagedClient([page]).get_all_pages(
                "/open_api/v1.0/test/", {}, page_size=100
            )

    def test_zero_page_and_total_num_zero_is_complete_empty_result(self):
        page = ApiResponse(
            data={
                "page_info": {
                    "page": 1,
                    "page_size": 100,
                    "total_num": 0,
                    "total_page": 0,
                },
                "ad_list": [],
            },
            raw={"code": 0},
            request_id="r-empty-complete",
        )
        rows, request_ids = _PagedClient([page]).get_all_pages(
            "/open_api/v1.0/qianchuan/uni_promotion/ad/get/",
            {},
            page_size=100,
        )
        self.assertEqual([], rows)
        self.assertEqual(["r-empty-complete"], request_ids)

    def test_pagination_rejects_server_page_size_mismatch(self):
        page = ApiResponse(
            data={
                "list": [{"id": "1"}],
                "page_info": {"has_more": False, "page_size": 20},
            },
            raw={},
            request_id="r-size-mismatch",
        )
        with self.assertRaisesRegex(ApiRequestError, "分页大小与请求不一致"):
            _PagedClient([page]).get_all_pages(
                "/open_api/v1.0/test/", {}, page_size=100
            )

    def test_parallel_pagination_preserves_page_order_and_completeness(self):
        class _ParallelClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))

            def get(self, endpoint, query=None, *, advertiser_id=""):
                page = int((query or {}).get("page") or 1)
                return ApiResponse(
                    data={
                        "list": [{"id": str(page)}],
                        "page_info": {"total_page": 4, "total_number": 4},
                    },
                    raw={},
                    request_id=f"r{page}",
                )

        rows, request_ids = _ParallelClient().get_all_pages(
            "/open_api/v1.0/test/",
            {},
            page_size=1,
            parallel_workers=3,
        )
        self.assertEqual(["1", "2", "3", "4"], [row["id"] for row in rows])
        self.assertEqual(["r1", "r2", "r3", "r4"], request_ids)

    def test_parallel_pagination_rejects_duplicate_item_ids_across_pages(self):
        class _DuplicateIdentityClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))

            def get(self, endpoint, query=None, *, advertiser_id=""):
                page = int((query or {}).get("page") or 1)
                row_id = "1" if page in {1, 2} else "3"
                return ApiResponse(
                    data={
                        "list": [{"id": row_id, "page": page}],
                        "page_info": {"total_page": 3, "total_number": 3},
                    },
                    raw={},
                    request_id=f"r{page}",
                )

        with self.assertRaisesRegex(ApiRequestError, "重复记录"):
            _DuplicateIdentityClient().get_all_pages(
                "/open_api/v1.0/test/",
                {},
                page_size=1,
                parallel_workers=3,
                identity_getter=lambda row: row.get("id"),
            )

    def test_parallel_pagination_rescans_once_after_first_page_changes(self):
        class _DynamicClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))
                self.page_one_calls = 0

            def get(self, endpoint, query=None, *, advertiser_id=""):
                page = int((query or {}).get("page") or 1)
                if page == 1:
                    self.page_one_calls += 1
                    row_id = "1" if self.page_one_calls == 1 else "9"
                else:
                    row_id = "2"
                return ApiResponse(
                    data={
                        "list": [{"id": row_id}],
                        "page_info": {"total_page": 2, "total_number": 2},
                    },
                    raw={},
                    request_id=f"r{page}-{self.page_one_calls}",
                )

        client = _DynamicClient()
        rows, _ = client.get_all_pages(
            "/open_api/v1.0/test/", {}, page_size=1, parallel_workers=2,
            identity_getter=lambda row: row.get("id"), verify_stability=True,
        )
        self.assertEqual([row["id"] for row in rows], ["9", "2"])
        self.assertEqual(client.page_one_calls, 4)

    def test_parallel_pagination_rejects_first_page_changing_after_rescan(self):
        class _AlwaysChangingClient(QianchuanOpenApiClient):
            def __init__(self):
                super().__init__(InjectedTokenProvider(AccessTokenBundle("token")))
                self.page_one_calls = 0

            def get(self, endpoint, query=None, *, advertiser_id=""):
                page = int((query or {}).get("page") or 1)
                if page == 1:
                    self.page_one_calls += 1
                return ApiResponse(data={"list": [{"id": f"first-{self.page_one_calls}" if page == 1 else "2"}],
                    "page_info": {"total_page": 2, "total_number": 2}}, raw={}, request_id=f"r{page}")

        with self.assertRaisesRegex(ApiRequestError, "排序发生变化"):
            _AlwaysChangingClient().get_all_pages(
                "/open_api/v1.0/test/",
                {},
                page_size=1,
                parallel_workers=2,
                identity_getter=lambda row: row.get("id"),
                verify_stability=True,
            )

    def test_post_network_failure_is_not_retried(self):
        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=4,
            sleep=lambda _: None,
        )
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            side_effect=URLError("offline"),
        ) as mocked:
            with self.assertRaises(ApiWriteOutcomeUnknown):
                client.post(
                    "/open_api/v1.0/qianchuan/uni_promotion/ad/control_task/create/",
                    {"advertiser_id": 123},
                    advertiser_id="123",
                )
        self.assertEqual(mocked.call_count, 1)

    def test_get_transient_business_error_is_retried(self):
        class _Response:
            status = 200
            headers = {}

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")

        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=3,
            sleep=lambda _: None,
        )
        responses = [
            _Response({"code": 40000, "message": "系统开小差，请稍后重试一下"}),
            _Response({"code": 0, "message": "OK", "data": {"id": "1"}}),
        ]
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            side_effect=responses,
        ) as mocked:
            response = client.get("/open_api/v1.0/test/")
        self.assertEqual(response.data["id"], "1")
        self.assertEqual(mocked.call_count, 2)

    def test_get_downstream_dependency_error_is_retried(self):
        class _Response:
            status = 200
            headers = {}

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(self.payload, ensure_ascii=False).encode("utf-8")

        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=3,
            sleep=lambda _: None,
        )
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            side_effect=[
                _Response({"code": 40000, "message": "下游依赖服务相关错误"}),
                _Response({"code": 0, "message": "OK", "data": {"id": "1"}}),
            ],
        ) as mocked:
            response = client.get("/open_api/v1.0/test/")
        self.assertEqual("1", response.data["id"])
        self.assertEqual(2, mocked.call_count)

    def test_get_structured_5xxxx_business_error_is_retried(self):
        class _Response:
            status = 200
            headers = {}

            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=2,
            sleep=lambda _: None,
        )
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            side_effect=[
                _Response({"code": 50000, "message": "temporary"}),
                _Response({"code": 0, "message": "OK", "data": {"id": "1"}}),
            ],
        ) as mocked:
            response = client.get("/open_api/v1.0/test/")
        self.assertEqual("1", response.data["id"])
        self.assertEqual(2, mocked.call_count)

    def test_post_transient_business_error_is_not_retried(self):
        class _Response:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(
                    {"code": 40000, "message": "系统开小差，请稍后重试一下"},
                    ensure_ascii=False,
                ).encode("utf-8")

        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=4,
            sleep=lambda _: None,
        )
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            return_value=_Response(),
        ) as mocked:
            with self.assertRaises(ApiRequestError):
                client.post("/open_api/v1.0/test/", {"advertiser_id": 1})
        self.assertEqual(mocked.call_count, 1)

    def test_post_internal_timeout_is_unknown_and_keeps_request_identity(self):
        class _Response:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(
                    {
                        "code": 51010,
                        "message": "Internal service timed out. Please retry in sometime.",
                        "request_id": "req-51010",
                    }
                ).encode("utf-8")

        client = QianchuanOpenApiClient(
            InjectedTokenProvider(AccessTokenBundle("token")),
            max_get_attempts=4,
            sleep=lambda _: None,
        )
        with patch(
            "services.qianchuan_open_api.client.urlopen",
            return_value=_Response(),
        ) as mocked:
            with self.assertRaises(ApiWriteOutcomeUnknown) as caught:
                client.post("/open_api/v1.0/test/", {"advertiser_id": 1})
        self.assertEqual(1, mocked.call_count)
        self.assertEqual("51010", caught.exception.code)
        self.assertEqual("req-51010", caught.exception.request_id)

    def test_create_timeout_without_task_id_enters_persistent_reconciliation(self):
        service = Mock()
        service.list_plan_materials.return_value = (
            [
                {
                    "material_id": "7675637085972447295",
                    "material_status": "DELIVERY_OK",
                    "audit_status": "PASS",
                }
            ],
            ["req-material"],
        )
        service.create_material_control_task.side_effect = ApiWriteOutcomeUnknown(
            "千川官方 API 内部处理超时",
            code="51010",
            request_id="req-timeout",
            request_uid="write-uid",
        )
        service.find_duplicate_control_task.return_value = None
        reconcile = Mock()
        runner = OfficialApiRetargetingService()
        with patch(
            "services.official_api_execution.get_official_api_service",
            return_value=service,
        ), patch(
            "services.official_api_execution._check_plan",
            return_value={},
        ), patch(
            "services.official_api_reconciliation.enqueue_execution_reconciliation",
            reconcile,
        ), patch(
            "services.official_api_execution._existing_reconciliation",
            return_value=None,
        ), patch(
            "services.official_api_reconciliation.reserve_execution_intent",
            return_value=({}, True),
        ), patch("services.official_api_reconciliation.start_official_api_reconciliation_background_thread"):
            result = asyncio.run(
                runner.run(
                    aavid=1843497131079815,
                    ad_id=1864075957558361,
                    material_id="7675637085972447295",
                    retargeting={
                        "method": "cost_control",
                        "cost_control": {
                            "optimization_goal": "net_roi",
                            "net_roi": {
                                "daily_budget_yuan": 100,
                                "net_roi_target": 6,
                            },
                        },
                    },
                    strategy_title="策略 1",
                    promotion_scene="live",
                    plan_system="chengfang",
                    execution_uid="timeout-execution",
                )
            )
        self.assertTrue(result.success)
        self.assertEqual("submitted_verifying", result.step)
        self.assertIn("只读核验", result.message)
        call = reconcile.call_args.kwargs
        self.assertEqual("", call["control_task_id"])
        self.assertEqual("req-timeout", call["request_id"])
        self.assertTrue(call["verify_payload"]["task_name"])

    def test_reconciliation_can_discover_timeout_write_by_immutable_name(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"QCSCKP_SESSION_OWNER": "reconcile-owner"}
        ):
            database = os.path.join(temp, "reconcile.db")
            init_sqlite_schema(database=database)
            store = SQLiteStore(database=database)
            store.insert(
                "execution_reconciliation",
                {
                    "reconciliation_uid": "recon-1",
                    "account_username": "reconcile-owner",
                    "task_uid": "",
                    "action_type": "retarget",
                    "aavid": "1843497131079815",
                    "ad_id": "1864075957558361",
                    "control_task_id": "",
                    "idempotency_key": "timeout-execution",
                    "status": "verifying",
                    "lease_owner": "lease-1",
                    "fencing_token": 1,
                    "payload_json": json.dumps(
                        {
                            "promotion_scene": "live",
                            "task_name": "策略1-timeout",
                            "material_ids": ["7675637085972447295"],
                            "budget": "100",
                            "duration": None,
                        }
                    ),
                },
            )
            row = store.select_one(
                "execution_reconciliation", where={"reconciliation_uid": "recon-1"}
            )
            service = Mock()
            service.find_duplicate_control_task.return_value = {"task_id": "188"}
            with patch(
                "services.official_api_reconciliation.get_official_api_service",
                return_value=service,
            ), patch(
                "services.official_api_execution._verify_control_task",
                return_value={"task_id": "188", "status": "ENABLE"},
            ):
                _verify_one(store, row)
            saved = store.select_one(
                "execution_reconciliation", where={"reconciliation_uid": "recon-1"}
            )
            self.assertEqual("188", saved["control_task_id"])
            self.assertEqual("confirmed_succeeded", saved["status"])

    def test_real_writes_are_disabled_by_default(self):
        service = QianchuanOfficialApiService(_CaptureClient(), allow_writes=False)
        with self.assertRaises(OfficialApiWriteDisabled):
            service.update_control_status("123", ["456"], action="PAUSE")

    def test_create_uses_exact_integer_json_ids(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client, allow_writes=True)
        response = service.create_material_control_task(
            "1234567890123456789",
            ad_id="9876543210123456789",
            marketing_goal="VIDEO_PROM_GOODS",
            name="test",
            budget=Decimal("100"),
            duration=Decimal("24"),
            material_ids=["90071992547409931", "90071992547409932"],
        )
        body = client.posts[0][1]
        self.assertIsInstance(body["advertiser_id"], int)
        self.assertEqual(body["advertiser_id"], 1234567890123456789)
        self.assertEqual(body["ad_id"], 9876543210123456789)
        self.assertEqual(body["material_ids"][0], 90071992547409931)
        self.assertNotIn('"1234567890123456789"', json.dumps(body))
        self.assertEqual(str(response.data["task_id"]), "9876543210123456789")

    def test_live_retarget_parameters_follow_official_smart_bid_contract(self):
        budget, duration, extra = _retarget_params(
            {
                "method": "volume",
                "volume": {"total_budget_yuan": 100, "duration_hours": 24},
            },
            "live",
        )
        self.assertEqual(Decimal("100"), budget)
        self.assertEqual(Decimal("24"), duration)
        self.assertEqual("SMART_BID_CONSERVATIVE", extra["smart_bid_type"])

        budget, duration, extra = _retarget_params(
            {
                "method": "cost_control",
                "cost_control": {
                    "optimization_goal": "net_roi",
                    "net_roi": {"daily_budget_yuan": 100, "net_roi_target": 6},
                },
            },
            "live",
        )
        self.assertEqual(Decimal("100"), budget)
        self.assertIsNone(duration)
        self.assertEqual("SMART_BID_CUSTOM", extra["smart_bid_type"])
        self.assertEqual(
            "AD_CONVERT_TYPE_LIVE_SUCCESSORDER_PAY", extra["external_action"]
        )
        self.assertEqual(
            "AD_CONVERT_TYPE_LIVE_PURE_PAY_ROI", extra["deep_external_action"]
        )
        self.assertEqual(6.0, extra["roi2_goal"])

    def test_live_cost_control_create_omits_duration_and_sends_required_mode(self):
        client = _CaptureClient()
        service = QianchuanOfficialApiService(client, allow_writes=True)
        service.create_material_control_task(
            "1843497131079815",
            ad_id="1864075957558361",
            marketing_goal="LIVE_PROM_GOODS",
            name="控成本追投",
            budget=Decimal("100"),
            duration=None,
            material_ids=["7675637085972447295"],
            extra={
                "smart_bid_type": "SMART_BID_CUSTOM",
                "external_action": "AD_CONVERT_TYPE_LIVE_SUCCESSORDER_PAY",
                "deep_external_action": "AD_CONVERT_TYPE_LIVE_PURE_PAY_ROI",
                "roi2_goal": 6.0,
            },
        )
        body = client.posts[0][1]
        self.assertNotIn("duration", body)
        self.assertEqual("SMART_BID_CUSTOM", body["smart_bid_type"])
        self.assertEqual(
            "AD_CONVERT_TYPE_LIVE_SUCCESSORDER_PAY", body["external_action"]
        )
        self.assertEqual(
            "AD_CONVERT_TYPE_LIVE_PURE_PAY_ROI", body["deep_external_action"]
        )
        self.assertEqual(6.0, body["roi2_goal"])

    def test_overlapping_groups_are_not_treated_as_duplicates(self):
        client = _CaptureClient(
            tasks=[
                {
                    "task_id": "88",
                    "material_ids": ["1", "2", "3"],
                    "budget": "100",
                    "duration": "24",
                    "status": "ENABLE",
                }
            ]
        )
        service = QianchuanOfficialApiService(client, allow_writes=True)
        duplicate = service.find_duplicate_control_task(
            "123",
            ad_id="456",
            marketing_goal="VIDEO_PROM_GOODS",
            task_name="new-execution",
            budget="100",
            duration="24",
            material_ids=["1", "2"],
        )
        self.assertIsNone(duplicate)

    def test_closed_identical_task_does_not_block_new_retarget(self):
        for status in (
            "FROZEN",
            "PAUSE",
            "PAUSED",
            "DISABLE",
            "DISABLED",
            "FINISHED",
        ):
            with self.subTest(status=status):
                client = _CaptureClient(tasks=[{
                    "task_id": "88",
                    "material_ids": ["1"],
                    "budget": "100",
                    "duration": "24",
                    "status": status,
                }])
                service = QianchuanOfficialApiService(client, allow_writes=True)
                duplicate = service.find_duplicate_control_task(
                    "123",
                    ad_id="456",
                    marketing_goal="VIDEO_PROM_GOODS",
                    task_name="same-execution",
                    budget="100",
                    duration="24",
                    material_ids=["1"],
                )
                self.assertIsNone(duplicate)

    def test_processing_identical_business_params_from_another_execution_are_allowed(self):
        client = _CaptureClient(tasks=[{
            "task_id": "88",
            "task_name": "older-execution",
            "material_ids": ["1"],
            "budget": "100",
            "duration": "24",
            "status": "PROCESSING",
        }])
        service = QianchuanOfficialApiService(client, allow_writes=True)
        duplicate = service.find_duplicate_control_task(
            "123",
            ad_id="456",
            marketing_goal="VIDEO_PROM_GOODS",
            task_name="new-execution",
            budget="100",
            duration="24",
            material_ids=["1"],
        )
        self.assertIsNone(duplicate)

    def test_same_execution_name_and_params_are_reconciled_without_second_post(self):
        client = _CaptureClient(tasks=[{
            "task_id": "88",
            "task_name": "same-execution",
            "material_ids": ["1"],
            "budget": "100",
            "duration": "24",
            "status": "PROCESSING",
        }])
        service = QianchuanOfficialApiService(client, allow_writes=True)

        response = service.create_material_control_task(
            "123",
            ad_id="456",
            marketing_goal="VIDEO_PROM_GOODS",
            name="same-execution",
            budget="100",
            duration="24",
            material_ids=["1"],
        )

        self.assertEqual("88", str(response.data["task_id"]))
        self.assertTrue(response.raw["reconciled_existing"])
        self.assertEqual([], client.posts)

    def test_same_execution_is_reconciled_even_when_existing_task_is_closed(self):
        client = _CaptureClient(tasks=[{
            "task_id": "88",
            "task_name": "same-execution",
            "material_ids": ["1"],
            "budget": "100",
            "duration": "24",
            "status": "DISABLE",
        }])
        service = QianchuanOfficialApiService(client, allow_writes=True)

        response = service.create_material_control_task(
            "123",
            ad_id="456",
            marketing_goal="VIDEO_PROM_GOODS",
            name="same-execution",
            budget="100",
            duration="24",
            material_ids=["1"],
        )

        self.assertEqual("88", str(response.data["task_id"]))
        self.assertEqual([], client.posts)

    def test_delete_control_action_is_forbidden(self):
        service = QianchuanOfficialApiService(_CaptureClient(), allow_writes=True)
        with self.assertRaises(ValueError):
            service.update_control_status("123", ["456"], action="DELETE")

    def test_stable_material_set_rejects_non_digit_ids(self):
        with self.assertRaises(ValueError):
            stable_material_set(["123", "not-an-id"])


if __name__ == "__main__":
    unittest.main()
