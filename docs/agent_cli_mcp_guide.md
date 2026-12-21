# Agent 接入指南：分级授权、CLI 与 MCP 服务

Pan-Relay 提供统一的 REST API v1 分级应用令牌（Scoped API Token）体系，以及共用同一 HTTP 客户端底座的 **CLI (`panrelay_cli.py`)** 与 **MCP Server (`panrelay_mcp.py`)**，既适合站长本机自用，也可安全开放给外部用户与多类 AI Agent。

---

## 1. 分级应用令牌（Scoped API Tokens）

在管理后台 **开放 API 配置 → Agent / 应用分级令牌** 页面签发，数据库仅存储 SHA-256 哈希，明文仅创建时展示一次，支持单令牌每分钟限流、有效期与随时启停/吊销。

| 权限 Scope | 允许能力 | 适用对象 |
| --- | --- | --- |
| `search` | 搜索全网/自有库资源、链接有效性检测 | 普通外部用户、只读搜索 Agent |
| `transfer` | 动态转存换链（`/api/v1/transfer`） | 合作方、下游转链 Agent |
| `metrics` | 查询自有资源库、分享转化总览与历史趋势 | 数据分析、复盘 Agent |
| `admin` | 永久持久化入库（`/api/v1/save`）、触发转化同步、网盘账号池查看/新增/更新/测活/保活/删除（`/api/v1/accounts*`，凭据只写不回显）、删除资源记录与物理网盘文件（`/api/v1/resources/<id>`、`/api/v1/netdisk/delete`）、纯网盘底层原语、广告净化与引流素材包管理 | 站长本人 CLI / 本地 MCP / 自动化脚本 |

> 即使具备 `admin` 权限，REST v1 / CLI / MCP 均**不会返回或记录明文网盘 Cookie/Token 凭证**（账号凭证仅支持单向写入并自动清缓存测活），也不暴露站长安全策略或管理员密码修改接口；删除类操作仅限 `admin` 令牌调用并在 MCP 工具元信息中标注 `destructive_hint=True`。

---

## 2. 命令行工具（`panrelay` CLI）

```bash
# 1) 登录并保存令牌（写入 0600 权限文件 ~/.config/panrelay/config.json）
panrelay auth login --url http://127.0.0.1:5004 --token pr_xxx
panrelay auth status

# 2) 常用命令（全部支持 --json 输出与 --url / --token 临时覆盖）
panrelay status
panrelay accounts --role ad_source
panrelay account update 6 --credential "BDUSS=..."
panrelay account test 6
panrelay account keepalive
panrelay search "关键词" --scope all --limit 15
panrelay check "https://pan.baidu.com/s/..."
panrelay transfer "https://..." --title "资源名"
panrelay save "https://..." --title "资源名" --cloud 百度网盘
panrelay resources --cloud 百度网盘 --sort view_count --page-size 20
panrelay metrics summary --days 7 --limit 10
panrelay metrics history 9 --limit 30
panrelay metrics sync --force
panrelay delete-resource 70 --delete-netdisk
panrelay delete-file --cloud 百度网盘 --file-id "/Pan-Relay分享/资源目录"
panrelay ad-filter get
panrelay ad-filter set --enable --add 公众号 引流群
panrelay custom-ad get
panrelay custom-ad set --enable --cloud 百度网盘 --share-url "https://pan.baidu.com/s/1xxx?pwd=abcd"
panrelay ad-package list
panrelay ad-package publish 1 --clouds baidu xunlei --enable
panrelay netdisk inspect "https://pan.baidu.com/s/1xxx?pwd=abcd"
panrelay netdisk ls --cloud 百度网盘 --dir "/Pan-Relay分享"
panrelay netdisk file-op mkdir --cloud 百度网盘 --parent-dir "/Pan-Relay分享" --dir-name "干净目录"
panrelay netdisk transfer-items "https://pan.baidu.com/s/1xxx" --to-dir "/Pan-Relay分享/干净目录" --exclude 广告 公众号
panrelay netdisk share "/Pan-Relay分享/干净目录" --cloud 百度网盘 --title "资源标题" --save-as-resource
```

---

## 3. MCP Server（`panrelay_mcp.py`）

先安装可选 MCP 依赖：
```bash
pip install -r requirements-mcp.txt
```

### 3.1 本地 `stdio` 模式（适合本机 Antigravity / Claude Code / Cursor / Codex）
复用 `PAN_RELAY_URL` / `PAN_RELAY_TOKEN` 或 `~/.config/panrelay/config.json`：
```json
{
  "mcpServers": {
    "pan-relay": {
      "command": "/path/to/pan-relay/.venv/bin/python",
      "args": ["/path/to/pan-relay/panrelay_mcp.py"]
    }
  }
}
```

### 3.2 远程多用户 `Streamable HTTP` 模式（适合对外开放给外部客户端/工作流平台）
```bash
/path/to/pan-relay/.venv/bin/python /path/to/pan-relay/panrelay_mcp.py \
  --transport streamable-http --host 127.0.0.1 --port 5005 --path /mcp
```
远程 HTTP 模式下：
- 默认**禁止回退使用本机默认令牌**；
- 每个调用方必须在 HTTP 请求头携带自己的 `Authorization: Bearer pr_xxx`（或 `X-API-Key: pr_xxx`）；
- MCP Server 会将该令牌透传给 Pan-Relay 后端，按各自令牌的 Scope、有效期和每分钟频控独立鉴权与审计。

客户端远程接入示例：
```json
{
  "mcpServers": {
    "pan-relay": {
      "url": "https://your-domain.com/mcp",
      "headers": {
        "Authorization": "Bearer pr_your_scoped_token"
      }
    }
  }
}
```
