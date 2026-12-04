# 登录注册与企业级封装

本项目内置基于 `fastapi-users` + JWT 的登录注册系统，并附带 Docker 封装，可直接作为企业级可部署系统。

## 1. 认证接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/auth/register` | 注册（JSON：`{"email","password"}`） |
| POST | `/auth/jwt/login` | 登录（表单：`username`=邮箱、`password`）→ 返回 `access_token` |
| POST | `/auth/jwt/logout` | 退出登录 |
| GET | `/users/me` | 获取当前用户（`Authorization: Bearer <token>`） |
| PATCH | `/users/me` | 修改当前用户 |
| POST | `/auth/forgot-password` | 找回密码 |
| POST | `/auth/reset-password` | 重置密码 |

公开接口：`/`、`/static/*`、`/api/health`（供 Docker 健康检查）。
其余 `/api/*` 业务接口在 `AUTH_ENABLED=1` 时都需要登录。

## 2. 环境变量（`.env`）

```bash
cp .env.example .env
# 必改：AUTH_SECRET 用随机长字符串
# openssl rand -hex 32
```

| 变量 | 默认 | 说明 |
|---|---|---|
| `AUTH_SECRET` | 开发默认值 | JWT 签名密钥，生产必改 |
| `AUTH_TOKEN_LIFETIME` | `86400` | Token 有效期（秒） |
| `AUTH_ENABLED` | `1` | 1=业务 API 需登录；0=关闭鉴权（仅调试/测试） |
| `ALLOW_REGISTRATION` | `1` | 1=开放自助注册；0=仅管理员建号 |
| `AUTH_DB_URL` | `sqlite+aiosqlite:///…/data/auth.db` | 用户库地址，可换 PostgreSQL |

密码策略：至少 8 位，且同时包含字母和数字。

## 3. 本地运行

```bash
cd project
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # 设置 AUTH_SECRET
bash run.sh                   # http://127.0.0.1:8001
```

打开首页会弹出登录/注册面板；首次使用先在「注册」页创建账号。

## 4. Docker 部署

```bash
cd project
cp .env.example .env          # 设置 AUTH_SECRET
docker compose up -d --build
docker compose ps             # 查看健康状态
```

- 服务地址：`http://<host>:8001`
- 用户数据库持久化在 `backend/data/auth.db`（已 gitignore）
- 健康检查：`/api/health`

## 5. 关闭鉴权（仅本地调试）

将 `.env` 中 `AUTH_ENABLED=0` 后重启；旧接口无需 token 即可访问，用于快速回归与自动化测试。

## 6. 安全建议

- 生产必须替换 `AUTH_SECRET`，并置于 `.env`（不要提交）
- 面向公网部署时建议前置 HTTPS（Nginx/Caddy 反向代理）
- 需要多租户/企业 SSO 时，可在此基础上接入 OIDC 身份平台（如 Casdoor）