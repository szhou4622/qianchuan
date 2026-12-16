# -*- coding: utf-8 -*-
"""Read-only Qianchuan account/plan catalog state and completeness reporting."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from api.promotion_targets import list_promotion_targets
from services.qianchuan_accounts import (
    _owner_key,
    list_qianchuan_accounts,
)
from utils.sqlite_store import SQLiteStore, init_sqlite_schema


CATALOG_INTERVAL_MINUTES = 30
FOUR_CLASSES = (
    ("global", "live", "global_live"),
    ("global", "product", "global_product"),
    ("chengfang", "live", "chengfang_live"),
    ("chengfang", "product", "chengfang_product"),
)
_LOCK = threading.RLock()
_STATE: Dict[str, Any] = {
    "owner_username": "",
    "running": False,
    "started_at": "",
    "finished_at": "",
    "message": "尚未同步完整账户计划目录",
    "status": "not_synced",
    "error": "",
    "failure_kind": "",
    "recovery_action": "",
    "next_due_at": "",
    "phase": "idle",
    "phase_label": "",
    "phase_current": 0,
    "phase_total": 0,
    "discovered_plans": 0,
    "saved_plans": 0,
    "deferred_accounts": 0,
    "progress_percent": 0,
}


def _now() -> datetime:
    return datetime.now()


def _text(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def mark_catalog_sync_started(
    *,
    owner_username: Any = None,
    account_uid: Any = "",
) -> Dict[str, Any]:
    now = _now()
    owner = _owner_key(owner_username)
    requested_account_uid = str(account_uid or "").strip()
    with _LOCK:
        _STATE.update(
            {
                "owner_username": owner,
                "running": True,
                "started_at": _text(now),
                "finished_at": "",
                "message": (
                    "正在只读刷新新添加账户的计划目录"
                    if requested_account_uid
                    else "正在只读同步已添加账户和计划目录"
                ),
                "status": "syncing",
                "error": "",
                "failure_kind": "",
                "recovery_action": "",
                "next_due_at": _text(now + timedelta(minutes=CATALOG_INTERVAL_MINUTES)),
                "processed_accounts": 0,
                "total_accounts": 1 if requested_account_uid else 0,
                "current_account": "",
                "requested_account_uid": requested_account_uid,
                "phase": "queued",
                "phase_label": "准备同步",
                "phase_current": 0,
                "phase_total": 0,
                "discovered_plans": 0,
                "saved_plans": 0,
                "deferred_accounts": 0,
                "progress_percent": 1,
            }
        )
        return dict(_STATE)


def mark_catalog_sync_progress(
    *,
    processed_accounts: int,
    total_accounts: int,
    current_account: Any = "",
    message: Any = "",
    phase: Any = "",
    phase_label: Any = "",
    phase_current: int = 0,
    phase_total: int = 0,
    discovered_plans: int = 0,
    saved_plans: int = 0,
    account_progress_percent: float = 0,
) -> Dict[str, Any]:
    processed = max(0, int(processed_accounts))
    total = max(0, int(total_accounts))
    account_percent = min(100.0, max(0.0, float(account_progress_percent or 0)))
    overall = (
        min(99, int(round(((processed + account_percent / 100.0) / total) * 100)))
        if total
        else min(99, int(round(account_percent)))
    )
    with _LOCK:
        _STATE.update(
            {
                "running": True,
                "status": "syncing",
                "processed_accounts": processed,
                "total_accounts": total,
                "current_account": str(current_account or "")[:256],
                "message": str(message or "正在只读同步账户计划目录")[:1000],
                "phase": str(phase or "syncing")[:64],
                "phase_label": str(phase_label or "正在同步")[:128],
                "phase_current": max(0, int(phase_current or 0)),
                "phase_total": max(0, int(phase_total or 0)),
                "discovered_plans": max(0, int(discovered_plans or 0)),
                "saved_plans": max(0, int(saved_plans or 0)),
                "progress_percent": overall,
            }
        )
        return dict(_STATE)


def clear_catalog_login_failure(
    *,
    owner_username: Any = None,
    db: Optional[SQLiteStore] = None,
) -> Dict[str, Any]:
    """可见 Chrome 重新登录成功后清除旧目录任务留下的登录失败状态。"""
    owner = _owner_key(owner_username)
    # A catalog scan saves the refreshed browser storage state before it
    # persists the final catalog result.  That save must not expose a
    # transient ``running=False/not_synced`` state to the UI: the polling UI
    # would otherwise stop immediately and leave the account looking as if
    # refresh never completed.  Only a standalone visible-login flow may
    # clear the old failure state.
    with _LOCK:
        if bool(_STATE.get("running")) and str(
            _STATE.get("owner_username") or ""
        ) == owner:
            return dict(_STATE)
    store = db or SQLiteStore()
    init_sqlite_schema(database=store.config.get("database"))
    store.update(
        "qianchuan_account",
        {
            "catalog_status": "not_synced",
            "catalog_error": "",
        },
        where={"owner_username": owner, "directory_selected": 1},
    )
    with _LOCK:
        _STATE.update(
            {
                "owner_username": owner,
                "running": False,
                "message": "千川登录已更新；请选择并添加账户，或刷新已添加账户计划",
                "status": "not_synced",
                "error": "",
                "failure_kind": "",
                "recovery_action": "",
                "processed_accounts": 0,
                "total_accounts": 0,
                "current_account": "",
                "phase": "idle",
                "phase_label": "",
                "phase_current": 0,
                "phase_total": 0,
                "discovered_plans": 0,
                "saved_plans": 0,
                "progress_percent": 0,
            }
        )
        return dict(_STATE)


def _target_counts(targets: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {
        "total": len(targets),
        "verified": 0,
        "eligible": 0,
        "unverified": 0,
        "global_live": 0,
        "global_product": 0,
        "chengfang_live": 0,
        "chengfang_product": 0,
    }
    for target in targets:
        if str(target.get("verification_state") or "") == "verified":
            counts["verified"] += 1
        else:
            counts["unverified"] += 1
        if bool(target.get("monitor_eligible")):
            counts["eligible"] += 1
        for system, scene, key in FOUR_CLASSES:
            if (
                str(target.get("plan_system") or "") == system
                and str(target.get("promotion_scene") or "") == scene
            ):
                counts[key] += 1
                break
    return counts


def finalize_catalog_sync(
    *,
    owner_username: Any = None,
    complete_account_uids: Optional[List[str]] = None,
    account_results: Optional[Dict[str, Dict[str, Any]]] = None,
    refreshed_account_uids: Optional[List[str]] = None,
    error: Any = "",
    db: Optional[SQLiteStore] = None,
    deferred_account_uids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Persist honest completeness. No category is declared complete without evidence."""
    deferred = [str(item or "").strip() for item in deferred_account_uids or [] if str(item or "").strip()]
    store = db or SQLiteStore()
    init_sqlite_schema(database=store.config.get("database"))
    owner = _owner_key(owner_username)
    accounts = list_qianchuan_accounts(owner_username=owner, db=store)
    targets = list_promotion_targets(owner_username=owner, db=store)
    complete = {str(item or "") for item in complete_account_uids or []}
    refresh_scope = (
        {
            str(item or "").strip()
            for item in refreshed_account_uids
            if str(item or "").strip()
        }
        if refreshed_account_uids is not None
        else {str(item.get("account_uid") or "") for item in accounts}
    )
    result_map = (
        {
            str(key): dict(value)
            for key, value in account_results.items()
            if isinstance(value, dict)
        }
        if isinstance(account_results, dict)
        else {}
    )
    complete.update(
        uid
        for uid, result in result_map.items()
        if bool(result.get("complete"))
    )
    now = _text(_now())
    for account in accounts:
        uid = str(account.get("account_uid") or "")
        if uid not in refresh_scope:
            continue
        scoped = [
            item for item in targets if str(item.get("account_uid") or "") == uid
        ]
        counts = _target_counts(scoped)
        account_result = result_map.get(uid) or {}
        account_error = str(account_result.get("error") or "")
        class_status = account_result.get("classes")
        if isinstance(class_status, dict):
            counts["class_status"] = class_status
        status = (
            "complete"
            if uid in complete and not error and not account_error
            else "partial"
        )
        detail = str(error or account_error or "")
        if status == "partial" and not detail:
            detail = (
                "尚未取得直播、商品、全域、乘方四类页面的全部分页完成证据；"
                "现有计划可查看，未核验计划禁止自动写入"
            )
        store.update(
            "qianchuan_account",
            {
                "catalog_status": status,
                "catalog_last_sync_at": now,
                "catalog_error": detail[:2000],
                "catalog_counts_json": json.dumps(
                    counts,
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            },
            where={"account_uid": uid, "owner_username": owner},
        )
    refreshed_accounts = [
        item
        for item in list_qianchuan_accounts(owner_username=owner, db=store)
        if str(item.get("account_uid") or "") in refresh_scope
    ]
    state_status = (
        "complete"
        if refreshed_accounts
        and all(
            str(item.get("catalog_status") or "") == "complete"
            for item in refreshed_accounts
        )
        and not error
        and not deferred
        else "partial"
    )
    error_text = str(error or "").strip()
    login_required = bool(
        error_text
        and ("登录" in error_text or "login" in error_text.lower())
    )
    if error_text:
        state_status = "login_required" if login_required else "error"
    with _LOCK:
        _STATE.update(
            {
                "owner_username": owner,
                "running": False,
                "finished_at": now,
                "message": (
                    error_text
                    or (
                        f"本轮同步时间已用完：已同步 {len(refreshed_accounts)} 个账户，"
                        f"其余 {len(deferred)} 个账户下一轮优先同步"
                        if deferred
                        else "账户计划目录同步完成"
                        if state_status == "complete"
                        else "目录已更新，但部分分类或分页尚未取得完整证据"
                    )
                ),
                "status": state_status,
                "error": error_text,
                "failure_kind": (
                    "login_required"
                    if login_required
                    else ("sync_error" if error_text else "")
                ),
                "recovery_action": (
                    "open_visible_chrome" if login_required else ""
                ),
                "next_due_at": _text(
                    _now() + timedelta(minutes=CATALOG_INTERVAL_MINUTES)
                ),
                "processed_accounts": len(refreshed_accounts),
                "total_accounts": len(refreshed_accounts) + len(deferred),
                "deferred_accounts": len(deferred),
                "current_account": "",
                "requested_account_uid": (
                    next(iter(refresh_scope)) if len(refresh_scope) == 1 and not deferred else ""
                ),
                "phase": "complete" if state_status == "complete" else "finished",
                "phase_label": "同步完成" if state_status == "complete" else "同步结束",
                "phase_current": len(refreshed_accounts),
                "phase_total": len(refreshed_accounts) + len(deferred),
                "progress_percent": 100,
            }
        )
        return catalog_sync_status(owner_username=owner, db=store)


def catalog_sync_status(
    *,
    owner_username: Any = None,
    db: Optional[SQLiteStore] = None,
    accounts_snapshot: Optional[List[Dict[str, Any]]] = None,
    targets_snapshot: Optional[List[Dict[str, Any]]] = None,
    ensure_schema: bool = True,
) -> Dict[str, Any]:
    store = db or SQLiteStore()
    if ensure_schema:
        init_sqlite_schema(database=store.config.get("database"))
    owner = _owner_key(owner_username)
    accounts = (
        list(accounts_snapshot)
        if accounts_snapshot is not None
        else list_qianchuan_accounts(owner_username=owner, db=store)
    )
    targets = (
        list(targets_snapshot)
        if targets_snapshot is not None
        else list_promotion_targets(owner_username=owner, db=store)
    )
    with _LOCK:
        state = dict(_STATE)
    if str(state.get("owner_username") or "") not in {"", owner}:
        state = {
            "owner_username": owner,
            "running": False,
            "started_at": "",
            "finished_at": "",
            "message": "尚未同步完整账户计划目录",
            "status": "not_synced",
            "error": "",
            "failure_kind": "",
            "recovery_action": "",
            "next_due_at": "",
            "phase": "idle",
            "phase_label": "",
            "phase_current": 0,
            "phase_total": 0,
            "discovered_plans": 0,
            "saved_plans": 0,
            "progress_percent": 0,
        }
    account_states = [
        {
            "account_uid": item.get("account_uid"),
            "aavid": item.get("aavid"),
            "status": item.get("catalog_status") or "not_synced",
            "last_sync_at": item.get("catalog_last_sync_at") or "",
            "error": item.get("catalog_error") or "",
            "counts": item.get("catalog_counts") or {},
        }
        for item in accounts
    ]
    # Reconcile a stale in-memory ``running`` flag from the durable account
    # result.  A WebView can be suspended while visible Chrome or a system
    # dialog is in front, and an exception after the final database commit
    # must not leave the UI waiting forever even though the catalog finished.
    if state.get("running") and account_states:
        started_at = str(state.get("started_at") or "")
        requested_uid = str(state.get("requested_account_uid") or "").strip()
        scoped_states = [
            item
            for item in account_states
            if not requested_uid
            or str(item.get("account_uid") or "") == requested_uid
        ]
        persisted_finished = bool(scoped_states) and all(
            str(item.get("status") or "") in {"complete", "partial"}
            and bool(str(item.get("last_sync_at") or ""))
            and (
                not started_at
                or str(item.get("last_sync_at") or "") >= started_at
            )
            for item in scoped_states
        )
        if persisted_finished:
            all_complete = all(
                str(item.get("status") or "") == "complete"
                for item in scoped_states
            )
            finished_at = max(
                str(item.get("last_sync_at") or "") for item in scoped_states
            )
            with _LOCK:
                _STATE.update(
                    {
                        "owner_username": owner,
                        "running": False,
                        "finished_at": finished_at,
                        "message": (
                            "账户计划目录同步完成"
                            if all_complete
                            else "目录已更新，但部分分类或分页尚未取得完整证据"
                        ),
                        "status": "complete" if all_complete else "partial",
                        "error": "",
                        "failure_kind": "",
                        "recovery_action": "",
                        "processed_accounts": len(scoped_states),
                        "total_accounts": len(scoped_states),
                        "current_account": "",
                        "phase": "complete" if all_complete else "finished",
                        "phase_label": "同步完成" if all_complete else "同步结束",
                        "progress_percent": 100,
                    }
                )
                state = dict(_STATE)
    persisted_errors = [
        str(item.get("error") or "").strip()
        for item in account_states
        if str(item.get("error") or "").strip()
    ]
    if (
        not state.get("running")
        and not state.get("error")
        and any(
            "登录" in text or "login" in text.lower()
            for text in persisted_errors
        )
    ):
        state.update(
            {
                "status": "login_required",
                "message": persisted_errors[0],
                "error": persisted_errors[0],
                "failure_kind": "login_required",
                "recovery_action": "open_visible_chrome",
            }
        )
    state_error = str(state.get("error") or "")
    state.update(
        {
            "success": not bool(state_error),
            "account_count": len(accounts),
            "plan_count": len(targets),
            "accounts": account_states,
            "complete": bool(account_states)
            and all(item["status"] == "complete" for item in account_states),
            "interval_minutes": CATALOG_INTERVAL_MINUTES,
        }
    )
    if state.get("running") and state.get("started_at"):
        try:
            state["elapsed_seconds"] = max(
                0,
                int((_now() - datetime.strptime(str(state["started_at"]), "%Y-%m-%d %H:%M:%S")).total_seconds()),
            )
        except (TypeError, ValueError):
            state["elapsed_seconds"] = 0
    else:
        state["elapsed_seconds"] = 0
    return state


def catalog_sync_due(
    *,
    owner_username: Any = None,
    db: Optional[SQLiteStore] = None,
) -> bool:
    status = catalog_sync_status(owner_username=owner_username, db=db)
    if status.get("running"):
        return False
    latest = max(
        (
            str(item.get("last_sync_at") or "")
            for item in status.get("accounts") or []
        ),
        default="",
    )
    if not latest:
        return True
    try:
        return _now() - datetime.strptime(latest, "%Y-%m-%d %H:%M:%S") >= timedelta(
            minutes=CATALOG_INTERVAL_MINUTES
        )
    except ValueError:
        return True
