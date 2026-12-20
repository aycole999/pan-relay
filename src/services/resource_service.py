import logging

from src.db.resources import (
    list_resources as db_list_resources,
    get_resource_by_id,
    insert_resource_simple,
    update_resource_basic_info,
    delete_resource_by_id,
)
from src.pan_operator import (
    clear_last_del_share_detail,
    create_share,
    del_share,
    get_last_del_share_detail,
)

logger = logging.getLogger(__name__)


def list_resources(
    page: int = 1,
    page_size: int = 10,
    search: str = "",
    sort_by: str = "id",
    order: str = "desc",
    cloud_name: str = "",
):
    """获取资源列表，支持分页、搜索、网盘筛选与排序"""
    return db_list_resources(
        page=page,
        page_size=page_size,
        search=search,
        sort_by=sort_by or "id",
        order=order or "desc",
        cloud_name=cloud_name,
    )


def get_resource_detail(resource_id: int):
    """获取单个资源详情"""
    return get_resource_by_id(resource_id)


def add_resource_and_share(resource_data: dict):
    """
    添加新资源。
    所有资源直接保存到数据库，然后调用 create_share 方法处理网盘替换。
    若资源链接已存在，则复用现有记录并发起转存。
    """
    if not resource_data.get("name") or not resource_data.get("share_link"):
        return False, "标题和链接为必填项", None

    share_link = resource_data["share_link"].strip()
    resource_data["share_link"] = share_link

    if not resource_data.get("cloud_name"):
        from src.utils.netdisk_utils import match_netdisk_link
        resource_data["cloud_name"] = match_netdisk_link(share_link)

    save_to_netdisk = resource_data.get("save_to_netdisk", {}) or {}
    should_create_share = any(save_to_netdisk.values())

    # 检查数据库是否已存在该链接
    from src.db.resources import get_resource_by_share_link
    existing = get_resource_by_share_link(share_link)

    if existing:
        target_id = existing["id"]
        logger.info(f"资源已存在于库中 (ID: {target_id})")
        if should_create_share:
            # 用户选择批量转存：复用现有记录 ID 继续发起转存与链接替换
            share_data = {
                "id": target_id,
                "share_url": share_link,
                "title": resource_data.get("name") or existing.get("name"),
                "cloud_name": resource_data.get("cloud_name") or existing.get("cloud_name"),
                "resource_type": resource_data.get("type") or existing.get("type"),
                "remark": resource_data.get("remarks") or existing.get("remarks"),
                "save_to_netdisk": save_to_netdisk,
            }
            try:
                create_share(share_data)
            except Exception as share_err:
                logger.error(f"调用 create_share 处理资源分享链接时出错: {share_err}")
            return True, "已触发转存并更新", target_id
        else:
            return True, "资源链接已存在，无需重复导入", target_id

    # 向数据库插入资源
    success, message, new_id = insert_resource_simple(resource_data)
    if not success:
        return False, message, None

    logger.info(f"成功直接添加资源到数据库，标题: {resource_data['name']}")

    if not should_create_share:
        return True, "资源已直接入库", new_id

    # 调用 create_share 处理网盘替换
    share_data = {
        "id": new_id,
        "share_url": share_link,
        "title": resource_data["name"],
        "cloud_name": resource_data.get("cloud_name", ""),
        "resource_type": resource_data.get("type", ""),
        "remark": resource_data.get("remarks", ""),
        "save_to_netdisk": save_to_netdisk,
    }

    try:
        create_share(share_data)
    except Exception as share_err:
        logger.error(f"调用 create_share 处理资源分享链接时出错: {share_err}")

    return True, "资源添加成功", new_id


def update_resource_info(resource_id: int, resource_data: dict):
    """更新资源信息（标题、云盘名称、类型和备注）"""
    if not resource_data.get("name"):
        return False, "标题为必填项"

    if resource_data.get("share_link") and not resource_data.get("cloud_name"):
        from src.utils.netdisk_utils import match_netdisk_link
        resource_data["cloud_name"] = match_netdisk_link(resource_data["share_link"])

    return update_resource_basic_info(resource_id, resource_data)


def delete_resource_with_report(
    resource_id: int,
    delete_netdisk_file: bool = False,
    force_delete_record: bool = False,
):
    """
    删除资源并返回结构化执行报告。
    - 当 delete_netdisk_file=True 时，先执行物理网盘删除，再删除本地数据库记录；
    - 若物理网盘删除失败且 force_delete_record=False，默认保留数据库记录并返回真实失败原因，避免丢记录且误报成功；
    - 若资源无 file_id，则记录 netdisk_status='skipped' 并删除本地记录。
    返回: (success, message, report_dict)
    """
    ok, msg, resource = get_resource_by_id(resource_id)
    if not ok or not resource:
        return False, msg or "资源不存在", {
            "id": resource_id,
            "record_deleted": False,
            "netdisk_requested": bool(delete_netdisk_file),
            "netdisk_deleted": False,
            "netdisk_status": "not_found",
            "netdisk_error": msg or "资源不存在",
        }

    report = {
        "id": resource_id,
        "name": resource.get("name") or "",
        "share_link": resource.get("share_link") or "",
        "cloud_name": resource.get("cloud_name") or "",
        "file_id": resource.get("file_id"),
        "account_id": resource.get("account_id"),
        "record_deleted": False,
        "netdisk_requested": bool(delete_netdisk_file),
        "netdisk_deleted": False,
        "netdisk_status": "not_requested",
        "netdisk_error": "",
    }

    if delete_netdisk_file:
        share_data = {
            "share_url": resource.get("share_link"),
            "file_id": resource.get("file_id"),
            "cloud_name": resource.get("cloud_name"),
            "account_id": resource.get("account_id"),
            "skip_db_delete": True,
        }
        clear_last_del_share_detail()
        try:
            del_ok = bool(del_share(share_data))
            detail = get_last_del_share_detail()
        except Exception as share_err:
            logger.error(f"调用del_share处理资源物理删除时出错: {share_err}")
            del_ok = False
            detail = {"status": "failed", "deleted": False, "skipped": False, "error": str(share_err)}

        if detail:
            report["netdisk_status"] = detail.get("status") or ("deleted" if del_ok else "failed")
            report["netdisk_deleted"] = bool(detail.get("deleted"))
            report["netdisk_error"] = detail.get("error") or ""
        else:
            # 兼容单测直接 mock del_share（未写入线程局部详情）的场景
            if del_ok:
                report["netdisk_status"] = "deleted"
                report["netdisk_deleted"] = True
            else:
                report["netdisk_status"] = "failed"
                report["netdisk_deleted"] = False
                report["netdisk_error"] = "物理网盘删除返回失败，请检查网盘风控或凭证状态"

        if not del_ok:
            logger.warning(
                "资源物理网盘删除失败 (ID=%s, cloud=%s, file_id=%s): %s",
                resource_id,
                report["cloud_name"],
                report["file_id"],
                report["netdisk_error"],
            )
            try:
                from src.db.logs import insert_system_log
                insert_system_log(
                    log_type="cleanup",
                    action="resource.delete.netdisk_failed",
                    query_text=f"ID={resource_id} | {report['cloud_name']} | {report['file_id'] or report['share_link']}",
                    status_code=502,
                    error_message=report["netdisk_error"],
                    result_count=0,
                )
            except Exception:
                pass
            if not force_delete_record:
                return False, f"网盘物理删除失败，已保留本地记录：{report['netdisk_error']}", report

    # 删除本地数据库记录
    success, message, deleted_rec = delete_resource_by_id(resource_id)
    if not success:
        return False, message, report

    report["record_deleted"] = True

    try:
        from src.db.temp_shares import mark_temp_share_deleted_by_url_or_file
        mark_temp_share_deleted_by_url_or_file(
            url=resource.get("share_link"),
            file_id=resource.get("file_id"),
        )
    except Exception as temp_err:
        logger.warning(f"同步标记 temp_share 删除状态异常: {temp_err}")

    try:
        from src.db.logs import insert_system_log
        insert_system_log(
            log_type="cleanup",
            action="resource.delete",
            query_text=f"ID={resource_id} | {report['cloud_name']} | netdisk={report['netdisk_status']}",
            status_code=200,
            error_message=report["netdisk_error"] if report["netdisk_status"] == "failed" else None,
            result_count=1,
        )
    except Exception:
        pass

    if not delete_netdisk_file:
        final_msg = "已成功删除资源本地记录"
    elif report["netdisk_status"] == "deleted":
        final_msg = "已成功从系统及物理网盘删除资源"
    elif report["netdisk_status"] == "skipped":
        final_msg = "已删除资源本地记录（该资源无网盘 file_id，跳过物理网盘删除）"
    else:
        final_msg = f"已强制删除本地记录，但网盘物理删除失败：{report['netdisk_error']}"

    return True, final_msg, report


def delete_resource_and_share(resource_id: int, delete_netdisk_file: bool = False):
    """
    删除资源（兼容旧调用签名，返回 (success, message)）。
    """
    success, message, _ = delete_resource_with_report(
        resource_id,
        delete_netdisk_file=delete_netdisk_file,
        force_delete_record=False,
    )
    return success, message

