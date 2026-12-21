from flask import Blueprint, Response, jsonify, redirect, render_template, request, url_for
import concurrent.futures
import datetime
import json
import logging
import threading
import urllib.parse

logger = logging.getLogger(__name__)

from src.services.account_csv_service import (
    export_accounts_csv,
    generate_accounts_template_csv,
    import_accounts_from_csv,
)

from src.db.credentials import delete_cookie, get_cookie_by_cloud_name, save_cookie
from src.db.accounts import (
    create_account,
    update_account,
    delete_account,
    get_account_by_id,
    get_all_accounts,
    get_accounts_by_cloud,
)
from src.services.account_pool_manager import AccountPoolManager
from src.services.system_config_service import (
    get_public_search_api_config,
    get_allow_excel_download_config,
    get_pc_qr_code_config,
    is_pc_qr_code_enabled,
    save_pc_qr_code_config,
    get_frontend_github_config,
    get_frontend_disclaimer_config,
    get_frontend_copyright_config,
    get_frontend_disclaimer_text,
    get_frontend_copyright_text,
    get_frontend_seo_config,
    is_frontend_github_enabled,
    is_frontend_footer_text_enabled,
    is_frontend_disclaimer_enabled,
    is_frontend_copyright_enabled,
    save_frontend_github_config,
    save_frontend_footer_text,
    save_frontend_disclaimer_config,
    save_frontend_copyright_config,
    save_frontend_disclaimer_text,
    save_frontend_copyright_text,
    get_frontend_link_check_config,

    get_frontend_display_netdisk_config,
    get_dynamic_transfer_netdisk_config,
    get_frontend_link_mode,
    get_transfer_target_dir,
    get_sensitive_words_config,
    get_ad_filter_config,
    get_custom_ad_injection_config,
    get_storage_cleanup_config,
    get_search_scheduler_config,
    get_link_check_proxy,
    get_api_mode_config,
    save_api_mode_config,
    get_security_config,
    save_security_config,
    add_ip_to_blacklist,
    remove_ip_from_blacklist,
    save_public_search_api_config,

    save_allow_excel_download_config,
    save_frontend_link_check_config,
    save_frontend_display_netdisk_config,
    save_dynamic_transfer_netdisk_config,
    save_frontend_link_mode,
    save_transfer_target_dir,
    save_sensitive_words_config,
    save_ad_filter_config,
    save_custom_ad_injection_config,
    save_storage_cleanup_config,
    save_search_scheduler_config,
    save_link_check_proxy,
)
from src.services.telegram_channel_service import (
    add_tg_channel,
    delete_tg_channel,
    get_tg_channel_items,
    normalize_tg_channel,
    save_tg_channel_health,
    set_all_tg_channels_enabled,
    set_tg_channel_enabled,
)
from src.services.telegram_search_service import test_telegram_connection
from src.utils.auth_utils import token_required
from src.utils.netdisk_utils import (
    FRONTEND_DISPLAY_NETDISK_OPTIONS,
    LINK_CHECK_NETDISK_OPTIONS,
    DYNAMIC_TRANSFER_NETDISK_OPTIONS,
)

system_config_bp = Blueprint("system_config", __name__)

DYNAMIC_TRANSFER_STATUS_CONFIGS = [
    {
        "cloud_name": "百度网盘",
        "credential_type": "Cookie",
        "min_length": 50,
    },
    {
        "cloud_name": "夸克网盘",
        "credential_type": "Cookie",
        "min_length": 50,
    },
    {
        "cloud_name": "阿里云盘",
        "credential_type": "Refresh Token",
        "min_length": 20,
    },
    {
        "cloud_name": "UC网盘",
        "credential_type": "Cookie",
        "min_length": 50,
    },
    {
        "cloud_name": "迅雷网盘",
        "credential_type": "Refresh Token",
        "min_length": 20,
    },
    {
        "cloud_name": "光鸭云盘",
        "credential_type": "Access Token / Refresh Token",
        "min_length": 10,
    },
    {
        "cloud_name": "悟空网盘",
        "credential_type": "Cookie / Session Token",
        "min_length": 10,
    },
    {
        "cloud_name": "移动云盘",
        "credential_type": "Authorization / Token",
        "min_length": 10,
    },
]


def save_or_delete_credential(cloud_name: str, credential: str):
    """
    有值则保存，无值则删除对应凭证。
    删除不存在的记录也视为成功，便于前端直接通过清空输入框来移除配置。
    """
    if credential:
        return save_cookie(cloud_name, credential)

    if get_cookie_by_cloud_name(cloud_name) is None:
        return True, "云盘凭证已清空"

    return delete_cookie(cloud_name)


def _build_dynamic_transfer_statuses():
    statuses = []
    enabled_count = 0

    from src.db.accounts import get_accounts_by_cloud
    for config in DYNAMIC_TRANSFER_STATUS_CONFIGS:
        cloud_name = config["cloud_name"]
        credential_type = config["credential_type"]
        accounts = get_accounts_by_cloud(
            cloud_name, only_active=False, only_valid=False, account_role="transfer"
        )
        active_valid = [a for a in accounts if a.get("is_active") == 1 and a.get("is_valid") == 1]
        active_invalid = [a for a in accounts if a.get("is_active") == 1 and a.get("is_valid") != 1]

        if active_valid:
            status = {
                "cloud_name": cloud_name,
                "credential_type": credential_type,
                "status": "enabled",
                "title": f"就绪 ({len(active_valid)}号)",
                "description": f"账号池中有 {len(active_valid)} 个可用转存账号，已纳入动态调度与负载均衡池。",
            }
            enabled_count += 1
        elif active_invalid:
            status = {
                "cloud_name": cloud_name,
                "credential_type": credential_type,
                "status": "invalid",
                "title": "待检/失效",
                "description": f"已添加 {len(active_invalid)} 个账号但已被标记失效，建议前往「网盘账号」重新测活或更新凭证。",
            }
        else:
            status = {
                "cloud_name": cloud_name,
                "credential_type": credential_type,
                "status": "missing",
                "title": "未配置",
                "description": f"账号池中暂无可用账号，动态转存时会回退原始链接。",
            }

        statuses.append(status)

    return {
        "statuses": statuses,
        "summary": {
            "enabled_count": enabled_count,
            "total_count": len(DYNAMIC_TRANSFER_STATUS_CONFIGS),
        },
    }


@system_config_bp.route("/admin/api-config", methods=["GET"])
@token_required
def api_config_page():
    tab = request.args.get("tab", "config")
    return render_template(
        "admin_api_config.html",
        active_page="config_api",
        current_tab=tab,
    )


@system_config_bp.route("/admin/frontend-config", methods=["GET"])
@token_required
def frontend_config_page():
    from src.services.theme_service import get_available_themes
    from src.services.system_config_service import (
        get_active_theme,
        get_site_logo,
        get_site_name,
        is_resource_request_enabled,
        is_hot_searches_enabled,
        get_hot_searches_config,
        get_community_qr_config,
    )

    tab = request.args.get("tab", "appearance")
    if tab not in ("appearance", "seo", "strategies"):
        tab = "appearance"

    frontend_config = get_frontend_display_netdisk_config()
    api_mode_config = get_api_mode_config()
    link_check_config = get_frontend_link_check_config()
    dynamic_transfer_config = get_dynamic_transfer_netdisk_config()
    allow_excel = get_allow_excel_download_config()
    frontend_link_mode = get_frontend_link_mode()
    hot_search_config = get_hot_searches_config()
    hot_words = hot_search_config["words"]
    return render_template(
        "admin_frontend_config.html",
        frontend_netdisk_options=FRONTEND_DISPLAY_NETDISK_OPTIONS,
        link_check_netdisk_options=LINK_CHECK_NETDISK_OPTIONS,
        dynamic_transfer_netdisk_options=DYNAMIC_TRANSFER_NETDISK_OPTIONS,
        enabled_netdisks=set(frontend_config.get("enabled_netdisks", [])),
        link_check_netdisks=set(link_check_config.get("enabled_check_pans", [])),
        dynamic_transfer_netdisks=set(dynamic_transfer_config.get("enabled_netdisks", [])),
        enable_link_check=link_check_config.get("enable_link_check", True),
        enable_frontend=api_mode_config.get("enable_frontend", True),
        allow_excel_download=allow_excel.get("enabled", True),
        enable_pc_qr_code=is_pc_qr_code_enabled(),
        enable_frontend_github=is_frontend_github_enabled(),
        enable_frontend_footer_text=is_frontend_footer_text_enabled(),
        frontend_footer_text=get_frontend_github_config().get("footer_text", ""),
        enable_frontend_disclaimer=is_frontend_disclaimer_enabled(),
        frontend_disclaimer_text=get_frontend_disclaimer_text(),
        enable_frontend_copyright=is_frontend_copyright_enabled(),
        frontend_copyright_text=get_frontend_copyright_text(),
        enable_resource_request=is_resource_request_enabled(),
        enable_hot_searches=is_hot_searches_enabled(),
        hot_search_words=hot_words,
        hot_search_words_text="\n".join(hot_words),
        use_top_hot_searches=hot_search_config["use_top_searches"],
        hot_search_top_limit=hot_search_config["top_limit"],
        frontend_link_mode=frontend_link_mode if isinstance(frontend_link_mode, str) else frontend_link_mode.get("mode", "view"),
        active_page="config_frontend",
        current_tab=tab,
        themes=get_available_themes(),
        active_theme=get_active_theme(),
        current_site_logo=get_site_logo(),
        current_site_name=get_site_name(),
        frontend_seo_config=get_frontend_seo_config(),
        community_qr_config=get_community_qr_config(),
    )


@system_config_bp.route("/api/theme/switch", methods=["POST"])
@token_required
def api_switch_theme():
    """切换前台主题模板接口"""
    from src.services.theme_service import switch_theme
    data = request.get_json() or {}
    theme_id = (data.get("theme_id") or "").strip()
    if not theme_id:
        return jsonify({"success": False, "message": "缺少主题标识"}), 400
    if switch_theme(theme_id):
        return jsonify({"success": True, "message": f"成功切换前台主题为 [{theme_id}]", "theme_id": theme_id})
    return jsonify({"success": False, "message": "切换主题失败，未知的主题标识"}), 400


@system_config_bp.route("/api/site/branding/save", methods=["POST"])
@token_required
def api_save_site_branding():
    """保存全局站点品牌名称与 Logo"""
    from src.services.system_config_service import save_site_logo, save_site_name, get_site_logo, get_site_name
    data = request.get_json() or {}
    logo_url = (data.get("logo_url") or "").strip()
    site_name = (data.get("site_name") or "").strip()
    if logo_url:
        save_site_logo(logo_url)
    if site_name:
        save_site_name(site_name)
    return jsonify({
        "success": True,
        "message": "站点品牌配置保存成功",
        "site_logo": get_site_logo(),
        "site_name": get_site_name(),
    })


@system_config_bp.route("/api/frontend/resource-request/save", methods=["POST"])
@token_required
def api_save_resource_request_config():
    """保存求片功能展示开关"""
    from src.services.system_config_service import save_resource_request_config
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", True))
    if save_resource_request_config(enabled):
        msg = "求片入口已启用" if enabled else "求片入口已关闭"
        return jsonify({"success": True, "message": msg, "enabled": enabled})
    return jsonify({"success": False, "message": "保存求片配置失败"}), 500


@system_config_bp.route("/api/frontend/hot-searches/save", methods=["POST"])
@token_required
def api_save_hot_searches_config():
    """保存热搜推荐词配置"""
    from src.services.system_config_service import save_hot_searches_config
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", True))
    use_top_searches = bool(data.get("use_top_searches", False))
    top_limit = data.get("top_limit", 10)
    words = data.get("words", [])
    if isinstance(words, str):
        words = [w.strip() for w in words.replace("\r", "\n").split("\n") if w.strip()]
    elif isinstance(words, list):
        words = [str(w).strip() for w in words if str(w).strip()]
    if save_hot_searches_config(enabled, words, use_top_searches, top_limit):
        return jsonify({
            "success": True,
            "message": "热搜词配置已保存",
            "enabled": enabled,
            "words": words,
            "use_top_searches": use_top_searches,
            "top_limit": top_limit,
        })
    return jsonify({"success": False, "message": "保存热搜词配置失败"}), 500


@system_config_bp.route("/api/site/logo/upload", methods=["POST"])
@token_required
def api_upload_site_logo():
    """上传自定义全局站点 Logo"""
    import os, time
    from src.services.system_config_service import save_site_logo

    if "file" not in request.files:
        return jsonify({"success": False, "message": "未检测到上传文件"}), 400
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"success": False, "message": "未选择文件"}), 400

    allowed_exts = {".png", ".jpg", ".jpeg", ".webp", ".ico", ".gif"}
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in allowed_exts:
        return jsonify({"success": False, "message": f"不支持的文件类型: {ext}，仅支持 PNG/JPG/WEBP/ICO/GIF 格式"}), 400

    filename = f"logo_{int(time.time())}{ext}"
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    upload_dir = os.path.join(base_dir, "static", "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    target_path = os.path.join(upload_dir, filename)
    file.save(target_path)

    relative_url = f"/static/uploads/{filename}"
    save_site_logo(relative_url)
    return jsonify({"success": True, "message": "Logo 上传并替换成功", "logo_url": relative_url})



@system_config_bp.route("/admin/system-config", methods=["GET"])
@token_required
def system_config_page():
    tab = request.args.get("tab", "storage")
    # 网盘账号池已独立为单独页面；广告管理已并入转存管理
    if tab == "accounts":
        return redirect(url_for("system_config.cloud_accounts_page"))
    if tab == "ads":
        tab = "storage"
    return render_template(
        "system_config.html",
        frontend_netdisk_options=FRONTEND_DISPLAY_NETDISK_OPTIONS,
        active_page="config_system",
        current_tab=tab,
    )


@system_config_bp.route("/admin/cloud-accounts", methods=["GET"])
@token_required
def cloud_accounts_page():
    return render_template("cloud_accounts.html", active_page="accounts")


@system_config_bp.route("/admin/ad-studio", methods=["GET"])
@token_required
def ad_studio_page():
    """独立全宽「引流素材」文件管理器与云端引流小号浏览工作台。"""
    return render_template("admin_ad_studio.html", active_page="ad_studio")


@system_config_bp.route("/admin/api/frontend-display-netdisks", methods=["GET"])
@token_required
def get_frontend_display_netdisks():
    config = get_frontend_display_netdisk_config()
    return jsonify(
        {
            "success": True,
            "options": FRONTEND_DISPLAY_NETDISK_OPTIONS,
            "enabled_netdisks": config["enabled_netdisks"],
        }
    )


@system_config_bp.route("/admin/api/frontend-display-netdisks", methods=["PUT"])
@token_required
def update_frontend_display_netdisks():
    data = request.get_json() or {}
    enabled_netdisks = data.get("enabled_netdisks", [])

    if not save_frontend_display_netdisk_config(enabled_netdisks):
        return jsonify({"success": False, "message": "前端显示网盘配置保存失败，请至少选择一个网盘"}), 400

    return jsonify({"success": True, "message": "前端显示网盘配置保存成功"})


@system_config_bp.route("/admin/api/dynamic-transfer-netdisks", methods=["GET"])
@token_required
def get_dynamic_transfer_netdisks():
    config = get_dynamic_transfer_netdisk_config()
    return jsonify(
        {
            "success": True,
            "options": DYNAMIC_TRANSFER_NETDISK_OPTIONS,
            "enabled_netdisks": config["enabled_netdisks"],
        }
    )


@system_config_bp.route("/admin/api/dynamic-transfer-netdisks", methods=["PUT"])
@token_required
def update_dynamic_transfer_netdisks():
    data = request.get_json() or {}
    enabled_netdisks = data.get("enabled_netdisks", [])

    if not isinstance(enabled_netdisks, list):
        return jsonify({"success": False, "message": "动态转存网盘配置格式错误"}), 400

    if not save_dynamic_transfer_netdisk_config(enabled_netdisks):
        return jsonify({"success": False, "message": "动态转存网盘配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "动态转存生效网盘配置保存成功",
        "data": {
            "options": DYNAMIC_TRANSFER_NETDISK_OPTIONS,
            "enabled_netdisks": enabled_netdisks,
        }
    })


@system_config_bp.route("/admin/api/frontend-link-mode", methods=["GET"])
@token_required
def get_frontend_link_mode_config():
    return jsonify({"success": True, "mode": get_frontend_link_mode()})


@system_config_bp.route("/admin/api/frontend-link-mode", methods=["PUT"])
@token_required
def update_frontend_link_mode_config():
    data = request.get_json() or {}
    mode = data.get("mode", "")

    if not save_frontend_link_mode(mode):
        return jsonify({"success": False, "message": "前端出链模式保存失败"}), 400

    return jsonify({"success": True, "message": "前端出链模式保存成功"})


@system_config_bp.route("/admin/api/pc-qr-code-config", methods=["GET"])
@token_required
def get_pc_qr_code_api():
    config = get_pc_qr_code_config()
    return jsonify({"success": True, "enabled": config["enabled"]})


@system_config_bp.route("/admin/api/pc-qr-code-config", methods=["PUT"])
@token_required
def update_pc_qr_code_api():
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", True))

    if not save_pc_qr_code_config(enabled):
        return jsonify({"success": False, "message": "PC转存二维码引导配置保存失败"}), 400

    return jsonify({"success": True, "message": f"PC转存二维码引导已{'开启' if enabled else '关闭'}"})


@system_config_bp.route("/admin/api/community-qr-config", methods=["GET"])
@token_required
def get_community_qr_api():
    from src.services.system_config_service import get_community_qr_config

    return jsonify({"success": True, "config": get_community_qr_config()})


@system_config_bp.route("/admin/api/community-qr-config", methods=["PUT"])
@token_required
def update_community_qr_api():
    from src.services.system_config_service import save_community_qr_config

    data = request.get_json(silent=True) or {}
    try:
        updated = save_community_qr_config(data)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        logger.error("保存前台社群引流二维码配置失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "message": "保存配置失败"}), 500
    return jsonify({"success": True, "message": "社群引流二维码配置已保存", "config": updated})


@system_config_bp.route("/admin/api/community-qr/upload", methods=["POST"])
@token_required
def upload_community_qr_api():
    from src.services.system_config_service import save_community_qr_upload

    if "file" not in request.files:
        return jsonify({"success": False, "message": "未检测到上传的图片文件"}), 400
    file_obj = request.files["file"]
    slot = str(request.form.get("slot") or "primary").strip().lower()
    try:
        res = save_community_qr_upload(file_obj, slot=slot)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        logger.error("上传社群引流二维码图片失败: %s", exc, exc_info=True)
        return jsonify({"success": False, "message": "上传二维码图片失败"}), 500
    return jsonify({
        "success": True,
        "message": "二维码上传并保存成功",
        **res,
    })


@system_config_bp.route("/admin/api/frontend-github-config", methods=["GET"])
@token_required
def get_frontend_github_api():
    config = get_frontend_github_config()
    return jsonify({"success": True, **config})


@system_config_bp.route("/admin/api/frontend-github-config", methods=["PUT"])
@token_required
def update_frontend_github_api():
    data = request.get_json() or {}
    footer_text = data.get("footer_text")
    if "footer_text" in data and not isinstance(footer_text, str):
        return jsonify({"success": False, "message": "页脚文字必须是文本"}), 400

    saved = True
    if "enabled" in data:
        saved = save_frontend_github_config(enabled=bool(data["enabled"]))
    if saved and "footer_enabled" in data:
        saved = save_frontend_github_config(footer_enabled=bool(data["footer_enabled"]))
    if saved and "footer_text" in data:
        saved = save_frontend_footer_text(footer_text)

    if not saved:
        return jsonify({"success": False, "message": "前台配置保存失败"}), 400

    if "footer_enabled" in data and "footer_text" not in data and "enabled" not in data:
        status = "开启" if bool(data["footer_enabled"]) else "关闭"
        return jsonify({"success": True, "message": f"页脚文字展示已{status}"})
    if "footer_text" in data and "enabled" not in data:
        return jsonify({"success": True, "message": "前台页脚文字已保存"})
    return jsonify({"success": True, "message": f"前台 GitHub 标识展示已{'开启' if bool(data.get('enabled', True)) else '关闭'}"})


@system_config_bp.route("/admin/api/frontend-disclaimer-config", methods=["GET"])
@token_required
def get_frontend_disclaimer_api():
    config = get_frontend_disclaimer_config()
    return jsonify({"success": True, "disclaimer_text": config["text"], "enabled": config["enabled"]})


@system_config_bp.route("/admin/api/frontend-disclaimer-config", methods=["PUT"])
@token_required
def update_frontend_disclaimer_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "免责声明配置格式无效"}), 400
    
    enabled = data.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return jsonify({"success": False, "message": "免责声明开关格式无效"}), 400
        
    disclaimer_text = data.get("disclaimer_text")
    if disclaimer_text is not None:
        if not isinstance(disclaimer_text, str):
            return jsonify({"success": False, "message": "免责声明必须是文本"}), 400
        if len(disclaimer_text) > 1000:
            return jsonify({"success": False, "message": "免责声明不能超过 1000 个字符"}), 400

    if not save_frontend_disclaimer_config(enabled=enabled, text=disclaimer_text):
        return jsonify({"success": False, "message": "免责声明保存失败"}), 400

    if enabled is not None and disclaimer_text is None:
        status = "开启" if enabled else "关闭"
        return jsonify({"success": True, "message": f"免责声明已{status}"})
    return jsonify({"success": True, "message": "免责声明已保存"})


@system_config_bp.route("/admin/api/frontend-copyright-config", methods=["GET"])
@token_required
def get_frontend_copyright_api():
    config = get_frontend_copyright_config()
    return jsonify({"success": True, "copyright_text": config["text"], "enabled": config["enabled"]})


@system_config_bp.route("/admin/api/frontend-copyright-config", methods=["PUT"])
@token_required
def update_frontend_copyright_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "版权配置格式无效"}), 400

    enabled = data.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return jsonify({"success": False, "message": "版权开关格式无效"}), 400

    copyright_text = data.get("copyright_text")
    if copyright_text is not None:
        if not isinstance(copyright_text, str):
            return jsonify({"success": False, "message": "版权信息必须是文本"}), 400
        if len(copyright_text) > 100:
            return jsonify({"success": False, "message": "版权信息不能超过 100 个字符"}), 400

    if not save_frontend_copyright_config(enabled=enabled, text=copyright_text):
        return jsonify({"success": False, "message": "版权信息保存失败"}), 400

    if enabled is not None and copyright_text is None:
        status = "开启" if enabled else "关闭"
        return jsonify({"success": True, "message": f"版权展示已{status}"})
    return jsonify({"success": True, "message": "版权信息已保存"})


@system_config_bp.route("/admin/api/frontend-seo-config", methods=["GET"])
@token_required
def get_frontend_seo_api():
    return jsonify({"success": True, "config": get_frontend_seo_config()})


@system_config_bp.route("/admin/api/frontend-seo-config", methods=["PUT"])
@token_required
def update_frontend_seo_api():
    from src.services.system_config_service import save_frontend_seo_config

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "SEO 配置格式无效"}), 400

    existing_seo_config = get_frontend_seo_config()

    clean_config = {}
    for page_type in ("home", "search", "detail"):
        existing_page = existing_seo_config.get(page_type, {})
        page_config = data.get(page_type, existing_page)
        if not isinstance(page_config, dict):
            return jsonify({"success": False, "message": "请完整填写首页、搜索页和详情页 SEO 配置"}), 400
        clean_page = {}
        for field, max_length in (("title", 200), ("description", 500), ("keywords", 500)):
            value = page_config.get(field, existing_page.get(field, ""))
            if not isinstance(value, str):
                return jsonify({"success": False, "message": "标题、描述和关键词必须是文本"}), 400
            value = value.strip()
            if field == "title" and not value:
                return jsonify({"success": False, "message": f"{page_type}页标题不能为空"}), 400
            if len(value) > max_length:
                return jsonify({"success": False, "message": f"{field} 最多 {max_length} 个字符"}), 400
            clean_page[field] = value
        if page_type == "detail":
            detail_enabled = page_config.get("enabled", existing_page.get("enabled", False))
            if not isinstance(detail_enabled, bool):
                return jsonify({"success": False, "message": "资源详情页开关格式无效"}), 400
            clean_page["enabled"] = detail_enabled
            from src.services.system_config_service import normalize_site_url
            site_url = normalize_site_url(page_config.get("site_url", existing_page.get("site_url", "")))
            if site_url is None:
                return jsonify({"success": False, "message": "站点根地址无效（需以 http:// 或 https:// 开头，不含参数）"}), 400
            clean_page["site_url"] = site_url
        clean_config[page_type] = clean_page

    existing_friend_links = existing_seo_config.get("friend_links", {"enabled": False, "items": []})
    friend_links = data.get("friend_links", existing_friend_links)
    if not isinstance(friend_links, dict) or not isinstance(friend_links.get("enabled"), bool):
        return jsonify({"success": False, "message": "友情链接开关格式无效"}), 400
    items = friend_links.get("items", [])
    if not isinstance(items, list) or len(items) > 50:
        return jsonify({"success": False, "message": "友情链接最多配置 50 条"}), 400
    clean_items = []
    from urllib.parse import urlparse
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("url"), str):
            return jsonify({"success": False, "message": "友情链接格式无效"}), 400
        name, url = item["name"].strip(), item["url"].strip()
        if not name and not url:
            continue
        parsed_url = urlparse(url)
        if not name or len(name) > 50 or len(url) > 500 or parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            return jsonify({"success": False, "message": "友情链接名称或网址无效（网址需以 http:// 或 https:// 开头）"}), 400
        clean_items.append({"name": name, "url": url})
    clean_config["friend_links"] = {"enabled": friend_links["enabled"], "items": clean_items}

    existing_announcement = existing_seo_config.get(
        "announcement", {"enabled": True, "text": "每日持续更新，热门影视与网盘资源一站搜索。"}
    )
    announcement = data.get("announcement", existing_announcement)
    if not isinstance(announcement, dict) or not isinstance(announcement.get("enabled"), bool):
        return jsonify({"success": False, "message": "站点公告开关格式无效"}), 400
    announcement_text = announcement.get("text", "")
    if not isinstance(announcement_text, str) or len(announcement_text.strip()) > 1000:
        return jsonify({"success": False, "message": "站点公告最多 1000 个字符"}), 400
    clean_config["announcement"] = {
        "enabled": announcement["enabled"],
        "text": announcement_text.strip(),
    }

    if not save_frontend_seo_config(clean_config):
        return jsonify({"success": False, "message": "SEO 配置保存失败"}), 500
    return jsonify({"success": True, "message": "前台 SEO 配置已保存"})




@system_config_bp.route("/admin/api/public-search-api-config", methods=["GET"])
@token_required
def get_public_search_api():
    config = get_public_search_api_config()
    return jsonify({"success": True, "enabled": config["enabled"]})


@system_config_bp.route("/admin/api/public-search-api-config", methods=["PUT"])
@token_required
def update_public_search_api():
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", True))

    if not save_public_search_api_config(enabled):
        return jsonify({"success": False, "message": "公开聚合接口配置保存失败"}), 400

    return jsonify(
        {
            "success": True,
            "message": "公开聚合接口已开启" if enabled else "公开聚合接口已关闭",
        }
    )


@system_config_bp.route("/admin/api/allow-excel-download-config", methods=["GET"])
@token_required
def get_allow_excel_download():
    config = get_allow_excel_download_config()
    return jsonify({"success": True, "enabled": config["enabled"]})


@system_config_bp.route("/admin/api/allow-excel-download-config", methods=["PUT"])
@token_required
def update_allow_excel_download():
    data = request.get_json() or {}
    enabled = bool(data.get("enabled", True))

    if not save_allow_excel_download_config(enabled):
        return jsonify({"success": False, "message": "Excel 导出配置保存失败"}), 400

    return jsonify(
        {
            "success": True,
            "message": "已允许前台下载 Excel" if enabled else "已禁止前台下载 Excel",
        }
    )


@system_config_bp.route("/admin/api/frontend-link-check-config", methods=["GET"])
@token_required
def get_frontend_link_check_route():
    config = get_frontend_link_check_config()
    return jsonify({
        "success": True,
        "enable_link_check": config["enable_link_check"],
        "enabled_check_pans": config.get("enabled_check_pans", LINK_CHECK_NETDISK_OPTIONS),
    })


@system_config_bp.route("/admin/api/frontend-link-check-config", methods=["PUT"])
@token_required
def update_frontend_link_check_route():
    data = request.get_json() or {}
    enable_link_check = bool(data.get("enable_link_check", True))
    enabled_check_pans = data.get("enabled_check_pans")

    if not save_frontend_link_check_config(enable_link_check, enabled_check_pans):
        return jsonify({"success": False, "message": "前台测活配置保存失败"}), 400

    saved_config = get_frontend_link_check_config()
    return jsonify({
        "success": True,
        "message": "前台测活与过滤配置保存成功",
        "data": {
            "enable_link_check": saved_config["enable_link_check"],
            "enabled_check_pans": saved_config["enabled_check_pans"],
        }
    })


@system_config_bp.route("/admin/api/link-check-proxy-config", methods=["GET"])
@token_required
def get_link_check_proxy_route():
    return jsonify({"success": True, "proxy": get_link_check_proxy()})


@system_config_bp.route("/admin/api/link-check-proxy-config", methods=["PUT"])
@token_required
def update_link_check_proxy_route():
    data = request.get_json() or {}
    try:
        saved = save_link_check_proxy(data.get("proxy", ""))
    except ValueError as err:
        return jsonify({"success": False, "message": str(err)}), 400
    if not saved:
        return jsonify({"success": False, "message": "测活代理配置保存失败"}), 400

    proxy = get_link_check_proxy()
    return jsonify({
        "success": True,
        "message": "测活代理已启用" if proxy else "测活代理已关闭，测活请求将直连",
        "proxy": proxy,
    })


@system_config_bp.route("/admin/api/proxy/test", methods=["POST"])
@token_required
def test_proxy_connectivity_route():
    from src.utils.proxy_utils import test_proxy_connectivity

    data = request.get_json() or {}
    proxy_url = str(data.get("proxy") or "").strip()
    target_url = str(data.get("target_url") or "https://t.me/s/telegram").strip()
    try:
        result = test_proxy_connectivity(proxy_url, target_url=target_url, timeout=10)
    except ValueError as err:
        return jsonify({"success": False, "message": str(err)}), 400
    return jsonify(result), (200 if result.get("success") else 502)


@system_config_bp.route("/admin/api/credential-config", methods=["GET"])
@token_required
def get_credential_config():
    baidu_cookie = get_cookie_by_cloud_name("百度网盘")
    quark_cookie = get_cookie_by_cloud_name("夸克网盘")
    aliyun_token = get_cookie_by_cloud_name("阿里云盘")
    uc_cookie = get_cookie_by_cloud_name("UC网盘")
    xunlei_raw = get_cookie_by_cloud_name("迅雷网盘") or ""
    guangya_token = get_cookie_by_cloud_name("光鸭云盘")
    wukong_cookie = get_cookie_by_cloud_name("悟空网盘")
    caiyun_token = get_cookie_by_cloud_name("移动云盘")
    try:
        xunlei_config = json.loads(xunlei_raw) if xunlei_raw else {}
        if not isinstance(xunlei_config, dict):
            xunlei_config = {"refresh_token": str(xunlei_raw).strip()}
    except Exception:
        xunlei_config = {"refresh_token": str(xunlei_raw).strip()} if xunlei_raw else {}
    dynamic_transfer_status = _build_dynamic_transfer_statuses()
    return jsonify(
        {
            "baidu_cookie": baidu_cookie,
            "quark_cookie": quark_cookie,
            "aliyun_token": aliyun_token,
            "uc_cookie": uc_cookie,
            "xunlei_refresh_token": xunlei_config.get("refresh_token", ""),
            "xunlei_captcha_sign": xunlei_config.get("captcha_sign", ""),
            "xunlei_user_id": xunlei_config.get("user_id", ""),
            "guangya_token": guangya_token,
            "wukong_cookie": wukong_cookie,
            "caiyun_token": caiyun_token,
            "dynamic_transfer_statuses": dynamic_transfer_status["statuses"],
            "dynamic_transfer_summary": dynamic_transfer_status["summary"],
        }
    )


@system_config_bp.route("/admin/api/credential-config", methods=["POST"])
@token_required
def save_credential_config():
    data = request.get_json() or {}
    baidu_cookie = data.get("baidu_cookie", "")
    quark_cookie = data.get("quark_cookie", "")
    aliyun_token = data.get("aliyun_token", "")
    uc_cookie = data.get("uc_cookie", "")
    xunlei_refresh_token = data.get("xunlei_refresh_token", "")
    xunlei_captcha_sign = data.get("xunlei_captcha_sign", "")
    xunlei_user_id = data.get("xunlei_user_id", "")
    guangya_token = data.get("guangya_token", "")
    wukong_cookie = data.get("wukong_cookie", "")
    caiyun_token = data.get("caiyun_token", "")

    for cloud_name, credential in [
        ("百度网盘", baidu_cookie),
        ("夸克网盘", quark_cookie),
        ("阿里云盘", aliyun_token),
        ("UC网盘", uc_cookie),
        ("光鸭云盘", guangya_token),
        ("悟空网盘", wukong_cookie),
        ("移动云盘", caiyun_token),
    ]:
        success, message = save_or_delete_credential(cloud_name, credential)
        if not success:
            return jsonify({"success": False, "message": message}), 500

    xunlei_credential = ""
    if xunlei_refresh_token:
        xunlei_credential = json.dumps(
            {
                "refresh_token": xunlei_refresh_token,
                "captcha_sign": xunlei_captcha_sign,
                "user_id": xunlei_user_id,
            },
            ensure_ascii=False,
        )

    success, message = save_or_delete_credential("迅雷网盘", xunlei_credential)
    if not success:
        return jsonify({"success": False, "message": message}), 500

    return jsonify({"success": True, "message": "云盘凭证保存成功"})


# ==================== 多账号池管理 API ====================

@system_config_bp.route("/admin/api/accounts", methods=["GET"])
@token_required
def list_accounts_api():
    cloud_name = request.args.get("cloud_name")
    account_role = request.args.get("account_role") or None
    accounts = get_all_accounts(cloud_name=cloud_name, account_role=account_role)

    total_space = sum(int(a.get("total_space_bytes") or 0) for a in accounts)
    used_space = sum(int(a.get("used_space_bytes") or 0) for a in accounts)
    left_space = sum(int(a.get("left_space_bytes") or 0) for a in accounts)
    active_count = sum(1 for a in accounts if a.get("is_active"))
    valid_count = sum(1 for a in accounts if a.get("is_valid") and a.get("is_active"))
    ad_source_count = sum(1 for a in accounts if a.get("account_role") == "ad_source")

    return jsonify({
        "success": True,
        "accounts": accounts,
        "summary": {
            "total_count": len(accounts),
            "active_count": active_count,
            "valid_count": valid_count,
            "ad_source_count": ad_source_count,
            "total_space_bytes": total_space,
            "used_space_bytes": used_space,
            "left_space_bytes": left_space,
        }
    })


@system_config_bp.route("/admin/api/accounts", methods=["POST"])
@token_required
def create_account_api():
    data = request.get_json() or {}
    cloud_name = str(data.get("cloud_name", "")).strip()
    credential = str(data.get("credential", "")).strip()
    account_name = str(data.get("account_name", "")).strip()

    if not cloud_name or not credential:
        return jsonify({"success": False, "message": "网盘平台与账号凭证不能为空"}), 400

    if not account_name:
        account_name = f"{cloud_name}-账号"
        data["account_name"] = account_name

    account_id = create_account(data)
    if not account_id:
        return jsonify({"success": False, "message": "创建账号失败"}), 500

    auto_test = data.get("auto_test", True)
    if auto_test:
        def _bg_test(acc_id):
            try:
                mgr = AccountPoolManager.get_instance()
                mgr.inspect_and_refresh_account(acc_id)
            except Exception as e:
                logger.error(f"后台自动测活异常 account_id={acc_id}: {e}")

        threading.Thread(target=_bg_test, args=(account_id,), daemon=True).start()

    new_acc = get_account_by_id(account_id)
    return jsonify({
        "success": True,
        "message": "账号保存成功" + ("，已在后台启动自动测活与容量探测" if auto_test else ""),
        "account": new_acc,
        "is_testing": bool(auto_test),
        "test_result": {"tested": False, "async": bool(auto_test)},
    })


@system_config_bp.route("/admin/api/accounts/<int:account_id>", methods=["PUT"])
@token_required
def update_account_api(account_id: int):
    data = request.get_json() or {}
    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": "账号不存在"}), 404

    success = update_account(account_id, data)
    if not success:
        return jsonify({"success": False, "message": "更新账号失败"}), 500

    # 若后台修改了凭证或扩展字段，立即清理进程内令牌轮换缓存，避免旧失效令牌覆写新凭证
    if "credential" in data or "extra_data" in data:
        from src.clients.aliyun_client import invalidate_aliyun_account_cache
        from src.clients.xunlei_client import invalidate_xunlei_account_cache

        invalidate_xunlei_account_cache(account_id)
        invalidate_aliyun_account_cache(account_id)

    auto_test = data.get("auto_test", False) or data.get("retest", False) or ("credential" in data and data["credential"] != existing.get("credential"))
    if auto_test:
        def _bg_test(acc_id):
            try:
                mgr = AccountPoolManager.get_instance()
                mgr.inspect_and_refresh_account(acc_id)
            except Exception as e:
                logger.error(f"后台自动测活异常 account_id={acc_id}: {e}")

        threading.Thread(target=_bg_test, args=(account_id,), daemon=True).start()

    updated = get_account_by_id(account_id)
    return jsonify({
        "success": True,
        "message": "账号更新成功" + ("，已在后台启动自动测活与容量探测" if auto_test else ""),
        "account": updated,
        "is_testing": bool(auto_test),
    })


@system_config_bp.route("/admin/api/accounts/<int:account_id>", methods=["DELETE"])
@token_required
def delete_account_api(account_id: int):
    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": "账号不存在"}), 404

    success = delete_account(account_id)
    if not success:
        return jsonify({"success": False, "message": "删除账号失败"}), 500

    from src.clients.aliyun_client import invalidate_aliyun_account_cache
    from src.clients.xunlei_client import invalidate_xunlei_account_cache

    invalidate_xunlei_account_cache(account_id)
    invalidate_aliyun_account_cache(account_id)

    return jsonify({"success": True, "message": "账号删除成功"})


@system_config_bp.route("/admin/api/accounts/<int:account_id>/test", methods=["POST"])
@token_required
def test_account_api(account_id: int):
    existing = get_account_by_id(account_id)
    if not existing:
        return jsonify({"success": False, "message": "账号不存在"}), 404

    mgr = AccountPoolManager.get_instance()
    ok, msg, info = mgr.inspect_and_refresh_account(account_id)
    updated = get_account_by_id(account_id)

    return jsonify({
        "success": ok,
        "message": msg,
        "account": updated,
        "info": info,
    })


@system_config_bp.route("/admin/api/accounts/keepalive", methods=["POST"])
@token_required
def trigger_keepalive_api():
    mgr = AccountPoolManager.get_instance()
    res = mgr.keepalive_all_accounts()
    return jsonify({
        "success": True,
        "message": "账号保活与续期任务执行完成",
        "result": res,
    })


@system_config_bp.route("/admin/api/accounts/keepalive-config", methods=["GET"])
@token_required
def get_keepalive_config_api():
    """获取网盘多账号池自动保活配置"""
    from src.services.system_config_service import get_account_keepalive_config
    return jsonify({
        "success": True,
        "config": get_account_keepalive_config(),
    })


@system_config_bp.route("/admin/api/accounts/keepalive-config", methods=["POST"])
@token_required
def save_keepalive_config_api():
    """保存网盘多账号池自动保活配置"""
    from src.services.system_config_service import save_account_keepalive_config
    data = request.get_json(silent=True) or {}
    success = save_account_keepalive_config(data)
    if success:
        return jsonify({
            "success": True,
            "message": "账号池自动保活与续期配置已更新",
        })
    return jsonify({
        "success": False,
        "message": "保存账号池保活配置失败",
    }), 400


@system_config_bp.route("/admin/api/accounts/export-csv", methods=["GET"])
@token_required
def export_accounts_csv_api():
    """导出网盘账号池列表为 CSV"""
    cloud_name = request.args.get("cloud_name")
    csv_text = export_accounts_csv(cloud_name=cloud_name)
    now_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = f"{cloud_name}_" if cloud_name and cloud_name != "ALL" else ""
    ascii_filename = f"pan_relay_accounts_{prefix}{now_str}.csv"
    utf8_filename = urllib.parse.quote(f"网盘账号池_{prefix}{now_str}.csv")

    response = Response(csv_text, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f"attachment; filename=\"{ascii_filename}\"; filename*=UTF-8''{utf8_filename}"
    return response


@system_config_bp.route("/admin/api/accounts/template-csv", methods=["GET"])
@token_required
def template_accounts_csv_api():
    """下载网盘账号批量导入 CSV 模板"""
    csv_text = generate_accounts_template_csv()
    ascii_filename = "pan_relay_accounts_template.csv"
    utf8_filename = urllib.parse.quote("网盘账号导入模板.csv")

    response = Response(csv_text, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f"attachment; filename=\"{ascii_filename}\"; filename*=UTF-8''{utf8_filename}"
    return response


@system_config_bp.route("/admin/api/accounts/import-csv", methods=["POST"])
@token_required
def import_accounts_csv_api():
    """批量从 CSV 导入网盘账号"""
    auto_test = True
    if "auto_test" in request.args:
        auto_test = request.args.get("auto_test", "true").lower() in ("true", "1", "yes")
    elif "auto_test" in request.form:
        auto_test = request.form.get("auto_test", "true").lower() in ("true", "1", "yes")

    csv_data = None
    if "file" in request.files:
        file = request.files["file"]
        if not file or not file.filename:
            return jsonify({"success": False, "message": "未选择任何 CSV 文件"}), 400
        csv_data = file.read()
    elif request.is_json:
        data = request.get_json() or {}
        csv_data = data.get("csv_content", "")
        if "auto_test" in data:
            auto_test = bool(data.get("auto_test"))
    elif request.form and "csv_content" in request.form:
        csv_data = request.form.get("csv_content", "")

    if not csv_data:
        return jsonify({"success": False, "message": "上传的 CSV 数据为空"}), 400

    result = import_accounts_from_csv(csv_data, auto_test=auto_test)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code




@system_config_bp.route("/admin/api/search-scheduler-config", methods=["GET"])
@token_required
def get_search_scheduler_config_api():
    import os

    config = get_search_scheduler_config()
    return jsonify({
        "success": True,
        "config": config,
        "shared_proxy": {
            "url": os.getenv("SHARED_PROXY_URL", "socks5h://proxy-service:7890").strip(),
            "panel_url": os.getenv("PROXY_PANEL_URL", "").strip(),
        },
    })


@system_config_bp.route("/admin/api/search-scheduler-config", methods=["PUT"])
@token_required
def update_search_scheduler_config_api():
    data = request.get_json() or {}
    try:
        success = save_search_scheduler_config(data)
    except ValueError as err:
        return jsonify({"success": False, "message": f"代理或调度参数无效：{err}"}), 400
    if not success:
        return jsonify({"success": False, "message": "搜索调度配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "搜索调度配置保存成功",
        "config": get_search_scheduler_config(),
    })


@system_config_bp.route("/admin/api/tg-channels", methods=["GET"])
@token_required
def get_tg_channels_api():
    """获取 Telegram 公开频道列表及最近一次健康状态。"""
    channels = get_tg_channel_items()
    return jsonify({
        "success": True,
        "channels": channels,
        "summary": {
            "total_count": len(channels),
            "enabled_count": sum(1 for item in channels if item["is_enabled"]),
        },
    })


@system_config_bp.route("/admin/api/tg-channels", methods=["POST"])
@token_required
def add_tg_channel_api():
    data = request.get_json() or {}
    success, message, channel = add_tg_channel(
        data.get("channel"),
        bool(data.get("is_enabled", True)),
    )
    if not success:
        return jsonify({"success": False, "message": message}), 400
    return jsonify({"success": True, "message": message, "channel": channel}), 201


@system_config_bp.route("/admin/api/tg-channels/<string:channel>", methods=["DELETE"])
@token_required
def delete_tg_channel_api(channel):
    success, message = delete_tg_channel(channel)
    return jsonify({"success": success, "message": message}), 200 if success else 404


@system_config_bp.route("/admin/api/tg-channels/<string:channel>/enabled", methods=["PUT"])
@token_required
def toggle_tg_channel_api(channel):
    data = request.get_json() or {}
    if "is_enabled" not in data:
        return jsonify({"success": False, "message": "缺少 is_enabled 参数"}), 400
    success, message = set_tg_channel_enabled(channel, bool(data["is_enabled"]))
    return jsonify({"success": success, "message": message}), 200 if success else 404


@system_config_bp.route("/admin/api/tg-channels/enable-all", methods=["PUT"])
@token_required
def enable_all_tg_channels_api():
    success, message, count = set_all_tg_channels_enabled(True)
    return jsonify({"success": success, "message": message, "count": count}), 200 if success else 500


@system_config_bp.route("/admin/api/tg-channels/disable-all", methods=["PUT"])
@token_required
def disable_all_tg_channels_api():
    success, message, count = set_all_tg_channels_enabled(False)
    return jsonify({"success": success, "message": message, "count": count}), 200 if success else 500


def _run_and_record_tg_test(channel, keyword=None):
    result = test_telegram_connection(channel=channel, keyword=keyword)
    save_tg_channel_health(channel, result)
    return result


@system_config_bp.route("/admin/api/tg-channels/<string:channel>/test", methods=["POST"])
@token_required
def test_single_tg_channel_api(channel):
    normalized = normalize_tg_channel(channel)
    known_channels = {item["channel"] for item in get_tg_channel_items()}
    if normalized not in known_channels:
        return jsonify({"success": False, "message": "未找到该频道"}), 404
    data = request.get_json() or {}
    result = _run_and_record_tg_test(normalized, str(data.get("keyword", "")).strip() or None)
    return jsonify(result)


@system_config_bp.route("/admin/api/tg-channels/test-all", methods=["POST"])
@token_required
def test_all_tg_channels_api():
    data = request.get_json() or {}
    keyword = str(data.get("keyword", "")).strip() or None
    channels = [item["channel"] for item in get_tg_channel_items()]
    if not channels:
        return jsonify({"success": True, "message": "暂无可检测的频道", "results": []})

    config = get_search_scheduler_config()["tg"]
    workers = min(config["max_workers"], len(channels))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(test_telegram_connection, channel, keyword): channel
            for channel in channels
        }
        results = []
        for future in concurrent.futures.as_completed(futures):
            channel = futures[future]
            try:
                result = future.result()
            except Exception as error:
                result = {
                    "success": False,
                    "channel": channel,
                    "message": str(error),
                    "latency_ms": 0,
                    "count": 0,
                    "results": [],
                }
            save_tg_channel_health(channel, result)
            results.append(result)

    healthy_count = sum(1 for result in results if result.get("success"))
    total = len(results)
    failed_count = total - healthy_count
    return jsonify({
        "success": True,
        "message": f"检测完成：{healthy_count}/{total} 个频道可连通",
        "total": total,
        "healthy_count": healthy_count,
        "failed_count": failed_count,
        "results": results,
    })


@system_config_bp.route("/admin/api/tg-channels/batch-toggle", methods=["PUT", "POST"])
@token_required
def batch_toggle_tg_channels_api():
    data = request.get_json() or {}
    channels = data.get("channels", [])
    is_enabled = bool(data.get("is_enabled"))
    if not channels:
        return jsonify({"success": False, "message": "缺少频道标识列表"}), 400

    count = 0
    for ch in channels:
        success, _ = set_tg_channel_enabled(ch, is_enabled)
        if success:
            count += 1
    action_str = "启用" if is_enabled else "停用"
    return jsonify({"success": True, "message": f"成功批量{action_str} {count} 个频道", "count": count})


@system_config_bp.route("/admin/api/tg-channels/batch-delete", methods=["POST", "DELETE"])
@token_required
def batch_delete_tg_channels_api():
    data = request.get_json() or {}
    channels = data.get("channels", [])
    if not channels:
        return jsonify({"success": False, "message": "缺少要删除的频道列表"}), 400

    count = 0
    for ch in channels:
        success, _ = delete_tg_channel(ch)
        if success:
            count += 1
    return jsonify({"success": True, "message": f"成功批量删除 {count} 个频道", "count": count})


@system_config_bp.route("/admin/api/tg-channels/test-batch", methods=["POST"])
@token_required
def test_batch_tg_channels_api():
    data = request.get_json() or {}
    target_channels = set(data.get("channels", []))
    keyword = str(data.get("keyword", "")).strip() or None
    if not target_channels:
        return jsonify({"success": False, "message": "缺少要测试的频道列表"}), 400

    all_channels = [item["channel"] for item in get_tg_channel_items()]
    channels = [ch for ch in all_channels if ch in target_channels]
    if not channels:
        return jsonify({"success": True, "message": "暂无可检测的指定频道", "results": []})

    config = get_search_scheduler_config()["tg"]
    workers = min(config["max_workers"], len(channels))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(test_telegram_connection, channel, keyword): channel
            for channel in channels
        }
        results = []
        for future in concurrent.futures.as_completed(futures):
            channel = futures[future]
            try:
                result = future.result()
            except Exception as error:
                result = {
                    "success": False,
                    "channel": channel,
                    "message": str(error),
                    "latency_ms": 0,
                    "count": 0,
                    "results": [],
                }
            save_tg_channel_health(channel, result)
            results.append(result)

    healthy_count = sum(1 for result in results if result.get("success"))
    total = len(results)
    failed_count = total - healthy_count
    return jsonify({
        "success": True,
        "message": f"检测完成：{healthy_count}/{total} 个频道可连通",
        "total": total,
        "healthy_count": healthy_count,
        "failed_count": failed_count,
        "results": results,
    })




@system_config_bp.route("/admin/api/tg-search-config/test", methods=["POST"])
@token_required
def test_tg_search_api():
    """测试指定 Telegram 公开频道的搜索与连通性"""
    data = request.get_json() or {}
    channel = str(data.get("channel", "")).strip()
    keyword = str(data.get("keyword", "")).strip() or None
    proxy = data.get("proxy")
    timeout = data.get("timeout")
    if timeout is not None:
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            timeout = 10

    result = test_telegram_connection(
        channel=channel,
        keyword=keyword,
        proxy=proxy,
        timeout=timeout,
    )
    save_tg_channel_health(channel, result)
    return jsonify(result)


@system_config_bp.route("/admin/api/sensitive-words-config", methods=["GET"])
@token_required
def get_sensitive_words_config_api():
    """获取敏感词过滤配置与词库"""
    config = get_sensitive_words_config()
    return jsonify({"success": True, "config": config})


@system_config_bp.route("/admin/api/sensitive-words-config", methods=["PUT"])
@token_required
def update_sensitive_words_config_api():
    """更新敏感词过滤配置与词库"""
    data = request.get_json() or {}
    success = save_sensitive_words_config(data)
    if not success:
        return jsonify({"success": False, "message": "敏感词配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "敏感词配置保存成功",
        "config": get_sensitive_words_config(),
    })


@system_config_bp.route("/admin/api/transfer-target-dir", methods=["GET"])
@token_required
def get_transfer_target_dir_api():
    """获取转存目标目录配置"""
    target_dir = get_transfer_target_dir()
    return jsonify({"success": True, "target_dir": target_dir})


@system_config_bp.route("/admin/api/transfer-target-dir", methods=["POST", "PUT"])
@token_required
def update_transfer_target_dir_api():
    """更新转存目标目录配置"""
    data = request.get_json() or {}
    target_dir = data.get("target_dir", "")
    success = save_transfer_target_dir(target_dir)
    if not success:
        return jsonify({"success": False, "message": "转存目标目录配置保存失败"}), 500

    return jsonify({
        "success": True,
        "message": "转存目标目录配置保存成功",
        "target_dir": get_transfer_target_dir(),
    })


@system_config_bp.route("/admin/api/ad-filter-config", methods=["GET"])
@token_required
def get_ad_filter_config_api():
    """获取广告过滤配置与关键词库"""
    config = get_ad_filter_config()
    return jsonify({"success": True, "config": config})


@system_config_bp.route("/admin/api/ad-filter-config", methods=["PUT", "POST"])
@token_required
def update_ad_filter_config_api():
    """更新广告过滤配置与关键词库"""
    data = request.get_json() or {}
    success = save_ad_filter_config(data)
    if not success:
        return jsonify({"success": False, "message": "广告过滤配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "广告过滤配置保存成功",
        "config": get_ad_filter_config(),
    })


@system_config_bp.route("/admin/api/storage-cleanup-config", methods=["GET"])
@token_required
def get_storage_cleanup_config_api():
    """获取存储优化与自动清理策略配置及统计信息"""
    from src.services.storage_cleanup_service import get_storage_stats
    stats = get_storage_stats()
    return jsonify({"success": True, "data": stats})


@system_config_bp.route("/admin/api/storage-cleanup-config", methods=["PUT", "POST"])
@token_required
def update_storage_cleanup_config_api():
    """更新存储优化与自动清理策略配置"""
    data = request.get_json() or {}
    success = save_storage_cleanup_config(data)
    if not success:
        return jsonify({"success": False, "message": "存储自动清理配置保存失败"}), 400

    from src.services.scheduler_service import reload_storage_cleanup_job
    reload_storage_cleanup_job()

    return jsonify({
        "success": True,
        "message": "存储自动清理配置保存成功",
        "config": get_storage_cleanup_config(),
    })


@system_config_bp.route("/admin/api/custom-ad-config", methods=["GET"])
@token_required
def get_custom_ad_config_api():
    """获取自定义引流广告植入配置"""
    config = get_custom_ad_injection_config()
    return jsonify({"success": True, "config": config})


@system_config_bp.route("/admin/api/custom-ad-config", methods=["PUT", "POST"])
@token_required
def update_custom_ad_config_api():
    """更新自定义引流广告植入配置"""
    data = request.get_json() or {}
    success = save_custom_ad_injection_config(data)
    if not success:
        return jsonify({"success": False, "message": "自定义广告配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "自定义广告配置保存成功",
        "config": get_custom_ad_injection_config(),
    })


@system_config_bp.route("/admin/api/storage-cleanup/run", methods=["POST"])
@token_required
def run_storage_cleanup_now_api():
    """立即手动触发一次完整存储优化与过期资源清理"""
    from src.services.storage_cleanup_service import cleanup_all_storage
    result = cleanup_all_storage()
    return jsonify({"success": True, "message": "存储优化与清理任务执行完毕", "result": result})


@system_config_bp.route("/admin/api/api-mode-config", methods=["GET"])
@token_required
def get_api_mode_config_api():
    """获取 API_ONLY 模式及 UI 开关配置"""
    config = get_api_mode_config()
    return jsonify({"success": True, "config": config})


@system_config_bp.route("/admin/api/api-mode-config", methods=["PUT", "POST"])
@token_required
def update_api_mode_config_api():
    """更新 API 模式、前台 UI 开关、搜索默认参数与安全转存 Key 配置"""
    data = request.get_json() or {}
    api_only = data.get("api_only", False)
    enable_frontend = data.get("enable_frontend", True)
    search_scope = data.get("search_scope", "all")
    search_limit = data.get("search_limit", 50)
    search_scope_lock = bool(data.get("search_scope_lock", False))
    search_limit_lock = bool(data.get("search_limit_lock", False))
    transfer_api_key = data.get("transfer_api_key", "")

    success = save_api_mode_config(
        api_only=api_only,
        enable_frontend=enable_frontend,
        search_scope=search_scope,
        search_limit=search_limit,
        search_scope_lock=search_scope_lock,
        search_limit_lock=search_limit_lock,
        transfer_api_key=transfer_api_key,
    )
    if not success:
        return jsonify({"success": False, "message": "API 模式配置保存失败"}), 400

    return jsonify({
        "success": True,
        "message": "API 模式与默认搜索配置保存成功",
        "config": get_api_mode_config(),
    })


@system_config_bp.route("/admin/api/security-config", methods=["GET"])
@token_required
def get_security_config_api():
    """获取安全防护配置（IP 黑名单、频控、最小关键词长度等）"""
    config = get_security_config()
    return jsonify({"success": True, "config": config})


@system_config_bp.route("/admin/api/security-config", methods=["PUT", "POST"])
@token_required
def update_security_config_api():
    """更新安全防护配置"""
    data = request.get_json(silent=True) or {}
    success = save_security_config(data)
    if not success:
        return jsonify({"success": False, "message": "安全防护配置保存失败"}), 400
    return jsonify({
        "success": True,
        "message": "安全防护配置保存成功",
        "config": get_security_config(),
    })


@system_config_bp.route("/admin/api/ip-blacklist/add", methods=["POST"])
@token_required
def add_ip_blacklist_api():
    """快捷添加 IP 到黑名单"""
    data = request.get_json(silent=True) or {}
    ip = str(data.get("ip", "")).strip()
    if not ip:
        return jsonify({"success": False, "message": "缺少有效的 IP 参数"}), 400
    success = add_ip_to_blacklist(ip)
    if success:
        return jsonify({"success": True, "message": f"IP {ip} 已成功加入封禁黑名单", "config": get_security_config()})
    return jsonify({"success": False, "message": "添加黑名单失败"}), 500


@system_config_bp.route("/admin/api/ip-blacklist/remove", methods=["POST", "DELETE"])
@token_required
def remove_ip_blacklist_api():
    """从黑名单中移除 IP"""
    data = request.get_json(silent=True) or {}
    ip = str(data.get("ip", "")).strip()
    if not ip:
        return jsonify({"success": False, "message": "缺少有效的 IP 参数"}), 400
    success = remove_ip_from_blacklist(ip)
    if success:
        return jsonify({"success": True, "message": f"IP {ip} 已从黑名单解封", "config": get_security_config()})
    return jsonify({"success": False, "message": "解封 IP 失败"}), 500


# ==================== 分级应用令牌管理（REST / CLI / MCP 授权） ====================

@system_config_bp.route("/admin/api/tokens", methods=["GET"])
@token_required
def list_api_tokens_route():
    """列出全部已签发的应用令牌（脱敏）及权限说明。"""
    from src.db.api_tokens import SCOPE_DESCRIPTIONS, VALID_SCOPES, list_api_tokens

    return jsonify({
        "success": True,
        "data": {
            "tokens": list_api_tokens(),
            "valid_scopes": list(VALID_SCOPES),
            "scope_descriptions": SCOPE_DESCRIPTIONS,
        },
    })


@system_config_bp.route("/admin/api/tokens", methods=["POST"])
@token_required
def create_api_token_route():
    """创建新的分级应用令牌，一次性返回明文 token。"""
    from src.db.api_tokens import create_api_token

    data = request.get_json(silent=True) or {}
    name = data.get("name", "")
    scopes = data.get("scopes") or []
    rate_limit = data.get("rate_limit_per_min", 60)
    expires_in_days = data.get("expires_in_days")

    try:
        created = create_api_token(
            name=name,
            scopes=scopes,
            rate_limit_per_min=rate_limit,
            expires_in_days=expires_in_days,
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    if not created:
        return jsonify({"success": False, "message": "创建应用令牌失败"}), 500
    return jsonify({"success": True, "message": "应用令牌创建成功，请立即复制保存（仅显示一次）", "data": created}), 201


@system_config_bp.route("/admin/api/tokens/<int:token_id>", methods=["PATCH", "PUT"])
@token_required
def toggle_api_token_route(token_id: int):
    """启用或停用指定应用令牌。"""
    from src.db.api_tokens import update_api_token_status

    data = request.get_json(silent=True) or {}
    if "is_active" not in data:
        return jsonify({"success": False, "message": "缺少 is_active 参数"}), 400
    ok = update_api_token_status(token_id, bool(data.get("is_active")))
    if not ok:
        return jsonify({"success": False, "message": "令牌不存在或更新失败"}), 404
    return jsonify({"success": True, "message": "令牌状态已更新"})


@system_config_bp.route("/admin/api/tokens/<int:token_id>", methods=["DELETE"])
@token_required
def delete_api_token_route(token_id: int):
    """永久吊销并删除指定应用令牌。"""
    from src.db.api_tokens import delete_api_token

    ok = delete_api_token(token_id)
    if not ok:
        return jsonify({"success": False, "message": "令牌不存在或删除失败"}), 404
    return jsonify({"success": True, "message": "令牌已吊销并删除"})


# ==================== 引流素材包管理与小号一键发布 API ====================

@system_config_bp.route("/admin/api/ad-packages", methods=["GET"])
@token_required
def list_ad_packages_api():
    """列出本地引流素材包、引流专用小号就绪状态、云端可浏览账号及近期发布记录。"""
    from src.services.ad_package_service import (
        get_ad_source_account_summary,
        list_ad_packages,
        list_cloud_browser_accounts,
        list_publications,
    )
    from src.services.system_config_service import get_site_base_url, get_site_name

    origin_url = request.host_url.rstrip("/")
    site_url = get_site_base_url() or (origin_url if origin_url.startswith("https://") else "https://pan.aykeji.work")
    return jsonify({
        "success": True,
        "packages": list_ad_packages(auto_seed=True),
        "ad_source_accounts": get_ad_source_account_summary(),
        "cloud_browser_accounts": list_cloud_browser_accounts(),
        "publications": list_publications(limit=25),
        "custom_ad_config": get_custom_ad_injection_config(),
        "site_context": {
            "site_name": get_site_name() or "AY云盘搜",
            "site_url": site_url,
        },
    })


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/entries", methods=["GET"])
@token_required
def list_ad_package_entries_api(pkg_id: int):
    """列出指定引流包某个子目录下的直接子文件夹与文件（含面包屑与目录树）。"""
    from src.services.ad_package_service import list_package_entries

    rel_dir = request.args.get("dir", "", type=str)
    try:
        payload = list_package_entries(pkg_id, rel_dir=rel_dir)
    except (LookupError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, **payload})


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/folders", methods=["POST"])
@token_required
def create_ad_package_folder_api(pkg_id: int):
    """在指定引流包目录下新建子文件夹。"""
    from src.services.ad_package_service import create_package_folder

    data = request.get_json(silent=True) or {}
    try:
        payload = create_package_folder(
            pkg_id,
            rel_dir=data.get("dir", ""),
            folder_name=data.get("folder_name", ""),
        )
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": "子文件夹创建成功", **payload}), 201


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/rename", methods=["POST"])
@token_required
def rename_ad_package_entry_api(pkg_id: int):
    """原地重命名包内文件或子文件夹。"""
    from src.services.ad_package_service import rename_package_entry

    data = request.get_json(silent=True) or {}
    try:
        payload = rename_package_entry(
            pkg_id,
            rel_path=data.get("rel_path", ""),
            new_name=data.get("new_name", ""),
        )
    except (LookupError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": "重命名成功", **payload})


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/delete-batch", methods=["POST"])
@token_required
def delete_ad_package_entries_batch_api(pkg_id: int):
    """批量删除包内选中的文件与子文件夹。"""
    from src.services.ad_package_service import delete_package_entries

    data = request.get_json(silent=True) or {}
    rel_paths = data.get("rel_paths") or []
    if not isinstance(rel_paths, list) or not rel_paths:
        return jsonify({"success": False, "message": "请至少选择一个文件或文件夹"}), 400
    try:
        res = delete_package_entries(pkg_id, rel_paths)
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": f"已删除 {res['deleted_count']} 项", **res})


@system_config_bp.route("/admin/api/ad-packages", methods=["POST"])
@token_required
def create_ad_package_api():
    """新建本地引流素材包（文件夹）。"""
    from src.services.ad_package_service import create_ad_package

    data = request.get_json(silent=True) or {}
    try:
        pkg = create_ad_package(
            name=data.get("name", ""),
            description=data.get("description", ""),
            is_default=bool(data.get("is_default", False)),
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": "引流素材包创建成功", "package": pkg}), 201


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>", methods=["PUT"])
@token_required
def update_ad_package_api(pkg_id: int):
    """更新引流素材包名称、说明或设为默认包。"""
    from src.services.ad_package_service import update_ad_package

    data = request.get_json(silent=True) or {}
    try:
        pkg = update_ad_package(
            pkg_id,
            name=data.get("name") if "name" in data else None,
            description=data.get("description") if "description" in data else None,
            is_default=bool(data["is_default"]) if "is_default" in data else None,
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not pkg:
        return jsonify({"success": False, "message": "引流素材包不存在"}), 404
    return jsonify({"success": True, "message": "引流素材包已更新", "package": pkg})


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>", methods=["DELETE"])
@token_required
def delete_ad_package_api(pkg_id: int):
    """删除引流素材包及其本地素材文件。"""
    from src.services.ad_package_service import delete_ad_package

    if not delete_ad_package(pkg_id):
        return jsonify({"success": False, "message": "引流素材包不存在或删除失败"}), 404
    return jsonify({"success": True, "message": "引流素材包已删除"})


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/files/text", methods=["POST"])
@token_required
def save_ad_package_text_api(pkg_id: int):
    """在指定引流包（或子目录）内新建或在线编辑 .txt / .md 说明文件。"""
    from src.services.ad_package_service import save_package_text_file

    data = request.get_json(silent=True) or {}
    try:
        pkg = save_package_text_file(
            pkg_id,
            filename=data.get("filename", ""),
            content=data.get("content", ""),
            rel_dir=data.get("dir", ""),
        )
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": "文本素材已保存", "package": pkg})


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/files/upload", methods=["POST"])
@token_required
def upload_ad_package_file_api(pkg_id: int):
    """上传一个或多个素材文件（图片/视频/压缩包/dzip/文本/文档，单文件 <=200MB）到指定引流包目录。"""
    from src.services.ad_package_service import save_package_uploaded_file

    uploaded_list = request.files.getlist("file") or request.files.getlist("files")
    uploaded_list = [f for f in uploaded_list if f and f.filename]
    if not uploaded_list:
        return jsonify({"success": False, "message": "未检测到上传文件"}), 400

    rel_dir = request.form.get("dir", "")
    saved_names = []
    pkg = None
    try:
        for uploaded in uploaded_list:
            pkg = save_package_uploaded_file(pkg_id, uploaded.filename, uploaded.stream, rel_dir=rel_dir)
            saved_names.append(uploaded.filename)
    except LookupError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({
        "success": True,
        "message": f"已上传 {len(saved_names)} 个素材文件",
        "uploaded": saved_names,
        "package": pkg,
    })


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/files/<path:filename>", methods=["GET"])
@token_required
def read_ad_package_file_api(pkg_id: int, filename: str):
    """读取/预览引流包内的素材文件（支持子目录相对路径、?format=json 文本读取及视频 Range 流式预览）。"""
    from flask import send_file
    from src.services.ad_package_service import TEXT_FILE_EXTS, resolve_package_file_path
    import os

    try:
        safe_rel, abs_path, mime_type = resolve_package_file_path(pkg_id, filename)
    except (LookupError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    ext = os.path.splitext(safe_rel)[1].lower()
    if request.args.get("format") == "json" and ext in TEXT_FILE_EXTS:
        with open(abs_path, "rb") as fh:
            raw_bytes = fh.read()
        return jsonify({
            "success": True,
            "filename": safe_rel,
            "content": raw_bytes.decode("utf-8", errors="replace"),
        })

    # 安全护栏：仅允许图片/视频/PDF/纯文本内联预览；.html 与压缩包/办公文档强制附件下载并加沙箱 CSP 防同源 XSS
    safe_inline_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".pdf", ".txt", ".md"}
    as_attachment = ext not in safe_inline_exts
    eff_mime = "text/plain; charset=utf-8" if ext in TEXT_FILE_EXTS else mime_type
    resp = send_file(
        abs_path,
        mimetype=eff_mime,
        as_attachment=as_attachment,
        download_name=os.path.basename(safe_rel) if as_attachment else None,
        conditional=True,
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if as_attachment or ext in (".html", ".htm", ".svg"):
        resp.headers["Content-Security-Policy"] = "sandbox"
    return resp


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/files/<path:filename>", methods=["DELETE"])
@token_required
def delete_ad_package_file_api(pkg_id: int, filename: str):
    """从引流包内移除指定素材文件或子文件夹。"""
    from src.services.ad_package_service import delete_package_file

    try:
        pkg = delete_package_file(pkg_id, filename)
    except (LookupError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "message": f"已删除: {filename}", "package": pkg})


# ==================== 云端引流小号实时文件浏览 API ====================

@system_config_bp.route("/admin/api/ad-cloud/accounts/<int:account_id>/list", methods=["GET"])
@token_required
def browse_ad_cloud_dir_api(account_id: int):
    """实时列出百度/迅雷账号云端目录。"""
    from src.services.ad_package_service import browse_ad_account_dir

    target_dir = request.args.get("dir", "", type=str)
    res = browse_ad_account_dir(account_id, target_dir=target_dir)
    return jsonify(res), (200 if res.get("success") else 400)


@system_config_bp.route("/admin/api/ad-cloud/accounts/<int:account_id>/mkdir", methods=["POST"])
@token_required
def mkdir_ad_cloud_api(account_id: int):
    """在云端小号当前目录下新建文件夹。"""
    from src.services.ad_package_service import create_ad_account_folder

    data = request.get_json(silent=True) or {}
    try:
        res = create_ad_account_folder(
            account_id,
            parent_dir=data.get("parent_dir", ""),
            folder_name=data.get("folder_name", ""),
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify(res), (200 if res.get("success") else 400)


@system_config_bp.route("/admin/api/ad-cloud/accounts/<int:account_id>/upload", methods=["POST"])
@token_required
def upload_ad_cloud_file_api(account_id: int):
    """直接上传轻量文件到云端小号当前目录。"""
    from src.services.ad_package_service import upload_file_to_ad_account

    uploaded_list = request.files.getlist("file") or request.files.getlist("files")
    uploaded_list = [f for f in uploaded_list if f and f.filename]
    if not uploaded_list:
        return jsonify({"success": False, "message": "未检测到上传文件"}), 400

    target_dir = request.form.get("dir", "")
    results = []
    for uploaded in uploaded_list:
        try:
            r = upload_file_to_ad_account(account_id, target_dir, uploaded.filename, uploaded.stream)
        except ValueError as exc:
            r = {"success": False, "message": f"{uploaded.filename}: {exc}"}
        results.append(r)

    ok_count = sum(1 for r in results if r.get("success"))
    msg = (
        results[0].get("message")
        if len(results) == 1
        else f"云端上传完成：成功 {ok_count}/{len(results)} 个文件"
    )
    return jsonify({"success": ok_count > 0, "message": msg, "results": results}), (200 if ok_count > 0 else 400)


@system_config_bp.route("/admin/api/ad-cloud/accounts/<int:account_id>/share", methods=["POST"])
@token_required
def share_ad_cloud_items_api(account_id: int):
    """为云端小号勾选的文件/文件夹一键生成永久分享链接并可选设为当前引流链接。"""
    from src.services.ad_package_service import share_ad_account_items

    data = request.get_json(silent=True) or {}
    res = share_ad_account_items(
        account_id,
        file_ids=data.get("file_ids") or [],
        file_names=data.get("file_names"),
        remote_dir=data.get("remote_dir", ""),
        title=data.get("title", ""),
        auto_apply=bool(data.get("auto_apply", True)),
        enable_injection=bool(data.get("enable_injection", False)),
    )
    return jsonify({
        **res,
        "custom_ad_config": get_custom_ad_injection_config(),
    }), (200 if res.get("success") else 400)


@system_config_bp.route("/admin/api/ad-cloud/accounts/<int:account_id>/delete", methods=["POST"])
@token_required
def delete_ad_cloud_items_api(account_id: int):
    """删除云端小号中勾选的文件/文件夹。"""
    from src.services.ad_package_service import delete_ad_account_items

    data = request.get_json(silent=True) or {}
    res = delete_ad_account_items(account_id, data.get("targets") or [])
    return jsonify(res), (200 if res.get("success") else 400)


@system_config_bp.route("/admin/api/ad-packages/<int:pkg_id>/publish", methods=["POST"])
@token_required
def publish_ad_package_api(pkg_id: int):
    """使用对应网盘的引流专用小号，将引流包一键上传、生成永久分享链接并自动回填配置。"""
    from src.services.ad_package_service import (
        SUPPORTED_PUBLISH_CLOUDS,
        get_ad_source_account_summary,
        list_publications,
        publish_package_to_disk,
    )

    data = request.get_json(silent=True) or {}
    raw_clouds = data.get("clouds")
    if isinstance(raw_clouds, str):
        clouds = [c["disk_key"] for c in SUPPORTED_PUBLISH_CLOUDS] if raw_clouds.strip().lower() == "all" else [raw_clouds.strip()]
    elif isinstance(raw_clouds, list) and raw_clouds:
        clouds = [str(c).strip() for c in raw_clouds if str(c).strip()]
    elif data.get("cloud_name"):
        clouds = [str(data["cloud_name"]).strip()]
    else:
        clouds = [c["disk_key"] for c in SUPPORTED_PUBLISH_CLOUDS]

    account_id = data.get("account_id")
    auto_apply = bool(data.get("auto_apply", True))
    enable_injection = bool(data.get("enable_injection", False))
    origin_url = request.host_url.rstrip("/")

    results = []
    for target_cloud in clouds:
        res = publish_package_to_disk(
            pkg_id,
            target_cloud,
            account_id=int(account_id) if (account_id is not None and len(clouds) == 1) else None,
            auto_apply=auto_apply,
            enable_injection=enable_injection,
            site_url_override=origin_url if origin_url.startswith("https://") else "",
        )
        results.append(res)

    ok_count = sum(1 for r in results if r.get("success"))
    all_ok = ok_count == len(results) and len(results) > 0
    msg = (
        f"发布完成：成功 {ok_count}/{len(results)} 个网盘"
        if len(results) > 1
        else (results[0].get("message") if results else "未选择发布目标网盘")
    )
    return jsonify({
        "success": ok_count > 0,
        "all_success": all_ok,
        "message": msg,
        "results": results,
        "ad_source_accounts": get_ad_source_account_summary(),
        "publications": list_publications(limit=20),
        "custom_ad_config": get_custom_ad_injection_config(),
    }), (200 if ok_count > 0 else 400)


@system_config_bp.route("/admin/api/ad-packages/publications/<int:pub_id>/apply", methods=["POST"])
@token_required
def apply_ad_publication_api(pub_id: int):
    """将历史某次成功发布的引流链接回滚应用到当前配置。"""
    from src.services.ad_package_service import apply_publication_link

    res = apply_publication_link(pub_id)
    return jsonify({
        **res,
        "custom_ad_config": get_custom_ad_injection_config(),
    }), (200 if res.get("success") else 400)


@system_config_bp.route("/admin/api/ad-packages/health-check", methods=["POST"])
@token_required
def health_check_ad_links_api():
    """实时免登录测活当前已配置的全部引流源分享链接。"""
    from src.services.ad_package_service import check_active_ad_links_health

    return jsonify(check_active_ad_links_health())









