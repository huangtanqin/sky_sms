# Skyai SMS 验证码接收工作台

工作台使用 React、FastAPI、MySQL 和 JWT。管理员可以按国家和项目取号，查看收到的验证码，释放号码，查询历史，并核对结果不明的上游操作。

[设计方案](./DESIGN.md) · [实施计划](./PLAN.md)

## PyCharm 2025.2 启动

首次使用双因素登录时，在 PyCharm 的 **Terminal** 中进入 `backend`。同步依赖，生成一把独立的 Fernet 密钥，将生成的值填入 `backend/.env` 的 `SMS_TOTP_KEY`。

```powershell
cd backend
uv sync --locked
.\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

启动本机 MySQL 后，迁移 `skyai_sms` 并绑定 Google Authenticator。用手机扫码，输入当前动态码确认并离线保存一次性恢复码。绑定后请等待认证器显示下一组动态码再登录。

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.cli init-admin
.\.venv\Scripts\python.exe -m app.cli enroll-totp
```

在 PyCharm 的 **Settings → Python → Interpreter** 中选择 `backend/.venv/Scripts/python.exe`，运行 **Skyai SMS 工作台**。控制台出现 `Skyai SMS ready at http://127.0.0.1:5173` 后，打开 [本地工作台](http://127.0.0.1:5173)，依次输入管理员账号密码和 Google Authenticator 的动态码。

日常换机从动态码页面选择「更换认证器」。丢失手机时选择「使用恢复码」完成换绑。无法取得恢复码时，在部署主机的交互终端运行 `python -m app.cli reset-totp`，确认管理员账号并重新扫码。

## Windows 本地演示

需要 Python 3.12 或更新的兼容版本、uv 和 Node.js 22 或更新版本。在项目根目录运行以下命令。

```powershell
.\scripts\demo.ps1
```

脚本初始化本地 SQLite 演示库，首次启动时在当前终端绑定 Google Authenticator，随后启动 FastAPI、独立后台进程和 Vite。演示使用模拟号码和验证码。演示数据库、日志和演示环境的凭据保存在 `backend/.demo/`。

进入工作台后选择项目「账号登录」，点击「取号」。模拟上游通常在十几秒内返回验证码。若需验证主动释放，可选择等待时间较长的「安全校验」项目。

```powershell
.\scripts\demo.ps1 -Stop
```

`-Live` 使用 `backend/.env` 中的本机 MySQL 与鲁班配置。启动前用具备建表权限的数据库账号执行 Alembic 迁移，并停止模拟工作台。运行 `.\scripts\demo.ps1 -Live` 启动，运行 `.\scripts\demo.ps1 -Live -Stop` 停止。使用与工作台地址匹配的 `SMS_APP_ORIGIN`，本机 HTTP 调试时将 `SMS_COOKIE_SECURE` 设为 `false`。

## Linux 生产部署

### ECS 目录与 Docker Run 发布

将项目中的 `publish/publish_sms.sh` 和 `publish/compose.production.yaml` 放入 ECS 上的 `/project/product/sky_sms/publish/`。该目录使用 `.env.prod` 保存生产参数。设置 `SMS_DATABASE_URL` 为 `mysql+pymysql://<RDS 用户>:<URL 编码密码>@<RDS 地址>:3306/<已有数据库名>?charset=utf8mb4`。已有环境请沿用原有生产应用密钥和管理员配置。 [SQLAlchemy 数据库连接串](https://docs.sqlalchemy.org/en/20/core/engines.html#database-urls)

```text
/project/product/sky_sms/
├── source/sky_sms/          Git 工作副本
└── publish/
    ├── publish_sms.sh
    ├── .env.prod
    └── compose.production.yaml
```

ECS 需要 Git、Docker Engine、Docker Compose 插件、Python 3.8 或更新版本、OpenSSL、curl 和 flock。Git 工作副本需能通过已配置的远程分支执行 `git pull --ff-only`。发布脚本使用 `publish/.env.prod` 和 `publish/compose.production.yaml` 运行 `docker compose config` 与 `docker compose build`。构建上下文指向 `source/sky_sms/backend` 和 `source/sky_sms/frontend`。启动时，脚本把同一份解析结果中的镜像名、环境变量、端口和挂载传给 `docker run`。 [Compose 构建](https://docs.docker.com/reference/cli/docker/compose/build/)

Web 容器只读挂载 ECS 上的 `/project/product/ssl_key/tyanai.com.pem` 和 `/project/product/ssl_key/tyanai.com.key`。发布脚本在构建前校验证书链、`SMS_APP_ORIGIN` 的域名和私钥是否匹配。`SMS_APP_ORIGIN` 填写浏览器访问的 HTTPS 地址。若使用 `https://sms.tyanai.com` 且 `HTTPS_PORT=2288`，请将该域名的公网 443 入口转发到 ECS 的 2288 端口。 [Docker 文件挂载](https://docs.docker.com/engine/storage/bind-mounts/) [OpenSSL 证书验证](https://docs.openssl.org/3.0/man1/openssl-verify/)

在 `.env.prod` 中填写 `SKY_SMS_IMAGE_PREFIX`，例如 `registry.cn-hangzhou.aliyuncs.com/my-team/skyai-sms`。脚本将推送 `<前缀>-server` 和 `<前缀>-web` 两个镜像，标签包含 Git 提交和发布时间。先用部署账号登录镜像仓库，并确认该账号有推送权限。`.env.prod` 受 Git 忽略规则保护，随部署配置单独传到 ECS。 [Docker 镜像推送](https://docs.docker.com/reference/cli/docker/image/push/)

```bash
cd /project/product/sky_sms/publish
docker login registry.cn-hangzhou.aliyuncs.com  # 换成实际仓库地址
bash publish_sms.sh
```

首次发布和后续升级使用同一条命令。API、Worker 和迁移容器连接同一个 RDS。镜像推送并通过 RDS 连接检查后，脚本暂停旧版应用，通过临时 MySQL 客户端将 RDS 逻辑备份存入 `publish/backups/`，随后执行迁移并检查 HTTPS。RDS 需允许 ECS 访问，数据库账号需有备份与迁移所需权限。首次管理员绑定可执行发布输出中的 `docker exec -it ... enroll-totp` 命令。 [MySQL 逻辑备份](https://dev.mysql.com/doc/refman/8.4/en/mysqldump.html)

默认项目名称是 `skyai-sms-prod`，可在执行时通过 `SKY_SMS_PROJECT_NAME` 指定。升级期间使用同一个项目名和 RDS 数据库。已有本地 MySQL 的历史数据需要在切换到 RDS 之前另行迁移。

#### 内网 HTTP 镜像仓库

`docker push` 报 `http: server gave HTTP response to HTTPS client` 时，镜像仓库返回了 HTTP 响应，而容器引擎使用 HTTPS 连接。若仓库位于受控内网且提供 HTTP，在引擎上为该仓库的 `主机:端口` 添加例外。`.env.prod` 的 `SKY_SMS_IMAGE_PREFIX` 使用镜像名称格式，例如 `registry.example.internal:5000/skyai-sms`。执行 `docker version` 查看服务端类型，并在运行引擎的主机上应用对应配置。 [Docker 仓库配置](https://docs.docker.com/reference/cli/dockerd/#insecure-registries)

**Docker Engine** 使用 `/etc/docker/daemon.json`。将仓库地址加到 `insecure-registries` 数组，保留已有配置和数组中的其他仓库。

```json
{
  "insecure-registries": ["registry.example.internal:5000"]
}
```

在使用 systemd 的主机上校验配置并重新加载 Docker 服务。用 `docker info` 确认 `Insecure Registries` 列出了该仓库。 [Docker 配置重载](https://docs.docker.com/reference/cli/dockerd/#configuration-reload-behavior)

```bash
dockerd --validate --config-file=/etc/docker/daemon.json && systemctl reload docker
```

**Podman** 使用 `/etc/containers/registries.conf.d/` 下的 `.conf` 文件。若引擎用户使用自己的 `~/.config/containers/registries.conf`，将配置放入该用户的 `~/.config/containers/registries.conf.d/`。 [Podman 仓库配置加载顺序](https://github.com/containers/image/blob/main/docs/containers-registries.conf.d.5.md)

```toml
[[registry]]
location = "registry.example.internal:5000"
insecure = true
```

配置生效后，在 ECS 的发布目录重新运行 `bash publish_sms.sh`。仓库要求认证时，先使用发布账号执行 `docker login`。

### Compose 发布

在目标 Linux 主机安装 Docker Engine、支持 `--wait-timeout` 的 Docker Compose v2、Bash、OpenSSL、curl 和 flock。同步服务器时钟以供 TOTP 校验。脚本使用单机 Compose 和持久化 MySQL 卷，只发布 Nginx 的 HTTPS 端口。请使用用户实际访问的域名，指向该主机并开放对应 HTTPS 端口。 [Docker Compose 生产使用说明](https://docs.docker.com/compose/how-tos/production/)

在生产主机的项目根目录初始化配置。把示例域名换成实际域名，也可以指定非默认端口。

```bash
bash scripts/deploy.sh init https://sms.example.com
```

脚本生成 `.env.production`，其中包含初始管理员密码和独立的 JWT、业务验证码和 TOTP 密钥。填写其中的 `SMS_LUBAN_API_KEY`，将 TLS 完整证书链和对应私钥复制到 `certs/fullchain.pem` 与 `certs/privkey.pem`。证书应受部署主机信任。

```bash
bash scripts/deploy.sh check
bash scripts/deploy.sh deploy
bash scripts/deploy.sh enroll-totp
```

首次部署后，在交互终端通过 Google Authenticator 扫码绑定管理员，并离线保存恢复码。初次登录使用 `.env.production` 中的管理员账号密码及认证器显示的下一组动态码。

之后用同一个 `deploy` 命令升级。脚本先构建镜像和校验应用配置，在备份和迁移期间暂停对外服务及后台进程。升级应安排在维护窗口。验证通过后输出 HTTPS 访问地址。默认 Compose 项目名是 `skyai-sms-prod`。如果已有 Compose 生产栈，使用原项目名设置 `SKYAI_PROJECT_NAME`，并沿用原有数据库密码、管理员配置和应用密钥。 [Compose 项目名称](https://docs.docker.com/compose/how-tos/project-name/)

```bash
bash scripts/deploy.sh status
bash scripts/deploy.sh backup
```

备份保存在 `.production-backups/`。恢复数据库时需要配套的生产加密密钥，尤其是 `SMS_CODE_KEY` 和 `SMS_TOTP_KEY`，请将 `.env.production` 一并纳入安全备份。迁移失败时终止启动流程并保留备份，后续根据失败输出确认恢复步骤。

### 鲁班联调

生产脚本选择鲁班通道，通过 `.env.production` 提供 `SMS_LUBAN_API_KEY`。本机联调可在 `backend/.env` 将 `SMS_PROVIDER` 设为 `luban`。使用鲁班账户确认国家筛选参数和号码有效期后，调整 `SMS_LUBAN_COUNTRY_PARAMETER`、查询频率及等待时间。验证同号复用的费用和验证码更新行为后，可用 `SMS_ENABLE_REUSE=true` 开放按钮。

订单进入「待核对」后，通过鲁班记录确认结果，在本系统填写证据引用及核对结论。如果证据暂时不足，继续保留待核对状态。后台结构化日志提供心跳、最老排队动作的等待时间和待核对数量。

```bash
docker compose --env-file .env.production -p skyai-sms-prod -f compose.yaml -f compose.production.yaml logs -f worker
```

## 验收命令

后端测试使用模拟上游与独立 SQLite 数据库，覆盖动态码并发防重放、恢复码换绑、旧会话失效、鉴权和续期，以及取号、释放和复用的业务流程。

```powershell
cd backend
uv sync --locked
uv run --locked pytest -q
cd ../frontend
npm ci
npm run build
```

真实鲁班账号、MySQL 部署和供应商异常契约的确认项见 [设计方案](./DESIGN.md)。
