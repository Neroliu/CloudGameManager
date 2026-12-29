# CloudGameManager HTTP / SSE / WebSocket API 文档

本文档覆盖 **CloudGameManager** Web 控制台的全部后台能力对应的 HTTP、SSE 与 WebSocket 接口。

- 在线 OpenAPI 3.0.3 规范：`GET /openapi.json`
- 在线内置交互式文档：`GET /api/docs`

---

## 1. 鉴权与通用响应格式

### 1.1 鉴权方式

当服务端配置了 `CGM_ACCESS_TOKEN` 时，除 `/api/health`、`/openapi.json`、`/api/docs` 与 `/api/auth` 外，所有 `/api/*` 与 `/ui/*` 接口均需要鉴权，支持以下任意一种方式：

1. 请求头 `Authorization: Bearer <TOKEN>`（推荐）
2. 请求头 `X-Access-Token: <TOKEN>`
3. Query 参数 `?token=<TOKEN>`（适用于 `EventSource` SSE、图片 `<img>`、文件下载与 WebSocket）
4. Cookie `cgm_ui_token`（访问 `/ui/{game_id}/` 时自动签发）

未授权时返回 HTTP `401`：

```json
{
  "success": false,
  "message": "未授权：请提供有效的访问令牌 (Authorization: Bearer <token>)",
  "data": null,
  "code": "unauthorized"
}
```

### 1.2 统一 JSON 响应信封

除二进制图片、文件下载、SSE 与子服务透传外，所有接口均返回统一结构：

```json
{
  "success": true,
  "message": "ok",
  "data": {}
}
```

---

## 2. 健康检查与认证

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/health` | 否 | 健康检查，返回 `{status, version, docker}` |
| `GET` | `/openapi.json` | 否 | 返回完整 OpenAPI 3.0.3 JSON 规范 |
| `GET` | `/api/docs` | 否 | 内置交互式 HTML API 文档页 |
| `POST` | `/api/auth` | 否 | 校验令牌有效性，Body 可选 `{"token": "..."}` |

---

## 3. 系统信息、全局设置与自更新

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/manager/system-info` | 返回运行环境（Docker/宿主机）、CPU/内存/磁盘占用、工具链状态（git / git-lfs / uv / browser / chromedriver / dotnet）与已安装/运行中游戏数量 |
| `GET` | `/api/manager/settings` | 读取全局系统设置 |
| `PUT` | `/api/manager/settings` | 更新全局系统设置（镜像、代理、浏览器池、原生侧车、队列超时、日志保留天数、自更新策略） |
| `GET` | `/api/manager/update/status` | 获取 CloudGameManager 当前版本/Commit、远程最新 Commit、待更新提交列表、回滚信息与下次自动检查时间 |
| `POST` | `/api/manager/update/check` | 立即检查 CloudGameManager 远程仓库是否有新版本 |
| `POST` | `/api/manager/update/apply` | 异步启动自更新作业（返回 `202` + `JobRecord`）。Body: `{"restart": true, "force": false, "update_webui": true}` |
| `POST` | `/api/manager/update/rollback` | 回滚自更新持久化层或提交并优雅重启。Body: `{"restart": true, "force": false}` |
| `POST` | `/api/manager/restart` | 优雅重启 CloudGameManager 服务。Body: `{"force": false}` |

### `PUT /api/manager/settings` 常用字段

```json
{
  "pypi_index_url": "https://pypi.tuna.tsinghua.edu.cn/simple",
  "git_mirror_prefix": "https://gh-proxy.com/",
  "http_proxy": "",
  "https_proxy": "",
  "browser_path": "/usr/local/bin/chromium-container",
  "browser_headless": true,
  "browser_mute_audio": true,
  "browser_cdp_port": 9222,
  "login_browser_cdp_port": 9223,
  "browser_idle_timeout_sec": 300,
  "browser_window_width": 1920,
  "browser_window_height": 1080,
  "native_sidecar_port": 9225,
  "native_sidecar_idle_timeout_minutes": 10,
  "game_idle_timeout_minutes": 15,
  "default_task_timeout_sec": 1800,
  "default_login_ttl_sec": 300,
  "log_retention_days": 7,
  "auto_wake_on_proxy": false,
  "self_update_repo_url": "https://github.com/Neroliu/CloudGameManager.git",
  "self_update_branch": "main",
  "self_update_auto_check": true,
  "self_update_check_time": "04:00",
  "self_update_auto_apply": false,
  "self_update_webui_url": ""
}
```

---

## 4. 游戏目录、安装更新、配置与进程管理

支持的内置 `game_id`：`okww`（鸣潮）、`m7a`（崩坏：星穹铁道）、`okef`（明日方舟：终末地）、`oknte`（异环）、`bgi`（原神）、`zzz`（绝区零）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/manager/catalog` | 列出所有支持的游戏目录、安装状态、运行状态与进行中的作业 |
| `GET` | `/api/manager/games` | 仅列出已安装的游戏实例视图 |
| `GET` | `/api/manager/games/{game_id}` | 获取单个游戏详情 |
| `POST` | `/api/manager/games/{game_id}/install` | 异步安装游戏（返回 `202` + `JobRecord`） |
| `POST` | `/api/manager/games/{game_id}/reinstall` | 异步强制重装游戏（返回 `202` + `JobRecord`） |
| `GET` / `POST` | `/api/manager/games/{game_id}/check-update` | 检查已安装游戏远程 Git 更新（复用 Manager 的 `git_mirror_prefix` 与代理设置） |
| `POST` | `/api/manager/games/{game_id}/update` | 异步更新已安装游戏（返回 `202` + `JobRecord`）。Body: `{"skip_deps": false}` |
| `DELETE` | `/api/manager/games/{game_id}?keep_data=true` | 异步卸载游戏（返回 `202` + `JobRecord`），`keep_data=false` 时一并删除配置/日志/Profile |
| `POST` | `/api/manager/games/{game_id}/start` | 启动游戏子进程 |
| `POST` | `/api/manager/games/{game_id}/stop` | 停止游戏子进程 |
| `POST` | `/api/manager/games/{game_id}/restart` | 重启游戏子进程 |
| `GET` | `/api/manager/games/{game_id}/config` | 读取游戏实例配置 |
| `PUT` | `/api/manager/games/{game_id}/config` | 更新游戏实例配置（支持修改 `port` / `repo_url` / `branch` / `browser_mode` / `transport_mode` / `auto_start` / `auto_restart` / `auto_wake` / `extra_env`） |

### 安装/配置示例

```bash
curl -X PUT \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"transport_mode":"native","auto_wake":true,"branch":"main"}' \
  "http://127.0.0.1:5070/api/manager/games/oknte/config"
```

---

## 5. 异步作业（安装 / 更新 / 卸载 / 自更新）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/manager/jobs?limit=50` | 列出最近作业记录 |
| `GET` | `/api/manager/jobs/{job_id}` | 查询单个作业状态、阶段与进度（`0~100`） |
| `GET` | `/api/manager/jobs/{job_id}/logs?limit=200` | 获取该作业最近日志 |
| `GET` | `/api/manager/jobs/{job_id}/logs/stream` | SSE 实时订阅该作业日志输出 |

---

## 6. 共享无头浏览器中心（BrowserHub）

BrowserHub 维护 `task`（默认 `:9222`）与 `login`（默认 `:9223`）两个物理隔离的共享 Chromium 池。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/browser/status` | 查看两个浏览器池的运行状态、CDP 地址、内核版本、PID、进程数、内存、当前 Profile 与租约 |
| `POST` | `/api/browser/start` | 启动浏览器池。Body: `{"pool": "task"|"login"|"all", "game_id": "", "account_tag": ""}` |
| `POST` | `/api/browser/stop` | 停止浏览器池。Body: `{"pool": "task"|"login"|"all", "force": false}` |
| `POST` | `/api/browser/restart` | 重启浏览器池。Body: `{"pool": "task"|"login"|"all", "force": false}` |
| `GET` | `/api/browser/screenshot?pool=task` | 抓取对应浏览器池的实时 CDP 截图（返回 `image/png`） |
| `GET` | `/api/browser/profiles` | 列出所有持久化浏览器 Profile（游戏、账号标识、路径、大小、最后修改时间） |
| `DELETE` | `/api/browser/profiles/{game_id}/{account_tag}` | 删除指定账号的持久化浏览器 Profile（若该账号当前持有租约则拒绝） |

---

## 7. 原生协议流媒体中心（NativeStreamHub / `cgm-webrtc`）

用于低内存「原生协议模式（`transport_mode: "native"`）」的 Go WebRTC/H.264/Opus 侧车。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/native/status` | 查询侧车二进制是否可用、运行状态、端点 URL、PID、内存、空闲超时与活跃租约 |
| `POST` | `/api/native/start` | 手动启动 `cgm-webrtc` 侧车 |
| `POST` | `/api/native/stop` | 停止/强停侧车。Body: `{"force": false}` |
| `POST` | `/api/native/restart` | 重启侧车。Body: `{"force": false}` |

---

## 8. 双串行全局队列（TaskQueueManager）

维护独立并行的 **任务队列（`pool=task`）** 与 **登录队列（`pool=login`）**，同账号跨池自动互斥防 Profile 锁冲突。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/queue?history_limit=30` | 获取任务池与登录池当前执行任务、等待队列、历史记录与租约快照 |
| `POST` | `/api/queue/tasks` | 提交任务或登录会话入队（返回 `202` + `QueuedTask`） |
| `GET` | `/api/queue/tasks/{task_id}` | 查询单个队列任务状态、队列位置、结果或错误 |
| `POST` | `/api/queue/tasks/{task_id}/cancel` | 取消等待中或强停运行中的任务。Body: `{"reason": "..."}` |
| `POST` | `/api/queue/tasks/{task_id}/complete` | 标记登录会话已完成并释放登录租约。Body: `{"result": {}}` |
| `POST` | `/api/queue/stop-current` | 强停当前运行任务。Body: `{"pool": "task"|"login"|"all", "reason": "..."}` |
| `POST` | `/api/queue/clear` | 清空等待中的队列。Body: `{"pool": "task"|"login"|"all"}` |
| `GET` | `/api/queue/events/stream` | SSE 实时推送队列变更事件 |

### 提交任务示例

```bash
curl -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "game_id": "okww",
    "kind": "run_tasks",
    "account_tag": "default",
    "payload": {"tasks": ["DailyTask"]},
    "source": "api",
    "priority": 0,
    "timeout_sec": 1800
  }' \
  "http://127.0.0.1:5070/api/queue/tasks"
```

---

## 9. 实时日志与落盘日志中心

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/logs/channels` | 列出当前可用日志通道（`manager`、`browser`、`native`、`queue`、`game:<id>`、`job:<id>`） |
| `GET` | `/api/logs/{channel}?limit=200&level=&keyword=` | 拉取指定通道最近内存环形日志 |
| `GET` | `/api/logs/{channel}/stream` | SSE 实时订阅指定通道日志流 |
| `GET` | `/api/logs/files` | 列出所有磁盘落盘日志文件（相对路径、大小、最后修改时间） |
| `GET` | `/api/logs/files/{file_path}` | 下载指定磁盘日志文件（`text/plain; charset=utf-8`） |
| `POST` | `/api/logs/cleanup` | 立即清理超过保留天数的过期日志文件。Body 可选 `{"retention_days": 7}` |

---

## 10. 统一网关与子游戏透明代理

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/gateway/games` | 返回面向 `CloudGameUID` 等客户端的统一游戏发现清单（能力、端口、转发前缀与运行状态） |
| `ALL` | `/api/games/{game_id}/{subpath}` | 透明转发任意 HTTP 方法（JSON、图片二进制、SSE 流）到对应子游戏后端；外部使用 Manager Token，内部自动替换为子服务专属令牌 |
| `WS` | `/api/games/{game_id}/{subpath}` | 透明转发 WebSocket 连接到对应子游戏后端 |
| `GET` | `/ui/{game_id}/` | 反代访问子游戏原生 Web 控制台（自动改写内部 `/api/...` 前缀并处理 WebSocket） |
