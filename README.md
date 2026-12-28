# CloudGameManager

云游戏自动化后端的**统一管理器 + 共享无头浏览器中心（BrowserHub）+ 全局串行任务队列 + 统一 HTTP 转发网关**。

支持 **Docker 单容器部署**与**本机直接运行**：在一个统一 Web 后台里按需安装、更新、启停类似 [ok-wuthering-waves (OK-WW)](https://github.com/Neroliu/ok-wuthering-waves) 的云游戏项目，并对外提供一个整合 HTTP 服务供 `CloudGameUID` 等客户端统一调度与转发指令。

## 核心特性

- **支持目录 & 独立环境安装**：网页后台提供受支持的云游戏项目列表（内置支持 `okww` 鸣潮、`m7a` 三月七小助手·星穹铁道、`okef` 明日方舟：终末地、`oknte` 异环与 `bgi` BetterGI·原神，支持 Git 在线安装含自动子模块同步、.NET 原生/预构建双模安装与本地源码目录关联），每个 Python 项目使用独立虚拟环境（优先 `uv` 加速，自动回退 `venv + pip`），彻底避免跨项目依赖冲突。
- **共享无头浏览器中心（BrowserHub）**：所有云游戏引擎共用唯一托管 Chromium（CDP `:9222`），按 `(game_id, account_tag)` 物理隔离持久化登录态 Profile，同账号热复用、跨账号自动切换、空闲自动关闭释放内存，并支持后台 CDP 实时截屏查看。
- **全局串行任务队列（TaskQueueManager）**：统一承接任务执行（`run_tasks` / `single_task`）与独占登录会话（`login_session`），自动唤醒目标子进程、协调 BrowserHub 独占租约、支持优先级、超时中止与管理员强停。
- **统一 HTTP 转发网关 & 原生控制台反代**：
  - `/api/gateway/games`：面向 `CloudGameUID` 的统一游戏发现清单；
  - `/api/queue/*`：全局任务入队、状态查询、强停与 SSE 事件流；
  - `/api/games/{game_id}/*`：透明转发 JSON、截图/验证码二进制与 SSE 日志流（外部校验 Manager 统一令牌，内部自动替换为子服务专属令牌，子进程仅绑定 `127.0.0.1`）；
  - `/ui/{game_id}/`：单端口直接代理访问子项目原生控制台（自动重写前端 `/api/...` 路径，无需开放子项目端口）。
- **分级落盘日志中心**：Manager 主日志（`manager.log`）、共享浏览器日志（`browser.log`）、任务队列日志（`queue.log`）、安装任务日志（`jobs/<id>.log`）与各游戏子进程日志自动轮转落盘、自动脱敏密钥，并支持 Web 后台实时 SSE 查看与下载。

## 快速开始

### 方式一：Docker Compose（推荐）

默认直接拉取 GitHub Actions 构建并推送至 GHCR 的预构建镜像 `ghcr.io/neroliu/cloudgamemanager:latest`（见 [compose.yaml](compose.yaml)）：

```bash
docker compose up -d
```

如需本地源码构建，取消 `compose.yaml` 中 `build: .` 的注释后执行 `docker compose up -d --build`。

启动后访问 `http://localhost:5070`（默认令牌在 `compose.yaml` 的 `CGM_ACCESS_TOKEN` 中配置，公网/局域网暴露前请务必修改为强随机令牌）。

### 方式二：本机直接运行

```bash
# 1. 安装后端依赖
uv venv .venv && uv pip install --python .venv/bin/python -e .

# 2. 构建前端控制台（需 Node.js >= 20）
cd web && npm install && npm run build && cd ..

# 3. 启动服务
CGM_ACCESS_TOKEN="your-secret-token" .venv/bin/python main.py --host 0.0.0.0 --port 5070
```

## 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `CGM_HOST` | `0.0.0.0` | HTTP 监听地址 |
| `CGM_PORT` | `5070` | HTTP 监听端口 |
| `CGM_ACCESS_TOKEN` | `""` | 统一鉴权令牌（留空则关闭鉴权；支持 `Authorization: Bearer`、`X-Access-Token`、`?token=`） |
| `CGM_DATA_DIR` | Docker `/app/data`，本机 `./data` | 持久化根目录（配置、日志、共享浏览器 Profile、已安装游戏） |
| `CGM_LOG_LEVEL` | `INFO` | 日志级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`） |
| `CGM_BROWSER_PATH` | 自动探测 | Chromium / Chrome 可执行文件路径 |
| `CGM_BROWSER_HEADLESS` | `true` | 共享浏览器是否无头运行 |
| `CGM_BROWSER_CDP_PORT` | `9222` | 共享任务浏览器本机 CDP 端口（仅绑定 `127.0.0.1`） |
| `CGM_LOGIN_BROWSER_CDP_PORT` | `9223` | 共享登录浏览器本机 CDP 端口（与任务池隔离，仅绑定 `127.0.0.1`） |
| `CGM_BROWSER_IDLE_TIMEOUT` | `300` | 共享浏览器空闲自动关闭秒数（`0` 表示常驻） |
| `CGM_SELF_UPDATE_AUTO_CHECK` | `true` | 是否开启每日自动检查 CloudGameManager 新版本 |
| `CGM_SELF_UPDATE_CHECK_TIME` | `04:00` | 每日自动检查更新时间（本地 24 小时制 `HH:MM`） |
| `CGM_SELF_UPDATE_AUTO_APPLY` | `false` | 发现新版本且任务队列空闲时是否自动应用更新并优雅重启 |

## API 文档

CloudGameManager Web 控制台的全部功能均已开放对应的 HTTP / SSE / WebSocket API：

- 完整接口文档：[docs/API.md](docs/API.md)
- 在线交互式文档：启动服务后访问 `http://<host>:<port>/api/docs`
- OpenAPI 3.0.3 规范：`GET /openapi.json`

## 运行测试

```bash
.venv/bin/pytest -v
```
