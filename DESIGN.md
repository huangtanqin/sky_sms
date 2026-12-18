# 验证码接收平台设计

## 1. 业务范围与部署前提

一期面向一个预置管理员，使用一个鲁班短信账户，按单机、低并发和允许短时中断的场景设计。管理员登录后选择国家和项目，提交取号，查看并复制收到的验证码，或在等待期间释放号码。历史记录覆盖本系统发起的订单。同号复用在确认供应商支持及费用规则后开放，由管理员手动发起。 [鲁班验证码接收说明](https://lubansms.com/api_docs/#:~:text=getNumber) · [号码复用说明](https://lubansms.com/document?id=6)

| 页面 | 主要操作 |
| --- | --- |
| 登录 | 使用预置账号密码登录 |
| 收码工作台 | 查询国家和项目，查看供应商和参考价格，取号，复制手机号和验证码，释放号码 |
| 订单历史 | 按时间和状态筛选本地订单，查看脱敏号码、动作结果及待核对原因 |
| 订单核对 | 查看结果不明的动作，记录供应商证据和人工确认结果 |

## 2. 技术架构

前端采用 **React + TypeScript**。后端采用 **FastAPI + Pydantic**，通过 **SQLAlchemy 2.x + PyMySQL** 访问 MySQL，使用 **Alembic** 管理迁移。访问数据库的 FastAPI 路由采用同步 `def`，每个请求有独立的数据库会话。Nginx 托管前端，并将同域的 `/api/` 转发给 Uvicorn。 [FastAPI 同步路由](https://fastapi.tiangolo.com/async/#path-operation-functions) · [SQLAlchemy MySQL 驱动](https://docs.sqlalchemy.org/en/20/dialects/mysql.html#pymysql) · [Alembic](https://alembic.sqlalchemy.org/en/latest/)

```mermaid
flowchart LR
    Web["React 工作台"] -->|同源 HTTPS| API["FastAPI"]
    API -->|读写账号、会话和订单| DB[(MySQL)]
    API -->|查询国家和项目| Luban["鲁班短信 API"]
    Worker["独立 Python 后台进程"] -->|认领动作并保存结果| DB
    Worker -->|取号、查码、释放、复用| Luban
```

FastAPI 将订单和动作写入 MySQL。独立后台进程负责调用鲁班并保存结果。浏览器仅查询本地订单状态，初始查询间隔设为 5 秒。页面关闭后，后台仍按订单计划执行查码。上游查码频率由后台单独配置，并以联调确认的供应商限额为准。

## 3. JWT 登录与会话

- **账号初始化。** 默认用户名为 `admin`。部署时用初始化命令创建缺失的账号，初始密码由部署配置注入，并通过 `pwdlib` 保存 Argon2id 散列。 [FastAPI 密码散列指南](https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/#password-hashing)
- **认证器绑定与登录。** 部署者从受控主机发起首次绑定，由 Google Authenticator 扫码并提交首组 6 位动态码确认。FastAPI 内的 TOTP 组件采用 RFC 6238 和 30 秒时间步。密码通过后创建 5 分钟的待验证记录，浏览器使用独立的 `HttpOnly`、`SameSite=Strict` Cookie 提交动态码。动态码校验、待验证记录消费和会话创建通过同一个数据库事务完成。每次待验证最多失败 5 次，并按账号和来源限流。管理员认证全程禁用短信验证码。 [TOTP 标准](https://datatracker.ietf.org/doc/html/rfc6238)
- **换绑与恢复。** 密码和旧认证器动态码，或密码和离线一次性恢复码，可发起新认证器绑定。确认新设备后更新绑定版本，撤销该管理员的旧会话、待验证记录和恢复码，并生成一批新的恢复码。访问 JWT 和刷新凭据都要求会话记录包含当前绑定版本的 TOTP 验证。失去恢复码时，由部署主机的运维人员执行交互式重绑。 [NIST 恢复码规范](https://pages.nist.gov/800-63-4/sp800-63b.html#saved-recovery-codes)
- **访问令牌。** FastAPI 用 PyJWT 签发 `HS256` JWT。部署配置提供 32 字节随机签名密钥。必填声明包括管理员 ID `sub`、会话 ID `sid`、签发方 `iss`、受众 `aud`、签发时间 `iat` 和到期时间 `exp`。React 将访问令牌放在内存中，通过 `Authorization: Bearer <access_token>` 调用业务接口。访问令牌默认有效 15 分钟，并受会话到期时间约束。FastAPI 固定验签算法，并核验声明、账号状态以及 `sid` 所属管理员和会话的到期、撤销状态。 [JWT 安全实践](https://www.rfc-editor.org/rfc/rfc8725.html#section-3) · [PyJWT 验签文档](https://pyjwt.readthedocs.io/en/stable/api.html#jwt.decode)
- **续期。** 会话默认最长 8 小时。服务器生成随机刷新凭据，MySQL 保存其哈希。浏览器通过 `HttpOnly`、`Secure`、`SameSite=Lax` Cookie 提交刷新凭据。页面重载或访问令牌到期时调用刷新接口。后台在一个事务中验证并轮换当前凭据，只有一次并发更新能成功。前端合并同页的并发续期，并通过跨标签页锁串行执行同一浏览器中的续期和退出。若服务端已完成轮换但浏览器未收到新凭据，界面回到登录页。 [刷新令牌保护](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14.2)
- **退出与来源校验。** 退出接口使用有效的访问 JWT 或刷新凭据定位当前会话，撤销会话后清除刷新 Cookie 和页面内的凭据。后续业务请求在检查 `sid` 时立即拒绝该会话。登录、续期和退出精确匹配部署配置中的前端来源。`Origin` 缺失时按完整来源核验 `Referer`，两者都无法证明同源时返回 `403`。会话或访问令牌失效返回 `401`。 [OWASP 同源校验](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html#using-standard-headers-to-verify-origin)

## 4. 本系统接口与鲁班接口

业务接口统一检查访问 JWT 和管理员会话。取号、释放和复用通过 `POST` 接收操作意图，入队成功后返回 `202` 和本地订单 ID。读取订单详情及历史只使用本地数据。

| 本系统接口 | 用途 | 执行位置或鲁班接口 |
| --- | --- | --- |
| `POST /api/login` | 验证密码并创建待验证记录 | FastAPI |
| `POST /api/login/otp` | 校验认证器动态码后取得访问令牌 | FastAPI |
| `POST /api/login/rebind`、`POST /api/login/recovery` | 用当前动态码或恢复码发起换绑 | FastAPI |
| `GET /api/login/enrollment/qr`、`POST /api/login/enrollment/confirm` | 显示新绑定二维码并验证新设备 | FastAPI |
| `POST /api/login/cancel` | 取消当前待验证流程 | FastAPI |
| `POST /api/refresh` | 轮换刷新凭据并取得新的访问令牌 | FastAPI |
| `POST /api/logout` | 撤销当前会话 | FastAPI |
| `GET /api/session` | 查看当前登录状态 | FastAPI |
| `GET /api/countries` | 查询可选国家和地区 | `countries` |
| `GET /api/services` | 按国家及关键词分页查询项目和供应商 | `List` |
| `POST /api/orders` | 创建取号订单 | 后台调用 `getNumber` |
| `GET /api/orders` | 查询历史，支持筛选待核对订单 | MySQL |
| `GET /api/orders/{id}` | 查看号码、订单状态和展示期内的验证码 | MySQL，由后台通过 `getSms` 更新 |
| `POST /api/orders/{id}/release` | 提交释放动作 | 后台调用 `setStatus`，传 `status=reject` |
| `POST /api/orders/{id}/reuse` | 创建关联原单的复用订单 | 后台调用 `getAgainNmuber` |
| `POST /api/orders/{id}/reconcile` | 记录有供应商证据的人工核对结果 | MySQL |

所有鲁班调用使用 HTTPS，`apikey` 由服务端在发出请求时注入。`List` 保留文档中的大写 `L`。真实账户的只读联调已确认 `country` 能按国家筛选，`countryName` 会返回混合国家。国家目录提供英文名称时，服务端用该名称配合 `language=en` 查询，界面按地区代码显示中文名称。后端核对每条服务的国家与请求一致，再允许提交取号。 [鲁班 API 文档](https://lubansms.com/api_docs/#:~:text=List)

## 5. MySQL 数据模型

| 表 | 主要字段与约束 |
| --- | --- |
| `admin_user` | 管理员 ID、唯一用户名、密码散列、启用状态 |
| `admin_totp` | 管理员 ID、独立密钥加密的 TOTP 种子、密钥标识、绑定版本、最近成功的时间步 |
| `auth_challenge` | 待验证 Cookie 哈希、用途、管理员及绑定版本、到期和使用时间、尝试次数、待启用的种子密文 |
| `auth_recovery_code`、`auth_rate_limit` | 恢复码哈希、消费时间及认证限流计数 |
| `auth_session` | 会话 ID、管理员 ID、唯一刷新凭据哈希、创建时间、绝对到期时间、撤销时间、TOTP 验证时间和绑定版本 |
| `sms_order` | 本地订单 ID、管理员 ID、原订单 ID、上游 `service_id` 和 `request_id`、国家、项目、供应商、参考价格、号码、状态、验证码密文、展示截止时间、下次查码时间、本地等待截止时间、处理标识及租约截止时间、创建和更新时间 |
| `sms_order_action` | 动作 ID、订单 ID、管理员 ID、动作类型、幂等键、参数摘要、状态、认领标识、开始和结束时间、结果摘要、核对结果、证据引用和核对时间。对管理员 ID 和幂等键设联合唯一约束，并用唯一的未决订单标识限制同一订单的未决写动作 |

手机号、验证码及上游编号以字符串解释，保留前导零和号码原始格式。验证码以密文存储，参考价格用 `DECIMAL` 保存。同一上游 `request_id` 同时只归属一笔可轮询的本地订单，历史订单可保留该编号用于追溯。订单建立 `(status, next_poll_at)` 索引，动作建立状态和创建时间索引，供后台调度和核对使用。

## 6. 订单状态、幂等与故障恢复

### 提交与认领

1. 取号、复用和释放都携带 `Idempotency-Key`。前端对一次业务操作生成一个键，重复点击、网络重试和鉴权续期后的重发均沿用该键。参数摘要覆盖动作类型、目标订单和业务参数。后端以唯一约束处理并发。相同键和相同参数返回原操作结果，相同键对应不同参数时返回 `409`。
2. 取号和复用将本地订单与待执行动作在同一事务写入。释放针对有上游编号且处于等待或「等待已停止」的订单，入队时检查该单是否已有未决写动作。后台用短事务认领动作，写入开始时间、认领标识和订单租约，然后提交事务再发出上游 HTTP 请求。查码与写动作共用订单租约。写回时校验认领标识和当前状态，并在同一事务更新动作和订单。 [MySQL 锁定读](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)
3. 后台重启时恢复待执行动作和到期的查码计划。对于可能已发出、结果未落库的写动作，将其标为待核对。取号、释放和复用按单次派发处理，上游无明确结果时暂停该动作的自动重试。请求超时应短于认领租约，留出结果写回时间。 [HTTP 重试语义](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2)

### 查码与释放

| 上游结果或本地事件 | 订单处理 |
| --- | --- |
| 取号明确成功，返回 `number` 和 `request_id` | 保存原始字段，进入等待状态，并安排首次查码 |
| `getSms` 返回 `code=0, msg=wait` | 继续等待，更新下次查码时间 |
| `getSms` 返回 `code=0, msg=success` 且包含 `sms_code` | 加密保存验证码和展示截止时间，状态改为已收到 |
| 正在等待的订单收到供应商超时状态 `code=400, msg=wrong_status` | 记录为上游已过期 |
| 达到本地等待截止时间 | 显示「等待已停止」，保留已知订单信息及核对入口 |
| 查询出现临时网络错误或限流 | 按配置有限退避，保留最后一次已确认状态 |
| 鲁班明确确认释放成功 | 状态改为已释放，停止该单查码 |
| 鲁班明确拒绝写动作 | 记录动作失败与脱敏原因。取号或复用订单标为失败，释放失败时以最后一次确认的订单状态展示 |
| 上游写入结果不明 | 保留动作及核对线索，订单进入「待核对」 |

后台按订单串行执行查码与释放。若先确认收到验证码或上游已过期，取消尚未发出的释放动作。若先确认释放，后续查码结果只能按有效认领标识和当前状态写入。处理时分别判断 HTTP 状态、响应格式及鲁班的业务 `code` 和 `msg`。 [鲁班收码与释放说明](https://lubansms.com/api_docs/#:~:text=getSms)

### 待核对订单

工作台展示订单 ID、国家和项目、最后动作、发起时间、上游 `request_id`（如已知）和脱敏错误摘要。管理员通过供应商控制台或已验证可用的历史记录核对。系统记录核对人、核对时间和证据引用，并按明确结果更新订单。

| 核对结果 | 处理 |
| --- | --- |
| 确认已取号或复用 | 补录供应商号码和 `request_id`，校验活跃归属，再按供应商当前状态恢复查码或录入终态 |
| 确认已释放 | 更新为已释放 |
| 确认原动作未生效 | 关闭原动作。管理员可按订单状态发起新的操作，并使用新幂等键 |
| 证据不足 | 保留待核对状态和已有线索 |

本地幂等键的保证范围是本系统提交。供应商文档中的 `smsHistory` 示例展示了历史短信记录，待收订单的可见性及查码成功后能否重复读取同一结果需在联调中验证。系统以明确的供应商结果或核对证据判定上游操作是否生效。 [鲁班短信历史文档](https://lubansms.com/api_docs/#:~:text=smsHistory)

## 7. 敏感数据与日志

- 验证码只在已授权订单详情的展示期内返回。每次读取都校验截止时间，前端到期清除已展示的验证码，后台定期清理到期密文。历史列表只展示脱敏号码和订单状态。含验证码或令牌的响应设置 `Cache-Control: no-store`。 [HTTP 缓存规范](https://www.rfc-editor.org/rfc/rfc9111.html#section-5.2.2.5)
- JWT 签名密钥、验证码加密密钥和鲁班 API Key 由部署配置分别提供。应用、上游 HTTP 客户端及错误追踪统一脱敏，记录本地订单 ID、动作、耗时及错误分类。请求 URL、请求头和响应内容中的密钥、令牌、手机号和验证码按对应规则屏蔽。 [OWASP 日志脱敏](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude)

## 8. 部署、监控与验收

Docker Compose 运行 Nginx、FastAPI、独立后台进程和 MySQL。项目数据库为 `skyai_sms`。首次部署执行 Alembic 迁移及管理员初始化，再启动 API 与后台进程。会话时长、验证码展示期、上游请求超时、本地等待预算、查码频率及并发上限都通过配置管理。

运行时查看后台进程心跳、最老待执行订单的等待时间、待核对订单数和上游超时及限流次数。普通后台重启按动作认领状态恢复。若从数据库快照恢复，先暂停写动作调度，核对快照之后可能已发出的上游动作，再恢复确认未派发的任务。

| 验收场景 | 通过条件 |
| --- | --- |
| 同一操作重复提交 | 只创建一条本地操作，重复请求返回原订单 |
| 上游执行后响应丢失，或后台在写回前退出 | 原订单进入待核对，保留动作线索，后台不会自行再次取号或释放 |
| 查码期间关闭页面或重启后台 | 已确认的订单状态可恢复，待查订单继续按计划查询 |
| 收码和释放同时到达 | 同一订单具备明确终态，迟到结果无法覆盖该终态 |
| 多标签页同时续期、刷新响应丢失、退出后继续访问 | 同一旧刷新凭据至多轮换一次。刷新失败时可重新登录。撤销后旧 JWT 的后续请求返回 `401` |
| 验证码展示期结束 | 详情接口停止返回验证码，历史保留脱敏信息，到期密文由后台清理 |
| 真实鲁班联调 | 确认国家筛选参数、号码有效期、查码限频、重复查码行为、待收订单核对能力，以及复用的费用、`request_id` 和短信更新行为 |

本设计基于鲁班公开接口文档。实际供应商响应、容量与核对能力以真实账户联调结果为准。
