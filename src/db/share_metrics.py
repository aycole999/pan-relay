"""分享链接转化数据（浏览/转存/下载）与历史快照持久化层。"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from src.db.connection import Error, db_cursor, get_db_connection

logger = logging.getLogger(__name__)

# 历史快照默认保留天数，避免 SQLite 无限膨胀
SNAPSHOT_RETENTION_DAYS = 90


def list_resources_for_metrics_sync(account_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """读取待匹配分享转化数据的库内资源。"""
    sql = """
    SELECT id, name, share_link, cloud_name, account_id,
           view_count, save_count, download_count, metrics_updated_at
    FROM resources
    WHERE COALESCE(share_link, '') != ''
    """
    params: List[Any] = []
    if account_id is not None:
        # 兼容历史未写入 account_id 的旧资源记录，后续按网盘名和分享键匹配后再回填
        sql += " AND (account_id = ? OR account_id IS NULL)"
        params.append(int(account_id))
    sql += " ORDER BY id DESC"

    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            return []
        cursor.execute(sql, tuple(params))
        return cursor.fetchall() or []


def save_resource_metrics_batch(
    updates: List[Dict[str, Any]],
    captured_at: Optional[str] = None,
) -> int:
    """
    批量更新 resources 最新转化指标并写入 share_metrics_snapshots 历史快照。
    updates 每项包含：resource_id, account_id, cloud_name, view_count, save_count, download_count。
    """
    if not updates:
        return 0

    now_str = captured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cutoff_str = (datetime.now() - timedelta(days=SNAPSHOT_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db_connection()
    if not conn:
        return 0

    cursor = conn.cursor()
    updated = 0
    try:
        for item in updates:
            res_id = int(item["resource_id"])
            view_cnt = item.get("view_count")
            save_cnt = item.get("save_count")
            dl_cnt = item.get("download_count")
            acc_id = item.get("account_id")
            cloud_name = str(item.get("cloud_name") or "")

            cursor.execute(
                """
                UPDATE resources
                SET view_count = ?, save_count = ?, download_count = ?,
                    account_id = COALESCE(account_id, ?),
                    metrics_updated_at = ?
                WHERE id = ?
                """,
                (view_cnt, save_cnt, dl_cnt, acc_id, now_str, res_id),
            )
            if cursor.rowcount > 0:
                updated += 1
                cursor.execute(
                    """
                    INSERT INTO share_metrics_snapshots
                    (resource_id, account_id, cloud_name, view_count, save_count, download_count, captured_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (res_id, acc_id, cloud_name, view_cnt, save_cnt, dl_cnt, now_str),
                )

        # 顺手清理超过保留期的旧快照
        cursor.execute("DELETE FROM share_metrics_snapshots WHERE captured_at < ?", (cutoff_str,))
        conn.commit()
        return updated
    except Error as err:
        logger.error("批量保存分享转化数据失败: %s", err)
        conn.rollback()
        return 0
    finally:
        cursor.close()
        conn.close()


def _calc_rate(saves: Optional[int], views: Optional[int]) -> Optional[float]:
    if saves is None or views is None or views <= 0:
        return None
    return round((saves / views) * 100.0, 1)


def _compute_window_deltas(cursor, since_str: str) -> Dict[str, int]:
    """根据历史快照计算指定起始时间以来的累计增量（浏览增量/转存增量）。"""
    cursor.execute(
        """
        SELECT resource_id, view_count, save_count, captured_at
        FROM share_metrics_snapshots
        WHERE captured_at >= ?
        ORDER BY resource_id ASC, captured_at ASC, id ASC
        """,
        (since_str,),
    )
    in_window = cursor.fetchall() or []
    if not in_window:
        return {"views_delta": 0, "saves_delta": 0}

    # 取每个资源在窗口之前最近的一条基线快照
    res_ids = sorted({int(r["resource_id"]) for r in in_window})
    placeholders = ",".join("?" for _ in res_ids)
    cursor.execute(
        f"""
        SELECT s.resource_id, s.view_count, s.save_count
        FROM share_metrics_snapshots s
        INNER JOIN (
            SELECT resource_id, MAX(id) AS max_id
            FROM share_metrics_snapshots
            WHERE captured_at < ? AND resource_id IN ({placeholders})
            GROUP BY resource_id
        ) b ON s.id = b.max_id
        """,
        (since_str, *res_ids),
    )
    baselines = {int(r["resource_id"]): r for r in (cursor.fetchall() or [])}

    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in in_window:
        grouped.setdefault(int(row["resource_id"]), []).append(row)

    views_delta = 0
    saves_delta = 0
    for rid, rows in grouped.items():
        latest = rows[-1]
        base = baselines.get(rid) or rows[0]
        if latest.get("view_count") is not None and base.get("view_count") is not None:
            views_delta += max(0, int(latest["view_count"]) - int(base["view_count"]))
        if latest.get("save_count") is not None and base.get("save_count") is not None:
            saves_delta += max(0, int(latest["save_count"]) - int(base["save_count"]))

    return {"views_delta": views_delta, "saves_delta": saves_delta}


def get_share_metrics_summary(days: int = 7, top_limit: int = 10) -> Dict[str, Any]:
    """聚合全库分享转化总览、今日/周期增量、分网盘汇总与热门转化排行。"""
    summary: Dict[str, Any] = {
        "days": days,
        "tracked_count": 0,
        "total_views": 0,
        "total_saves": 0,
        "total_downloads": 0,
        "save_rate": None,
        "save_rate_views_base": 0,
        "today_views_delta": 0,
        "today_saves_delta": 0,
        "period_views_delta": 0,
        "period_saves_delta": 0,
        "last_synced_at": None,
        "cloud_breakdown": [],
        "top_resources": [],
    }

    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            return summary

        cursor.execute(
            """
            SELECT
                COUNT(*) AS tracked_count,
                COALESCE(SUM(CASE WHEN view_count IS NOT NULL THEN view_count ELSE 0 END), 0) AS total_views,
                COALESCE(SUM(CASE WHEN save_count IS NOT NULL THEN save_count ELSE 0 END), 0) AS total_saves,
                COALESCE(SUM(CASE WHEN download_count IS NOT NULL THEN download_count ELSE 0 END), 0) AS total_downloads,
                COALESCE(SUM(CASE WHEN save_count IS NOT NULL AND view_count IS NOT NULL AND view_count > 0 THEN view_count ELSE 0 END), 0) AS rate_views,
                COALESCE(SUM(CASE WHEN save_count IS NOT NULL AND view_count IS NOT NULL AND view_count > 0 THEN save_count ELSE 0 END), 0) AS rate_saves,
                MAX(metrics_updated_at) AS last_synced_at
            FROM resources
            WHERE metrics_updated_at IS NOT NULL OR view_count IS NOT NULL OR save_count IS NOT NULL
            """
        )
        agg = cursor.fetchone() or {}
        summary["tracked_count"] = int(agg.get("tracked_count") or 0)
        summary["total_views"] = int(agg.get("total_views") or 0)
        summary["total_saves"] = int(agg.get("total_saves") or 0)
        summary["total_downloads"] = int(agg.get("total_downloads") or 0)
        rate_views = int(agg.get("rate_views") or 0)
        rate_saves = int(agg.get("rate_saves") or 0)
        summary["save_rate_views_base"] = rate_views
        summary["save_rate"] = _calc_rate(rate_saves, rate_views)
        summary["last_synced_at"] = str(agg["last_synced_at"]) if agg.get("last_synced_at") else None

        # 分网盘聚合（仅对含转存数据的网盘计算转化率，不混淆分母）
        cursor.execute(
            """
            SELECT
                cloud_name,
                COUNT(*) AS total_resources,
                SUM(CASE WHEN metrics_updated_at IS NOT NULL OR view_count IS NOT NULL OR save_count IS NOT NULL THEN 1 ELSE 0 END) AS tracked_count,
                SUM(CASE WHEN view_count IS NOT NULL THEN view_count ELSE 0 END) AS total_views,
                SUM(CASE WHEN save_count IS NOT NULL THEN save_count ELSE 0 END) AS total_saves,
                SUM(CASE WHEN save_count IS NOT NULL THEN 1 ELSE 0 END) AS save_supported_count,
                SUM(CASE WHEN save_count IS NOT NULL AND view_count IS NOT NULL AND view_count > 0 THEN view_count ELSE 0 END) AS rate_views,
                SUM(CASE WHEN save_count IS NOT NULL AND view_count IS NOT NULL AND view_count > 0 THEN save_count ELSE 0 END) AS rate_saves
            FROM resources
            GROUP BY cloud_name
            ORDER BY total_views DESC, total_resources DESC
            """
        )
        breakdown = []
        for row in cursor.fetchall() or []:
            has_saves = int(row.get("save_supported_count") or 0) > 0
            breakdown.append(
                {
                    "cloud_name": row.get("cloud_name") or "其他",
                    "total_resources": int(row.get("total_resources") or 0),
                    "tracked_count": int(row.get("tracked_count") or 0),
                    "total_views": int(row.get("total_views") or 0),
                    "total_saves": int(row.get("total_saves") or 0) if has_saves else None,
                    "save_rate": _calc_rate(int(row.get("rate_saves") or 0), int(row.get("rate_views") or 0)) if has_saves else None,
                }
            )
        summary["cloud_breakdown"] = breakdown

        # 热门转化资源 Top N
        cursor.execute(
            """
            SELECT id, name, cloud_name, share_link, view_count, save_count, download_count, metrics_updated_at
            FROM resources
            WHERE metrics_updated_at IS NOT NULL OR view_count IS NOT NULL OR save_count IS NOT NULL
            ORDER BY COALESCE(save_count, -1) DESC, COALESCE(view_count, -1) DESC, id DESC
            LIMIT ?
            """,
            (max(1, int(top_limit)),),
        )
        top_items = []
        for row in cursor.fetchall() or []:
            top_items.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "cloud_name": row.get("cloud_name") or "",
                    "share_link": row.get("share_link") or "",
                    "view_count": row.get("view_count"),
                    "save_count": row.get("save_count"),
                    "download_count": row.get("download_count"),
                    "save_rate": _calc_rate(row.get("save_count"), row.get("view_count")),
                    "metrics_updated_at": str(row["metrics_updated_at"]) if row.get("metrics_updated_at") else None,
                }
            )
        summary["top_resources"] = top_items

        # 今日与周期增量
        today_start = datetime.now().strftime("%Y-%m-%d 00:00:00")
        today_deltas = _compute_window_deltas(cursor, today_start)
        summary["today_views_delta"] = today_deltas["views_delta"]
        summary["today_saves_delta"] = today_deltas["saves_delta"]

        if days and days > 0:
            period_start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")
            period_deltas = _compute_window_deltas(cursor, period_start)
            summary["period_views_delta"] = period_deltas["views_delta"]
            summary["period_saves_delta"] = period_deltas["saves_delta"]
        else:
            summary["period_views_delta"] = summary["total_views"]
            summary["period_saves_delta"] = summary["total_saves"]

    return summary


def get_resource_metrics_history(resource_id: int, limit: int = 60) -> Optional[Dict[str, Any]]:
    """查询单条资源的当前转化指标与历史快照序列（按时间正序返回便于绘趋势）。"""
    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            return None
        cursor.execute(
            """
            SELECT id, name, cloud_name, share_link, account_id,
                   view_count, save_count, download_count, metrics_updated_at
            FROM resources
            WHERE id = ?
            """,
            (int(resource_id),),
        )
        resource = cursor.fetchone()
        if not resource:
            return None

        cursor.execute(
            """
            SELECT view_count, save_count, download_count, captured_at
            FROM share_metrics_snapshots
            WHERE resource_id = ?
            ORDER BY captured_at DESC, id DESC
            LIMIT ?
            """,
            (int(resource_id), max(1, min(int(limit), 200))),
        )
        snaps = list(reversed(cursor.fetchall() or []))
        for s in snaps:
            if s.get("captured_at"):
                s["captured_at"] = str(s["captured_at"])

        return {
            "resource": {
                "id": resource["id"],
                "name": resource["name"],
                "cloud_name": resource.get("cloud_name") or "",
                "share_link": resource.get("share_link") or "",
                "view_count": resource.get("view_count"),
                "save_count": resource.get("save_count"),
                "download_count": resource.get("download_count"),
                "save_rate": _calc_rate(resource.get("save_count"), resource.get("view_count")),
                "metrics_updated_at": str(resource["metrics_updated_at"]) if resource.get("metrics_updated_at") else None,
            },
            "snapshots": snaps,
        }
