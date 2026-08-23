# CLIProxyAPI 用量管理系统

这是一个轻量旁路统计服务，通过 CLIProxyAPI 的 Redis/RESP Usage Queue 持续获取 API 调用 Token 数据，保存到 SQLite，并提供中文 Web 管理页面。

## 功能

- 按 `sk-api-key` 查看本月请求数和 Token 消耗。
- 查看逐条请求历史及原始 JSON。
- 按自然日、自然月汇总请求数、输入/输出/总 Token。
- 为每个 Key 设置自然月 Token 额度，达到额度后标红。
- 单管理员登录、CSRF 防护、Key 列表脱敏。
- CLIProxyAPI 断线自动重连，Web 页面仍可查询历史数据。
- SQLite WAL 持久化和 Docker 健康检查。

额度仅用于统计展示和标红，不会阻止 API 请求，也不会修改或禁用 CLIProxyAPI 的 Key。

## 数据流

```text
CLIProxyAPI host.docker.internal:8317
        │ AUTH + LPOP queue
        ▼
后台 Usage Consumer ──▶ SQLite /data/usage.db
                              │
                         Web 页面 :9000
```

## 快速部署

1. 准备配置：

```powershell
Copy-Item .env.example .env
```

Linux/macOS：

```bash
cp .env.example .env
```

2. 编辑本地 `.env`，至少修改（该文件已被 Git 忽略，不会提交到仓库）：

- `CLIPROXY_MANAGEMENT_KEY`：CLIProxyAPI management key。
- `ADMIN_PASSWORD`：Web 管理员密码。
- `SESSION_SECRET`：至少 32 位的随机字符串。

3. 构建并启动：

```bash
docker compose up -d --build
```

Docker 会自动下载缺少的 `python:3.12-slim` 基础镜像，并在构建过程中安装 Python 依赖。

4. 打开管理页面：

[http://localhost:9000](http://localhost:9000)

默认管理员用户名为 `admin`。管理员登录凭据从本地 `.env` 的 `ADMIN_PASSWORD` 读取，代码和示例配置中不保存真实密码。

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `CLIPROXY_HOST` | `host.docker.internal` | CLIProxyAPI RESP 地址 |
| `CLIPROXY_PORT` | `8317` | RESP 端口 |
| `CLIPROXY_MANAGEMENT_BASE_URL` | `http://host.docker.internal:8317` | CLIProxyAPI 管理接口地址 |
| `CLIPROXY_MANAGEMENT_KEY` | 必填 | RESP 密码 |
| `CLIPROXY_QUEUE` | `queue` | Usage List 名称 |
| `ADMIN_USERNAME` | `admin` | 管理员用户名 |
| `ADMIN_PASSWORD` | 必填 | 管理员密码 |
| `SESSION_SECRET` | 必填 | 至少 32 位的会话签名密钥 |
| `APP_TIMEZONE` | `Asia/Shanghai` | 日报/月报和自然月边界时区 |
| `COOKIE_SECURE` | `false` | HTTPS 部署时设为 `true` |
| `CONSUMER_ENABLED` | `true` | 是否启动 Usage 消费器 |
| `CONSUMER_IDLE_SECONDS` | `0.5` | 空队列轮询间隔 |
| `PORT` | `9000` | 容器内 Web 端口 |
| `WEB_PORT` | `9000` | 宿主机映射端口 |

## 常用命令

查看状态：

```bash
docker compose ps
docker compose logs -f app
```

检查健康状态：

```powershell
Invoke-RestMethod http://127.0.0.1:9000/healthz
```

```bash
curl http://127.0.0.1:9000/healthz
```

停止服务：

```bash
docker compose down
```

升级代码后重新构建：

```bash
docker compose up -d --build
```

## SQLite 持久化与备份

Compose 使用命名卷 `cliproxy-usage-data`，数据库位于容器内 `/data/usage.db`。执行普通的 `docker compose down` 不会删除该卷；不要使用 `docker compose down -v`，除非明确要删除全部历史数据。

一致性备份建议先短暂停止服务，再复制数据库：

```bash
docker compose stop app
docker cp cliproxy-usage-manager:/data/usage.db ./usage-backup.db
docker compose start app
```

恢复时先停止服务，再将备份复制回 `/data/usage.db`。

## Usage Queue 说明

服务使用以下 RESP 操作：

```text
AUTH <CLIPROXY_MANAGEMENT_KEY>
LPOP queue
```

消息至少需要包含：

```json
{
  "api_key": "sk-example",
  "tokens": {
    "total_tokens": 123
  }
}
```

解析器也兼容 `prompt_tokens`/`completion_tokens` 和 `input_tokens`/`output_tokens`。未知字段会保存在原始 JSON 中。

`LPOP` 是取出即删除，没有 ACK/重投机制。容器在消息弹出后、SQLite 提交前异常退出时，理论上可能丢失这一条消息；这是当前 CLIProxyAPI Usage Queue 接口的限制。

## CLIProxyAPI 不可达时

- 管理页面继续运行，可查询 SQLite 中的历史数据。
- `/healthz` 仍返回 Web 和数据库状态，同时报告采集器为 `degraded`。
- 消费器按 1、2、4、8、16、30 秒间隔自动重连。
- 日志不会输出 management key、管理员密码或完整 API Key。

## 本地开发与测试

需要 Python 3.12：

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[test]"
.venv/Scripts/python -m pytest -v
```

Linux/macOS 将 `.venv/Scripts/python` 替换为 `.venv/bin/python`。

## 验证部署

构建镜像：

```bash
docker build -t cliproxy-usage-manager:local .
```

不连接 CLIProxyAPI 的健康检查测试：

```powershell
docker run --rm --name cliproxy-usage-manager-test `
  -p 19000:9000 `
  -v cliproxy-usage-test:/data `
  -e CLIPROXY_MANAGEMENT_KEY=test-management-key `
  -e ADMIN_PASSWORD=test-admin-password `
  -e SESSION_SECRET=0123456789abcdef0123456789abcdef `
  -e CONSUMER_ENABLED=false `
  cliproxy-usage-manager:local
```

然后访问 `http://127.0.0.1:19000/healthz`，预期 `status` 和 `database` 均为 `ok`。

