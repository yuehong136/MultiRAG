# 网页飞书登录

本包实现 [EIM-ADR-29](../../docs/enterprise-identity-mcp/DECISIONS.md#eim-adr-29网页飞书登录分两层基础层按-app-范围身份认人)
的基础层：只要一个飞书（或 Lark）应用的 App ID 与 App Secret，就能让用户用飞书账号登录网页端。
表结构见 [CONTRACTS §3.15](../../docs/enterprise-identity-mcp/CONTRACTS.md#315-网页登录身份与注册申请)，
任务状态见 ROADMAP 的 EIM-I9。组织开启了企业连接时，其成员的网页登录改走 EIM，见下文「企业连接」。

## 谁能登录

由飞书应用类型决定，不由本模块决定：企业自建应用只接受本企业、且在应用「可用范围」内的成员，
其他人换 token 时飞书返回 20010，页面显示 `not_in_app_scope`。商店应用面向所有组织，可用
`allowed_tenant_keys` 限定组织。

## 配置

部署配置 `authentication.feishu`（`service_conf.yaml` 或本机 `local.service_conf.yaml`）逐字段优先，
写了的字段在管理后台显示为只读；没写的字段由管理后台 `/api/v1/admin/auth/feishu` 填写，存
`t_ai_system_settings` 的 `auth.feishu.*` 行。

| 字段 | 默认 | 说明 |
|---|---|---|
| `enabled` | `false` | 登录页是否显示飞书登录 |
| `app_id` / `app_secret` | 空 | 应用凭据；后台保存的 Secret 用 `channels.control.secret_encryption_key` 加密，只写不读 |
| `domain` | `feishu` | `lark` 为国际版 |
| `redirect_uri` | 空 | 必须与飞书后台「安全设置 → 重定向 URL」逐字一致；非回环地址必须 https，不能带查询串或片段 |
| `registration` | `approval` | 新用户：`closed` 不开放、`approval` 需管理员审批、`open` 直接开通 |
| `allowed_tenant_keys` | 不限 | 允许的飞书组织 tenant_key |
| `token_endpoint_version` | `v2` | 仅部署配置。飞书授权页写明 PKCE 暂时只能配 v2，v3 会回 20049；飞书支持后再切 `v3` |
| `extra_ca_bundle_file` | 空 | 仅部署配置。PEM 证书的绝对路径，追加到默认根证书之后，只用于飞书登录的请求；用于企业 TLS 检查代理或私有 CA。换文件需重启 |
| `start_limit_per_minute` | `120` | 仅部署配置。每个客户端地址（IPv6 按 /64）每分钟最多发起几次飞书登录，设置页关联按用户计；超出答 `unavailable`、不存流程。`0` 不限 |

不需要申请额外权限（scope）：登录只读取用户基本信息。

## 流程与结果

1. `POST /api/v1/auth/feishu/start` 返回授权地址和 `flow_secret`。网页把 `flow_secret` 存进
   sessionStorage 后跳转飞书。
2. 飞书回到 `redirect_uri`，网页把地址栏里的 `code`、`state`（或 `error`）连同 `flow_secret`
   提交 `POST /api/v1/auth/feishu/complete`。
3. 已绑定的账号直接登录，会话 JWT 在响应头 `Authorization`，与密码登录相同。
4. 未绑定的账号得到一次性 `ticket`（10 分钟）。网页据 `registration` 显示「创建账号 / 申请开通」
   （`POST /auth/feishu/register`）和「关联已有账号」（`POST /auth/feishu/link`，原账号邮箱与
   RSA 加密的密码，同登录接口）。

所有业务结果都是 HTTP 200、`retcode` 0，结果在 `data.outcome`：

| outcome | 含义 |
|---|---|
| `signed_in` / `linked` | 已登录 / 已关联（登录页关联会同时登录）；登录时附 `user` 与 `profile`，登录页据 `profile` 记住上次的飞书账号（只作展示） |
| `account_not_found` | 未绑定，附 `ticket`、`registration` 与 `profile`（飞书姓名、头像、组织 `tenant_key`） |
| `pending_approval` / `registration_rejected` / `registration_closed` | 注册申请状态；都附 `ticket`，仍可关联已有账号 |
| `invalid_credentials` | 关联时密码不对；同一票据最多试 5 次 |
| `not_in_app_scope` | 不在应用可用范围（20010），请管理员在飞书后台添加 |
| `tenant_not_allowed` | 组织不在 `allowed_tenant_keys` 里；附 `profile`，页面据此告诉管理员要放行哪个组织 |
| `access_denied` | 用户在飞书拒绝授权 |
| `expired` | 流程或票据过期、已用过、不是同一浏览器发起，或中途换了应用 |
| `account_disabled` / `provider_account_unavailable` | 平台账号停用 / 飞书账号离职、冻结或不存在 |
| `identity_in_use` / `already_linked` | 该飞书账号已绑别人 / 本账号已绑同一应用下的另一个飞书账号 |
| `disabled` / `misconfigured` / `unavailable` | 未启用 / 配置或凭据有误 / 飞书或 Redis 暂时不可用 |
| `link_required` | 企业连接只关联已有账号：附 `ticket`（`registration` 为 `closed`），用原账号密码关联 |
| `not_provisioned` / `not_a_member` | 企业连接为预置模式而管理员没有预置此人 / 账号不是该组织成员 |
| `directory_inactive` | 通讯录显示离职、冻结或未激活 |
| `identity_conflict` | 该飞书账号在组织里绑着另一个平台账号，或与正在关联的账号不一致 |
| `enterprise_unavailable` | 企业连接不健康、缺身份密钥环或开通策略，需要管理员处理 |

在飞书客户端里打开时不经授权页，见下文「飞书客户端内」。

`GET /api/v1/auth/login-options` 告诉登录页显示哪些方式（不含任何凭据）。不放在
`/auth/login/` 下，因为 `/auth/login/{channel}` 会先匹配。

已登录用户在设置页用 `GET /users/me/login-identities` 查看，用
`POST /users/me/login-identities/feishu/start|complete` 关联，用
`DELETE /users/me/login-identities/{id}` 解除；这些接口只接受网页会话，不接受 SDK API Token。

管理后台：`GET/PUT /api/v1/admin/auth/feishu`；`GET /api/v1/admin/auth/registration-requests`，
`POST .../{id}/approve|reject`；`GET /api/v1/admin/auth/feishu/enterprise-connections`，
`PUT .../enterprise-connections/{id}`（`{"web_login_enabled": bool}`，拒绝时 message 为 `other_app` 或
`not_found`）。通用的 `/variables` 接口不能读写 `auth.feishu.*`。

## 飞书客户端内

在飞书客户端（内置浏览器）里打开网页时，用 JSAPI `tt.requestAccess` 取授权码，不跳授权页：首次由
飞书弹窗确认，之后静默。

1. 网页识别到飞书客户端（UA 含 `Feishu` 或 `Lark`，且 `domain` 为 `feishu`），以
   `{"in_client": true}` 调 `start`（设置页关联时调 `/users/me/login-identities/feishu/start`）。
   响应是 `state`、`app_id`、`flow_secret`、`expires_in`，没有授权地址，服务端也不生成 PKCE。
   请求体可省略，省略或 `in_client` 为 false 时是整页授权；多余字段或非布尔值被拒绝。
2. 网页整页加载 `redirect_uri` 那一页（不用应用内路由跳转：飞书按页面加载的地址判断能否调用），
   在 `window.h5sdk.ready` 之后调
   `tt.requestAccess({appID, scopeList: [], state})`，拿到一次性 `code`（3 分钟有效）。
3. 网页照常提交 `complete`。换 token 的方式由服务端记下的流程类型决定，浏览器不能选：端内流程的
   请求体只有 `grant_type`、`client_id`、`client_secret`、`code`（同飞书端内接入指南），端点仍按
   `token_endpoint_version`。之后的认人、注册、企业连接与结果和整页授权相同。

- 飞书后台不用新增配置：调 `requestAccess` 的页面就是已登记的 `redirect_uri`。
- 需要飞书客户端 6.9.0 及以上。`requestAccess` 不可用（版本过低 errno 103、JSSDK 加载失败或超时）
  时网页自动改走整页授权；用户拒绝（errno 2700002）时显示兜底卡片，可改用整页授权或邮箱登录。
  `requestAccess` 一分钟没有回应时显示同一张卡片，但说明是飞书没有回应、不说用户拒绝；授权弹窗可能
  还开着，所以不自动切换流程。
- 不用 `tt.requestAuthCode`：官方已标为停止维护，只服务 6.9.0 之前的客户端，还要另接 v1 换
  token 接口；这些客户端走整页授权。
- Lark 国际版未实测，继续整页授权。
- 退出登录后，本标签页不再自动发起端内登录，直到下次登录成功。

## 企业连接

按 [EIM-ADR-29 第 5 点](../../docs/enterprise-identity-mcp/DECISIONS.md#eim-adr-29网页飞书登录分两层基础层按-app-范围身份认人)，
飞书（不含 Lark）登录换到 profile 后，先看登录人的 `tenant_key` 有没有一个开启了网页登录、且应用就是
登录 App ID 的企业连接（Provider Account）。有就只走 EIM（`api/identity_adapters/web_login.py`）：
I3 读绑定，I4 用该连接的凭据查通讯录，I6 在一个事务里绑定或复核并同步登录身份，再由新的 I3 快照
构造 Principal。这时基础层的 `registration` 和 `allowed_tenant_keys` 不生效；没有这样的连接才走基础层。

- 开关在管理后台「登录与注册 › 企业连接」。别的应用的连接不能开启：open_id 只在签发它的应用内有意义。
- 绑定目标、成员资格与冲突规则见 [CONTRACTS §4.6](../../docs/enterprise-identity-mcp/CONTRACTS.md#46-i6-当前已实现的-provisioninglink-契约)。
  已经用基础层登录过的人，首次经 EIM 登录时绑定到原账号，不新建账号。
- 首次经 EIM 登录网页时补建个人 Tenant 与根目录。
- 设置页把这类登录身份标为「组织管理」（`managed: true`），不能解除；关掉开关后恢复为普通登录身份。
- 依赖身份 HMAC 密钥环（`identity.provisioning`，与机器人 link code 同一份），缺失时一律
  `enterprise_unavailable`，不回落基础层。

## 安全边界

- 认人只用 `(provider, App ID, open_id)`，从不读取或比对邮箱。
- `allowed_tenant_keys` 在换到 profile 时检查，用票据注册或关联已有账号时按当时的设置再查一次：
  票据有效期内名单可能已收紧，票据也可能来自之后关掉了网页登录的企业连接。
- state 与 `flow_secret` 是 256 位随机值，Redis 只存摘要；流程一次性、10 分钟。跨源开发环境
  （Web 5173、API 8123）不依赖 cookie。
- 发起无需登录且每次都存一条流程，所以按 `start_limit_per_minute` 限流：登录按客户端地址计（IPv6
  按 /64），设置页关联按用户计，计数键只存摘要。地址取 uvicorn 解析出的客户端：反向代理在同一主机
  （本仓库 Docker 镜像里的 nginx）时 uvicorn 默认信任它的 `X-Forwarded-For`；代理在别的主机时要设
  `FORWARDED_ALLOW_IPS` 为代理地址，否则所有人共用代理这一个地址的额度。
- Redis 里的流程与票据记录按固定结构严格解码：类型不符、多出或缺少字段、内容损坏都当作没有记录
  （流程答 `expired`，票据失效），不会报 500。滚动发布中，新版本写入了本版本不认识的字段时也是如此。
- 授权码、PKCE verifier、token 与 App Secret 不进日志、异常信息或任何响应。
- 端内流程没有 PKCE（飞书不支持）：授权码由飞书客户端直接交给页面脚本，不经地址栏或 Referer；
  浏览器绑定仍靠 `flow_secret`，流程类型只认服务端记录。
- 本进程不导入 lark-oapi：SDK 会安装进程级事件循环，导入也很慢。

## 排障

- 一直 `misconfigured`：日志 `web_login_event=provider_refused` 带流程类型 `kind`（`redirect` 或
  `in_client`）和飞书错误码。20002 是 Secret
  不对，20071 是 `redirect_uri` 与飞书后台不一致，20049 是 PKCE 校验失败（`token_endpoint_version`
  被改成了 `v3`）。`web_login_event=tls_ca_invalid` 是 `extra_ca_bundle_file` 读不了或不是 PEM。
- 发起就答 `unavailable`：有 `web_login_event=start_limited` 是超过了 `start_limit_per_minute`，一分钟后
  恢复；所有人同时被限多半是代理地址没被信任（见安全边界）。
- 一直 `unavailable`：`web_login_event=provider_unreachable` 是连不上飞书；没有这条则多半是 Redis。
  `error_type=ConnectError` 而浏览器能打开飞书授权页，先查 TLS：公司网络可能把 `accounts.feishu.cn`
  交给内网 TLS 检查设备，证书由企业 CA 签发（`openssl s_client -connect accounts.feishu.cn:443`
  看签发者），把该 CA 的 PEM 配进 `extra_ca_bundle_file`。不要关闭证书校验或改全局 `SSL_CERT_FILE`。
- 飞书里打开仍跳授权页：每次发起都有 `web_login_event=flow_started intent=… kind=…`。`kind=in_client` 之后
  紧跟一条 `kind=redirect`，说明端内取码失败（客户端过旧、JSSDK 加载失败或超时），网页改走了整页授权。
- 后台显示 `app_secret_unreadable`：保存 Secret 时用的加密密钥已不在密钥环里，重新填写 Secret。
- 离职：基础层没有通讯录权限，只能靠飞书拒绝已停用账号的授权，已签发的会话到期才失效。企业连接
  每次登录都查通讯录，离职即拒绝登录；已签发的会话同样到期才失效。
- 经企业连接被拒：日志 `web_login_event=enterprise_refused stage=… code=…`。`stage=route` 是连接本身
  （不健康时 code 为 `health_<状态>`），`binding` 是 I3 已有绑定，`provisioning` 是 I6（`keyring_unavailable`
  为缺密钥环），`directory` 是通讯录（`IDENTITY_PROVIDER_CREDENTIAL_UNAVAILABLE` 是连接凭据取不到）。
