# ip-sync

小脚本：在 Docker 中常驻运行，每隔固定时间检查本机公网 IP；一旦变化，就把新 IP 同步到 MongoDB Atlas Project 的 **IP Access List**（项目网络访问白名单）。

访问 Atlas API 使用 [`pyatlassdk`](https://github.com/zhangyaoxing/pyatlassdk)；凭证、Project、检查间隔全部由 `.env` 控制。

## 工作方式

每一轮循环（默认 300 秒）：

1. 依次请求 `IP_LOOKUP_URLS` 中的公共服务，取第一个有效结果作为当前公网 IP；
2. 读取该 Project 的 IP Access List，做一次幂等“对账”：
   - 当前 IP 不在列表里 → 新增一条 `ipAddress = 当前 IP`、`comment = ACCESS_LIST_COMMENT` 的条目；
   - 列表里还有其它带**相同 comment** 的旧 IP 条目 → 删除（先加新、再删旧，切换期间不会失去访问）；
   - **不带该 comment 的条目永远不会被修改或删除**；
3. 成功后写入心跳文件，供容器健康检查使用。

因为每轮都是对账而不是“记住上次的 IP”，所以以下情况会在下一轮自动修复：容器重启、有人在 Atlas 控制台手动删掉了条目、API 临时 5xx、网络抖动。对 429/5xx 和网络错误会自动退避重试；整轮失败只记录日志，然后等下一轮。

> 只能管理 `ipAddress` 形式的条目；CIDR、AWS Security Group 等其它条目不受影响（除非它们的 comment 与配置完全一致，此时才会被当作旧条目清理）。

## 快速开始

1. 在 Atlas UI 创建 **Project API Key**：`Project → Access Manager → API Keys → Create API Key`，角色选 **Project Owner** 或 **Project Network Access Admin**。
   同时把运行脚本的机器的公网 IP 加到这个 API Key 的 Access List 里（这是账户级 API Key 白名单，不是项目的 IP Access List），否则请求会 401。
2. 找到 Project ID：`Project → Settings → Project ID`（24 位十六进制）。
3. 配置并启动：

```bash
cp .env.example .env
$EDITOR .env          # 填 MONGO_ATLAS_PUBLIC_KEY / MONGO_ATLAS_PRIVATE_KEY / MONGO_ATLAS_GROUP_ID

docker compose up -d --build
docker compose logs -f
```

看到类似日志说明工作正常：

```text
2026-11-27T16:30:00Z INFO    ip-sync 1.0.0 starting: project=5f1d7f5e9d9f6a1234567890 interval=300s comment='ip-sync' dry_run=False
2026-11-27T16:30:01Z INFO    current public IP: 203.0.113.9
2026-11-27T16:30:02Z INFO    added access list entry 203.0.113.9 (comment='ip-sync')
2026-11-27T16:30:02Z INFO    removed stale access list entry 198.51.100.7
2026-11-27T16:35:01Z INFO    current public IP: 203.0.113.9 (unchanged)
```

日志时间统一为 UTC。

## 配置项（.env）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONGO_ATLAS_PUBLIC_KEY` | — | Project API Key 的 Public Key（必填，二选一） |
| `MONGO_ATLAS_PRIVATE_KEY` | — | Project API Key 的 Private Key |
| `MONGO_ATLAS_CLIENT_ID` | — | Service Account 的 Client ID（OAuth 2.0，可选替代方案） |
| `MONGO_ATLAS_CLIENT_SECRET` | — | Service Account 的 Client Secret |
| `MONGO_ATLAS_GROUP_ID` | — | Atlas Project ID，24 位十六进制（必填） |
| `CHECK_INTERVAL_SECONDS` | `300` | 检查间隔（秒） |
| `ACCESS_LIST_COMMENT` | `ip-sync` | 写入条目的 comment，也用于识别本脚本管理的条目；最长 80 字符 |
| `IP_LOOKUP_URLS` | `https://api.ipify.org,https://ipv4.icanhazip.com,https://ifconfig.me/ip` | 公网 IP 查询服务，按顺序回退 |
| `HTTP_TIMEOUT_SECONDS` | `10` | 单次 HTTP 请求超时（秒） |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `DRY_RUN` | `false` | `true` 时只打印将要执行的操作，不调用写接口 |
| `HEARTBEAT_FILE` | `/tmp/ip-sync.heartbeat` | 每轮成功后的心跳文件（健康检查用） |
| `MONGO_ATLAS_BASE_URL` | `https://cloud.mongodb.com/api/atlas/v2` | 可选，覆盖 Atlas API 地址（走代理时用） |

API Key 和 Service Account 两种凭证只能配置一种，混用会直接报错退出。

## 不用 docker compose

```bash
docker build -t ip-sync .
docker run -d --name ip-sync \
  --restart unless-stopped \
  --env-file .env \
  --read-only --tmpfs /tmp \
  ip-sync

# 只跑一次（适合 cron / 手动触发）
docker run --rm --env-file .env ip-sync --once
```

`--once` 成功返回 0，失败返回 1，配置错误返回 2，便于接到 cron 或监控里。

## 本地开发

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q            # 39 个用例，含真实 pyatlassdk 请求链路的 MockTransport 测试

cp .env.example .env           # 本地调试
.venv/bin/python ip_sync.py --once
.venv/bin/python ip_sync.py    # 常驻循环
```

目录结构：

```text
ip_sync.py              # 主程序：配置、IP 查询、对账、循环、信号处理
healthcheck.py          # 容器健康检查（读取心跳文件）
Dockerfile
docker-compose.yml
.env.example
requirements.txt
requirements-dev.txt
tests/
  test_ip_sync.py       # 配置 / IP 查询 / 对账 / 循环 / 健康检查
  test_sdk_integration.py  # 通过 httpx MockTransport 走真实 SDK 的请求与序列化
```

## 排查

| 现象 | 可能原因 |
| --- | --- |
| `HTTP 401` | Key 写错/已禁用；或该 API Key 的账户级 Access List 里没有当前公网 IP |
| `HTTP 403` | API Key 缺少 Project Owner / Project Network Access Admin 角色 |
| `HTTP 404` | `MONGO_ATLAS_GROUP_ID` 不是 24 位 Project ID（别填项目名称） |
| 日志只有 `current public IP: ... (unchanged)` | IP 没变，本轮只做了只读查询，属正常 |
| 旧 IP 条目没被删除 | 确认 `ACCESS_LIST_COMMENT` 与条目 comment 完全一致；脚本只清理带该 comment 的条目 |
| 想先看效果 | 设置 `DRY_RUN=true`，日志会打印 `[dry-run] would add/remove ...` |
| 健康检查 unhealthy | 连续多轮失败（或线程卡死）；先 `docker compose logs` 看具体错误 |

## 安全说明

- `.env` 已被 `.gitignore` 忽略，也被 `.dockerignore` 排除，不会进入镜像或版本库；
- 容器以非 root 用户运行，根文件系统只读，只有 `/tmp` 是 tmpfs；
- 日志不会打印密钥，只打印 Project ID、IP 和 comment；
- 建议使用仅拥有该 Project 权限的专用 API Key，并定期轮换。

## License

MIT
