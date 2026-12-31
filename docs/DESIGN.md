# fast-sandbox 设计文档

状态：草案 v0.34
目标运行环境：Linux 物理机、虚拟机或容器（x86_64 / arm64）。按能力探测适配，见第 8.10 节
实现语言：Python 3.13（最低支持 3.12），使用 uv 管理依赖与虚拟环境
内核：bubblewrap（`bwrap` 可执行文件，只通过 `subprocess` 调用，不链接 libbwrap）

---

## 1. 背景与目标

fast-sandbox 是一个轻量级、进程隔离的 agent 沙箱服务，同时提供远程文件管理能力。客户端主要是 deepagents 等 agent 框架，同时有一个浏览器 UI 供人使用。

目标：

1. **MCP server（远程 HTTP）**：通过 Streamable HTTP 暴露 MCP 工具，认证方式为 Bearer 凭据（个人 agent 用 PAT，多租户 agent 平台用签名 JWT）。
2. **文件工具**：暴露 deepagents filesystem backend 的全部工具：`ls`、`read_file`、`write_file`、`edit_file`、`glob`、`grep`、`delete`。写入类工具全部开放。
3. **execute 工具**：在沙箱内执行命令。沙箱由 bwrap 提供进程、挂载、网络和用户命名空间隔离。
4. **多租户与项目**：租户由认证身份决定，一个租户对应一个用户。沙箱按“租户 × 项目”隔离（第 21 章）。工作区自动创建。
5. **共享只读目录**：沙箱根下有一个 `shared/`，映射到所在项目的只读共享目录。
6. **skills**：项目的共享 skills 对项目内所有租户可见；每个租户在每个项目中还有自己的 skills。两者都必须符合标准 skill 格式，脚本必须可执行。
7. **UI**：浏览器中以文件系统方式浏览当前租户的文件，并支持上传、下载、新建文件夹、删除，以及管理个人访问令牌。
8. **开源工程化**：许可证、CONTRIBUTING、SECURITY、CI、语义化版本、可复现测试。

非目标（v1 不做）：

- 不支持 Windows 或 macOS 运行时。bwrap 只在 Linux 上可用，macOS 开发通过 Lima、OrbStack 或容器完成。
- 不支持 stdio 传输，只支持远程 HTTP。
- 不支持对象存储后端，只使用本地磁盘上的租户目录。
- 不做完整的计费系统，只做基础限额（见第 8.5 节）。
- 不做 Kubernetes 编排。部署形态为单机 systemd 服务或单个容器。
- 不做带语法高亮的代码编辑器和 Markdown 渲染。网页只提供纯文本编辑（第 11.8 节）。

---

## 2. 术语

| 术语 | 含义 |
|---|---|
| 租户（tenant） | 一个经认证的用户，租户名即 username。 |
| 项目（project） | 隔离单位。有自己的成员、共享目录和共享 skill。见第 21 章。 |
| 租户根（tenant root） | 租户在某个项目中的工作目录 `<workspace_root>/<project>/tenants/<tenant>/`。文件工具和 execute 中都映射为 `/`。 |
| 租户 HOME | `<tenant_home_root>/tenants/<tenant>/`，在沙箱中挂到 `$HOME`，同一租户的所有项目共用。 |
| 主体（principal） | 经 token 认证后的调用方，携带 `sub`、租户、scope。 |
| 沙箱（sandbox） | 一次 `execute` 调用启动的 bwrap 进程树。每次调用都是新的 namespace。 |
| 保留名（reserved name） | 租户根下由系统使用的顶层名称，如 `usr`、`etc`、`shared`。这些名称对文件工具和 UI 完全不可见，且不能被用户占用。系统目录只在 execute 中可见。 |
| 共享目录（shared） | `<workspace_root>/<project>/shared/`，在该项目每个租户的 `/shared/` 下只读可见。 |
| skills | 符合 agentskills.io 标准的 skill 集合。共享 skill 位于 `<workspace_root>/<project>/shared_skills/`，租户 skill 位于租户根的 `/skills/`。 |
| 共享 HOME | `<tenant_home_root>/shared_home/`，其一级条目只读出现在每个租户的 `$HOME` 下，跨项目。 |
| 系统管理员 | 配置 `[auth] admins` 中的用户。 |
| 文件操作（fs op） | 由 fast-sandbox 宿主进程直接完成的文件读写，不进入沙箱。 |

---

## 3. 总体架构

```
                        ┌─────────────────────────────┐
  agent / deepagents    │  身份提供方（IdP / 认证代理） │  身份源
        │               └──────────────▲──────────────┘
        │ Bearer token                 │ JWKS / 元数据
        ▼                              │
┌───────────────────────────────────────────────────────────────┐
│ fast-sandbox 进程（systemd 服务，运行在宿主机 Linux 上）         │
│                                                               │
│  ┌──────────────┐   ┌────────────────┐   ┌──────────────────┐  │
│  │ HTTP 入口     │──▶│ 认证 & 租户解析 │──▶│ MCP 工具分发      │  │
│  │ /mcp          │   │ (auth, tenancy)│   │ (mcp/tools.py)   │  │
│  │ /home, /api/v1│   └────────────────┘   └───┬──────────┬───┘  │
│  └──────────────┘                            │          │      │
│        ▲                           文件操作  │          │ execute │
│        │ 浏览器（读写）           (jail)    ▼          ▼      │
│  ┌─────┴─────┐                 ┌────────────────┐  ┌──────────────────┐
│  │ UI 静态页  │                 │ fs/ops.py      │  │ sandbox/bwrap.py │
│  └───────────┘                 │ 宿主进程内执行  │  │ 构造 bwrap argv  │
│                                └───────┬────────┘  └────────┬─────────┘
│                                        │                    │ subprocess
└────────────────────────────────────────┼────────────────────┼──────────┘
                                         ▼                    ▼
   <workspace_root>/<project>/tenants/<tenant>/  ◀── bind 为沙箱的 /
   <workspace_root>/<project>/shared/            ◀── ro-bind 为沙箱的 /shared
   <tenant_home_root>/tenants/<tenant>/          ◀── bind 为沙箱的 $HOME
```

请求路径有两条：

- **文件工具与 UI 文件接口**：HTTP → 认证 → 租户解析 → 项目成员检查 → 宿主进程 jail 检查 → 读写租户根或租户 HOME。不起 bwrap。
- **execute**：HTTP → 认证 → 租户解析 → 项目成员检查 → 并发许可 → 准备保留名占位与 skill 挂载 → 构造 bwrap 参数 → 启动沙箱 → 收集输出 → 返回。

文件工具高频、延迟敏感，每次都起 bwrap 会增加开销。execute 才是任意代码执行的入口，必须放进沙箱。

---

## 4. 技术选型

| 领域 | 选择 | 理由 |
|---|---|---|
| 语言 | Python 3.12+ | 与 deepagents 同语言，工具语义可直接对齐。 |
| 依赖与环境 | uv（`pyproject.toml` + `uv.lock`） | 开源 Python 项目的标准做法，锁文件可复现。 |
| MCP | 官方 `mcp` Python SDK（FastMCP） | 官方维护，支持 Streamable HTTP 与 OAuth 资源服务器。 |
| HTTP | Starlette / FastAPI，uvicorn | 与 MCP SDK 的 ASGI 集成一致。UI 与 MCP 共用进程。 |
| JWT | PyJWT + JWKS 缓存 | 本地校验签名与 audience，不依赖每次请求回调 IdP。 |
| 配置 | TOML（`tomllib`）+ pydantic 校验 | 标准库解析，校验失败即启动失败。 |
| 数据库 | SQLite（v1），SQLAlchemy Core | 单机部署不需要独立数据库服务，后续可换后端（第 10.1 节）。 |
| 沙箱 | bubblewrap（系统包安装，按功能探测） | 无 root 进程隔离方案。 |
| 资源限制 | cgroup v2 委派（systemd `Delegate=yes`） | bwrap 本身不做 CPU、内存、进程数限制。 |
| 测试 | pytest、hypothesis（路径模糊测试） | 安全相关代码需要性质测试。 |
| 工程 | ruff、mypy（strict）、pre-commit | 最小工具链。 |
| UI | 原生 HTML + 少量 JS（无构建步骤） | 减少供应链面，便于审计。 |

不选 Node 和 Go。Go 的单二进制分发是优势，但 deepagents 与 MCP Python SDK 都在 Python 生态中，跨语言会增加维护成本。

不选 Rust。分析见附录 B。

---

## 5. 身份与多租户

### 5.1 统一身份

- **身份源**：部署时选择，通过登录适配器接入（见第 5.1.1 节）。更换身份源时 MCP 侧不变。
- **统一标识**：配置项 `[auth] user_claim` 指定从登录结果中取哪个字段作为 username，应选择唯一且不会变化的字段。OIDC 常用 `preferred_username` 或 `sub`，按 IdP 文档选择。
- **租户名**：`tenant = normalize(username)`。规则见第 5.6 节。
- **结果**：三种入口解析到同一个 username，因此同一项目中进入同一个租户根，并共用一个租户 HOME。

### 5.1.1 登录适配器

UI 的登录由 `IdentityProvider` 端口实现，接口为：输入浏览器请求，输出 `Principal`（username 加显示信息）。端口定义在 `ports/`，实现放在 `adapters/auth/`。

| 适配器 | `[ui] login` 取值 | 协议 | 标准性 | 说明 |
|---|---|---|---|---|
| OIDC | `oidc` | Authorization Code + PKCE，校验 `id_token` | OAuth 2.0 / OIDC 标准 | 配置 `issuer`、`client_id`、`client_secret`、`redirect_uri` |
| 认证代理 | `proxy-jwt` | 前置代理在请求头中转发签名 JWT | JWT（RFC 7519），请求头名由代理决定 | 配置 `proxy_header` 和 `proxy_public_key`，验签并检查过期时间后读 `user_claim` |
| 插件 | 插件注册的名称 | 由插件决定 | — | 用于私有格式的认证代理或单点登录 |

插件通过 Python entry point（组名 `fast_sandbox.identity_providers`）注册，实现 `IdentityProvider` 接口，作为独立的包安装。插件负责验证身份来源，插件专有的配置放在 `[ui.options]` 中。

`oidc` 默认从校验过的 `id_token` 读取用户。有些身份提供方换 token 时不返回 `id_token`，不符合 OIDC 规范，此时设 `[ui] oidc_user_source = "userinfo"`，改从用户信息接口读取。

服务端的会话 cookie 由登录适配器之后的代码统一签发，各适配器产生的会话格式相同。

### 5.2 三种入口

| 入口 | 凭据 | 凭据如何获得 | 服务端如何得到 username |
|---|---|---|---|
| UI（浏览器） | 登录适配器产生的会话 | 用户经登录适配器完成 IdP 登录 | 适配器返回 Principal，取 `user_claim` 作为 username |
| 个人 agent | 个人访问令牌（PAT） | 用户登录 UI 后生成，只显示一次 | PAT 绑定的 username |
| 多租户 agent 平台 | 平台签名的 JWT | 平台用自己的私钥签发，每次请求或短期缓存 | JWT 中 `auth.platform_user_claim` 指定的 claim（默认 `sub`） |

**PAT 规则**：

- 格式：`fsb_` 加 32 字节随机数的 base64url 编码。
- 存储：只存 SHA-256 哈希，不存明文。
- 有效期：默认 90 天，最长 365 天；`auth.pat_allow_never = true`（默认 `false`）时可选永不过期（`expires_days: null`，存为 9999-12-31）。关闭该项只阻止新建，已有的永久令牌需撤销。可随时撤销。有效令牌每人最多 20 个。已撤销和过期的记录保留 30 天、最多 100 条，在创建新令牌时清理。
- 每个用户可以有多个 PAT，每个 PAT 有名称和 scope。
- PAT 不能用来管理 PAT。创建、撤销 PAT 只能通过 UI 的登录会话完成。

**平台 JWT 规则**：

- `iss`：平台的 issuer 名，必须等于 `auth.platform_issuer`。
- username：取 `auth.platform_user_claim`（默认 `sub`）。可以是列表，使用令牌中第一个存在的 claim；存在但不可用则拒绝，不回退。
- `aud`：本服务的 MCP 地址。
- 调用方标识：取 `auth.platform_actor_claim`（默认 `act`，见 RFC 8693），用于审计。用 `sub` 表示 agent 的平台设为 `sub`。
- `exp`：不超过 `auth.platform_max_lifetime` 秒（默认 300）。
- `scope`：有该 claim 时用它；没有时用 `auth.platform_default_scopes`（默认空，即无权限）。
- 签名：平台私钥签名，本服务通过 `auth.platform_jwks` 验签。

### 5.3 Bearer 凭据校验

每个请求的 `Authorization: Bearer <凭据>` 按下面顺序处理，任一步失败返回 401：

1. 以 `fsb_` 开头：按 PAT 处理。计算 SHA-256，查哈希表，检查未撤销且未过期，得到 username。
2. 否则按 JWT 处理：
   - `alg` 只允许 `RS256`、`ES256`，拒绝 `none` 和 HMAC。
   - `iss` 必须等于 `auth.platform_issuer`。
   - 签名由 `auth.platform_jwks` 中对应 `kid` 的公钥验证。只发布了一个公钥时，令牌可以不带 `kid`（文件和 URL 相同）。算法与公钥类型不符按验证失败处理。
   - `aud` 必须等于本服务的 MCP 地址。
   - `exp`、`nbf` 有效，时钟偏差允许 60 秒。
   - 取 `auth.platform_user_claim`（默认 `sub`）得到 username。
3. 两种都不是：返回 401。

工具参数中不允许出现身份字段。

### 5.4 Scope 与权限

| Scope | 允许的操作 |
|---|---|
| `sandbox:files.read` | MCP：`ls`、`read_file`、`glob`、`grep`。UI：列目录、读文件、下载。 |
| `sandbox:files.write` | MCP：`write_file`、`edit_file`、`delete`。UI：上传、新建文件夹、删除。 |
| `sandbox:execute` | MCP：`execute`。 |

- UI 的登录会话拥有全部 scope。
- PAT 的 scope 在创建时选择，默认只有 `files.read` 和 `files.write`。
- 平台 JWT 的 scope 由平台在 `scope` 声明中给出，服务端只接受其中属于上表的值；没有该声明时使用 `auth.platform_default_scopes`。

### 5.4.1 关闭认证（仅开发用）

`[auth] disabled = true` 时不校验任何凭据，所有请求视为用户 `disabled_user`（默认 `dev`），拥有全部 scope。

- 默认只允许监听本机地址。监听其他地址还需 `disabled_allow_remote = true`。
- 请求的 `Host` 必须是本机或 `public_url` 的主机名，带 `Origin` 时必须与 `Host` 一致，防止浏览器中的其他网页调用本服务。
- 启动时记录告警，审计记录的 `channel` 为 `anonymous`。

### 5.5 静态租户模式（已移除）

早期版本允许 `tenancy.tenant` 写固定名，让所有人共用一个租户。它与按用户分配项目角色冲突，随项目功能移除。

### 5.6 租户名规则与动态创建

- `normalize(username)`：username 必须匹配 `^[a-z][a-z0-9_-]{0,62}$`，不通过则拒绝。
- 不做大小写归一化。含大写字母的 username 直接拒绝，避免大小写不敏感的文件系统上两个名字指向同一目录。
- 保留名 `.`、`..`、`_system` 不可用作租户名。
- 租户根为 `<workspace_root>/<project>/tenants/<tenant>/`，租户 HOME 为 `<tenant_home_root>/tenants/<tenant>/`。拼接后检查父目录符合预期。
- 两者不存在时在首次访问时创建。
- 租户根创建时的内容见第 6 节（保留名占位、`skills/`、`tmp/`、HOME 挂载点）。
- 谁能创建租户，由谁能拿到凭据决定：UI 登录用户、持有 PAT 的用户、可以签发平台 JWT 的平台。

### 5.7 agent 平台的集成要求

- 平台必须在每个 HTTP 请求上设置 `Authorization` 头，不能只在连接建立时设置一次。
- 平台必须在会话层按请求取用户的 JWT，不能让模型参与。
- 平台不得把 username 放进工具参数，也不得转发用户自己的 PAT。
- 平台私钥必须按密钥管理规范保存，并支持轮换（JWKS 中同时保留新旧 `kid`）。
- 平台签发 JWT 时必须确认用户已经完成身份认证。
- 只支持在建立连接时设置静态请求头的 MCP 客户端，无法按用户切换身份，需要按用户建立连接或改造其会话层。

### 5.8 与标准的关系

- MCP 授权规范（modelcontextprotocol.io）要求远程 HTTP 的授权遵循 OAuth 2.1。
- 平台 JWT 符合 RFC 7519（JWT）和 RFC 8725（JWT 最佳实践）。`aud` 绑定资源 URL，符合 RFC 8707 的精神。
- PAT 不是 OAuth 标准的一部分。个人 agent 使用 PAT 是对规范的有意偏离，用于无法完成交互式登录的客户端。
- UI 登录由登录适配器完成，不属于 MCP 授权。

### 5.9 参考

- MCP 授权规范：https://modelcontextprotocol.io/specification/draft/basic/authorization
- RFC 7519（JWT）、RFC 8725（JWT 最佳实践）、RFC 8707（Resource Indicators）、RFC 9728（Protected Resource Metadata）

---

## 6. 文件视图与路径模型

### 6.1 同一个根，两种视图

文件工具和 execute 看到的根都是租户根。区别在于 execute 额外能看到系统目录和共享目录。

| 路径 | 文件工具 | execute（沙箱内） | 宿主路径 | 权限 |
|---|---|---|---|---|
| `/` 下的用户内容 | 可见，读写 | 可见，读写 | 租户根 | 读写 |
| `/tmp/` | 可见，读写 | 可见，读写 | 租户根的 `tmp/` | 读写，持久化 |
| HOME（如 `/home/fast-sandbox/`） | 可见，读写 | 可见，读写，为 `$HOME` | 租户 HOME（跨项目） | 读写，持久化 |
| `/skills/<own>` | 可见，读写（经写入校验门） | 只读 | 租户根的 `skills/<own>` | 见 7.4 |
| `/skills/<shared>` | 可见，只读 | 只读 | 项目的 `shared_skills/<shared>` | 只读 |
| `/shared/` | 可见，只读 | 只读 | 项目的 `shared/` | 只读 |
| `/usr`、`/bin`、`/lib` 等 | 不可见 | 只读 | 宿主系统目录 | 只读 |
| `/etc`、`/dev`、`/proc` | 不可见 | 受限的只读或虚拟文件系统 | — | — |

系统目录（`usr`、`bin`、`lib` 等）只在 execute 中可见，这是普通 Linux 的样子，属于预期。文件工具和 UI 的所有接口都看不到这些目录，也不能访问它们。

### 6.2 保留名与占位目录

bwrap 建立挂载时，会在目标路径上 `mkdirat` 创建挂载点（`bubblewrap.c` 中的 `mkdirat` 调用）。根目录绑定在租户目录上时，这些挂载点会直接写入宿主的租户目录。因此，租户创建时由宿主预先建立占位目录。

保留名列表：

```
usr  bin  sbin  lib  lib64  etc  dev  proc  shared
```

规则：

- 占位目录由宿主创建，是普通空目录，不是符号链接。宿主的 `/bin` 若是符号链接（如 `usr/bin`），则占位目录仍是真实目录，挂载时绑定其解析后的真实路径（如 `/usr/bin`）。
- 文件工具的 `ls /`、`glob`、`grep` 和 UI 都隐藏保留名。
- 保留名对文件工具和 UI 不存在：读取、stat、列目录、写入、新建、删除都按不存在处理。读取和写入返回 `NOT_FOUND`，创建同名条目返回 `INVALID_NAME`。错误信息不说明保留名的存在。
- execute 内的 `rm`、`mv` 可能删除占位目录。每次 execute 启动前，宿主检查并补建缺失的占位目录。
- `tmp`、`skills` 和 HOME 目录不在保留名中，它们是普通的租户目录，在第 5.6 节所述的租户创建时建立。
- 若租户在旧版本中已经有同名的顶层用户内容（如 `etc/`），挂载时该内容会被遮住。`check` 命令报告此类冲突，不自动删除。

### 6.3 文件工具清单

工具名与参数名与 deepagents filesystem backend 对齐，具体字段以锁定版本的 deepagents 源码为准。

| 工具 | 主要参数 | 说明 |
|---|---|---|
| `ls` | `path` | 列目录，返回名称、类型、大小、修改时间。隐藏保留名。最多返回 5000 项，超出时注明。 |
| `read_file` | `file_path`、`offset`、`limit` | 按行读取文本。二进制文件返回元数据。 |
| `write_file` | `file_path`、`content` | 创建或覆盖文件。父目录不存在时自动创建，`/skills/` 下见第 7.4 节。 |
| `edit_file` | `file_path`、`old_string`、`new_string`、`replace_all` | 字符串替换。`old_string` 不唯一且 `replace_all=false` 时报错。 |
| `glob` | `pattern`、`path` | 在租户根内匹配路径。隐藏保留名。 |
| `grep` | `pattern`、`path`、`glob`、`output_mode` | 搜索文本。Python `re` 实现，在独立子进程中执行，超时即杀掉（10 秒），结果上限 1000 条。 |
| `delete` | `file_path`、`recursive` | 删除文件或目录。受保留名与 skills 规则约束。 |
| `execute` | `command`、`timeout`、`cwd` | 在沙箱内执行命令，见第 8 节。 |
| `upload`、`download` | `source`、`destination` | 在用户本机与沙箱之间传文件或文件夹。返回一条在本机执行的命令，见下。 |

路径参数均相对于租户根，以 `/` 开头。`/foo` 即租户根下的 `foo`。

这些工具与 deepagents 内置文件工具同名。使用本服务的 agent 需关闭 deepagents 的内置工具。

**本机传输**（`upload`、`download`）：服务端读不到用户本机，工具只返回一段 `sh` 命令，由智能体用本机 shell 执行，内容不经过模型。

- 命令向 MCP 地址本身发请求（`POST <public_url>/mcp?transfer=upload|download`），请求头与 MCP 请求相同（`Authorization: Bearer`、`X-Project`），能放行 MCP 且不校验令牌内容的网关也能放行传输。
- 凭据是一次性的传输票据（`fst_` 开头），不是用户的访问令牌：5 分钟内有效、只能用一次、只能做签发时指定的那一个操作（方向、路径、名称都记在服务端，请求改不了）。使用时用原凭据重新认证并重新进入项目，令牌撤销或过期、角色被移除、项目被删除重建都会使其失败。票据只存内存（按哈希），每个租户最多 20 张未使用的，重启即失效。
- `source` 是文件还是文件夹由命令在本机判断（上传），或由服务端判断（下载）。`destination` 是目标目录，名称保持不变。
- 上传只能写个人目录和个人 HOME，需要 `files.write`。三类共享内容对所有 MCP 工具只读，管理员的令牌也一样：智能体出错不能影响其他用户。共享内容在网页或 HTTP 接口上修改。注意这只约束工具，持有管理员访问令牌的程序仍可直接调 HTTP 接口。
- 同名文件覆盖，同名文件夹整体替换。文件夹在本机完整打包后才发送，有读不了的内容则什么都不传。
- 下载能读到的都能下，需要 `files.read`；本机已有同名项时拒绝，解压完成后再移动到位。
- 上限与网页上传下载相同。传输不经过 `/mcp` 的大请求体限制。

`grep` 放在子进程中，是因为病态正则的回溯无法在进程内中断，会卡住整个服务。子进程使用与文件工具相同的路径 jail，并限制内存。UI 与其他请求不受影响。

### 6.4 返回格式

每个工具返回 MCP `TextContent` 或结构化 JSON。错误使用 `isError: true`，正文为机器可读的错误码加人类可读的消息：

```json
{"error": "PATH_ESCAPE", "message": "path resolves outside tenant root"}
```

| 错误码 | 含义 |
|---|---|
| `PATH_ESCAPE` | 路径越出租户根，或包含符号链接。 |
| `NOT_FOUND` | 文件或目录不存在。 |
| `IS_DIRECTORY` / `NOT_DIRECTORY` | 类型不匹配。 |
| `ALREADY_EXISTS` | 目标已存在。 |
| `TOO_LARGE` | 超过读取或写入大小上限。 |
| `EDIT_AMBIGUOUS` | `old_string` 匹配多处且未指定 `replace_all`。 |
| `EDIT_NOT_FOUND` | `old_string` 不存在。 |
| `READ_ONLY` | 写入只读区域（`/shared/`、共享 skill）。 |
| `INVALID_NAME` | 文件名不合法，包括与保留名冲突的顶层名称。错误信息不说明原因。 |
| `SKILL_INVALID` / `SKILL_LAYOUT` | skill 不符合标准。 |
| `SCRIPT_NOT_EXECUTABLE` | 共享 skill 的脚本缺少可执行位。 |
| `QUOTA_EXCEEDED` | 租户存储或并发配额超限。 |
| `EXEC_TIMEOUT` / `EXEC_FAILED` | 沙箱执行超时或启动失败。 |

### 6.5 路径 jail（宿主进程内的文件操作）

文件工具在宿主进程中执行，必须自己防止路径逃逸。

1. 租户根 `R` 是 `realpath` 后的绝对路径，每个请求都重新解析。
2. 对请求的相对路径 `p`，使用 `openat2(R_fd, p, RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)` 打开。通过 ctypes 调用 `SYS_openat2`（Linux ≥ 5.6）。
3. 内核不支持 `openat2`（返回 `ENOSYS`）时，退化为逐分量 `openat(dirfd, name, O_NOFOLLOW | O_DIRECTORY)`，并在每一步检查 `st_dev`、`st_ino`。退化路径需单独测试。
4. **任何路径分量为符号链接都返回 `PATH_ESCAPE`**，包括指向租户根内部的链接。理由：沙箱内 `ln -s /etc/shadow` 指向的是沙箱的 `/etc`，而宿主进程跟随链接会读到宿主的 `/etc/shadow`。两种视角不一致，直接拒绝是唯一安全的办法。`ls` 对符号链接只显示类型，不跟随。
5. 写入使用临时文件（`.fs-tmp-<uuid>`，与目标同目录）加 `renameat2` 原子替换。
6. 同一文件的并发写入通过每文件的 `asyncio.Lock` 串行化。v1 只支持单进程部署。
7. 服务进程自身在租户目录中的操作（建目录、改名、清理）同样逐级解析、拒绝跟随软链，不使用 `os.makedirs` 这类会跟随软链的调用。

路径 jail 需要单独的测试：

- **性质测试（hypothesis）**：生成包含 `..`、`//`、`\0`、长名、Unicode 变体的路径，断言要么成功在租户根内，要么返回 `PATH_ESCAPE` / `NOT_FOUND`，永不越界。
- **对抗测试**：符号链接、硬链接（`st_nlink > 1` 的写入需告警）、保留名。
- **竞态测试**：读取与 execute 中并发替换符号链接。

### 6.6 文件操作在宿主进程（已确认）

v1 文件操作在宿主进程执行。备选方案是每次文件操作也起一个只挂载租户根的 bwrap 辅助进程。这会增加约数毫秒的开销。v1 不采用，但 `fs/ops.py` 的接口要允许替换实现。

---

## 7. 共享目录与 skills

### 7.1 共享只读目录

项目的 `shared/` 映射到该项目每个租户的 `/shared/`，只读。下文用 `<shared_root>`、`<shared_skills_root>` 指所在项目的这两个目录。

只读在四层保证：

1. **操作系统权限**：项目管理员或系统管理员经上传接口写入共享目录（第 20 节），因此服务用户对它可写。
2. **沙箱挂载**：execute 中 `--ro-bind <shared_root> /shared`。
3. **文件层**：路径以 `/shared/` 开头的写操作直接返回 `READ_ONLY`，不进入写入逻辑。
4. **UI**：`/shared/` 下禁止上传、新建、删除。

`shared` 与 `shared_skills` 是项目下的两个独立目录。共享 skill 只出现在 `/skills/`，不出现在 `/shared/`。本节的只读与软链规则两者都适用。

`shared_root` 内禁止符号链接。启动和 `check` 时检查。

### 7.2 skills 的来源与可见性

- **共享 skill**：项目的 `shared_skills/<name>/`，由项目管理员或系统管理员维护。
- **租户 skill**：租户根的 `skills/<name>/`，由租户通过文件工具创建，只在该项目中可见。
- 租户的 `/skills/` 视图是两者的并集。共享 skill 对每个租户都可见且只读。
- 同名时共享优先。租户的同名 skill 被隐藏，但保留在磁盘上，用户可在网页上查看和删除（第 21.7 节）。

execute 中的可见性通过 bwrap 挂载实现。每次 execute 启动前，宿主：

1. 扫描并校验共享 skill，排除不合法的。
2. 对每个有效的共享 skill，在 `<tenant>/skills/` 下确保存在同名空目录，作为挂载点。
3. 生成挂载参数。

挂载顺序：先绑定租户根，再把 `<tenant>/skills/` 只读挂到 `/skills`，最后把每个共享 skill 只读挂到 `/skills/<name>`。

共享 skill 被删除后，其空挂载点按第 10.1 节的占位清理规则删除。

### 7.3 标准 skill 校验规则

依据 agentskills.io 规范：

- `SKILL.md` 必须存在于 skill 根目录，以 YAML frontmatter 开头，正文为 Markdown。
- `name` 必填，最长 64 字符，只允许小写字母、数字和连字符，不能以连字符开头或结尾。`name` 必须与所在目录名一致。这一条来自社区参考实现，实现前需对照官方规范原文。
- `description` 必填，1 到 1024 字符。
- 可选字段：`license`、`compatibility`、`metadata`、`allowed-tools`。
- 出现规范之外的 frontmatter 字段直接拒绝。
- 正文不能为空。超过约 500 行给出警告，不拒绝。

`skills/` 顶层：

- 只允许目录，不允许文件。
- 每个目录名必须是合法的 skill 名。

skill 目录内：

- 顶层只允许 `SKILL.md`、`scripts/`、`references/`、`assets/`（可配置）。
- 不允许符号链接。
- `SKILL.md` 不超过 1 MiB。

### 7.4 写入校验门

文件工具与 UI 对 `/skills/` 下的写操作做以下检查：

- **新建 skill**：写入或上传 `/skills/<name>/SKILL.md` 且 `<name>` 目录不存在时，先校验名称和内容，通过后才创建目录和文件。校验失败不留下空目录。这是创建 skill 目录的唯一方式。
- skill 已存在时，写入或上传其子路径（如 `scripts/run.sh`）自动创建缺失的父目录，仍受目录结构规则约束。
- 自动创建父目录逐级解析，不跟随软链。
- 在 `/skills/<name>/` 下写入任何文件时，若 `SKILL.md` 不存在，返回 `SKILL_INVALID`。必须先写 `SKILL.md`。
- 写入 `SKILL.md` 时，先在内存中计算新内容并校验，通过后再原子替换。
- 在 `/skills/` 顶层创建文件，或在 skill 目录中创建不允许的顶层条目，返回 `SKILL_LAYOUT`。
- 删除 `SKILL.md` 返回 `SKILL_INVALID`。只有删除整个 skill 目录才允许。
- 写入共享 skill 返回 `READ_ONLY`。

**租户根下的 `skills/` 目录本身受保护**：它可以为空，但必须始终是一个真实目录。它是 execute 的挂载源，一旦被删掉并换成软链，下一次挂载可能指向租户根之外。

- 文件工具和 UI 禁止删除 `/skills`，也禁止用文件覆盖它。其下的单个 skill 仍可删除。
- 禁止删除租户根 `/`，否则递归删除会带走 `skills/`。
- 以上判断在路径规范化之后进行，`/skills/`、`//skills`、`/skills/.` 等写法同样拒绝。
- execute 内 `/skills` 是挂载点，无法删除或改名。因此每次 execute 都必须挂载它，目录为空时也一样。
- 启动 execute 前检查 `skills/` 是真实目录，否则拒绝启动。

execute 中租户的 `skills/` 是只读挂载。execute 能用 shell 直接写任意文件，如果允许写入，就能绕过校验。agent 仍可通过 execute 运行 skill 中的脚本，只是不能修改它们。

宿主上直接修改文件不经过校验门，因此共享 skill 由服务校验，不合法的从视图中排除，并记录告警。校验结果按 skill 缓存：增删 skill 和经接口所做的修改立即生效；直接在宿主上改 skill 内部文件，最多 5 秒后生效。`execute` 启动前总是重新检查文件是否变化。

### 7.5 可执行脚本

规则：`skills/<name>/scripts/` 下的所有普通文件必须有可执行位。

- **租户 skill**：服务在写入或创建 `scripts/` 下的文件时自动设置 `0755`。agent 无法通过 `write_file` 控制 mode，由服务代为设置。
- **共享 skill**：共享目录归 root 所有，服务无法 chmod。校验发现缺少可执行位时，该 skill 标记为 `SCRIPT_NOT_EXECUTABLE` 并排除。管理员用 `fast-sandbox skills fix`（需以 root 运行）修复。

环境检查中验证执行权限：

- 承载 `workspace_root` 和 `tenant_home_root` 的文件系统不能带 `noexec`。
- `check-env` 在两个根目录下各放一个探测脚本，在沙箱中真正执行一次，确认成功。

脚本的解释器必须在沙箱内可用。`/usr` 只读绑定，因此 `#!/usr/bin/env python3`、`#!/bin/sh` 可以运行。依赖 `/usr` 以外路径的脚本，由管理员在宿主上安装，并确保 `check-env` 通过。

---

## 8. execute 与沙箱

### 8.1 接口

```json
{
  "command": "python3 -c 'print(1+1)'",
  "timeout": 60,
  "cwd": "/project"
}
```

- `command`：字符串，由沙箱内的 `/bin/sh -c` 执行。与 deepagents 的 execute 语义一致。沙箱本身是安全边界，因此 shell 解析不构成宿主风险。
- `timeout`：秒，默认 60，最大 600。
- `cwd`：沙箱内路径，默认 `/`。
- 返回：`exit_code`、`stdout`、`stderr`、`truncated`、`duration_ms`。stdout、stderr 各自上限 1 MiB，超出截断并标记。

### 8.2 bwrap 挂载与参数

以下为示意，具体以 `bwrap.xml` 为准。`<ws>` 是 `workspace_root`，`<th>` 是 `tenant_home_root`，`<t>` 是租户名。

```
bwrap \                            # 进程启动时加入本次执行的 cgroup，见第 8.4 节
  --unshare-all                    # user、pid、ipc、uts、net、cgroup、mount 全部独立
  --die-with-parent                # 宿主进程死亡时沙箱随之结束
  --new-session                    # 脱离控制终端，防止 TIOCSTI 注入
  --clearenv
  --setenv PATH /usr/local/bin:/usr/bin:/bin
  --setenv HOME <home>                 # 与宿主服务用户的 HOME 路径一致，见第 8.6 节
  --setenv LANG C.UTF-8
  --hostname sandbox
  # 1. 租户根作为沙箱根，必须第一个挂载
  --bind <ws>/<project>/tenants/<t> /
  # 2. 系统目录只读，目标为占位目录，源为真实路径
  --ro-bind /usr /usr
  --ro-bind /usr/bin /bin
  --ro-bind /usr/sbin /sbin
  --ro-bind /usr/lib /lib
  --ro-bind /usr/lib64 /lib64      # 按发行版裁剪，由 check-env 确定
  # 3. /etc 不整体绑定宿主，只放最小文件集
  --tmpfs /etc
  --ro-bind /etc/ld.so.cache /etc/ld.so.cache
  --ro-bind-try /etc/resolv.conf /etc/resolv.conf
  --ro-bind-try /etc/hosts /etc/hosts
  --ro-bind-try /etc/nsswitch.conf /etc/nsswitch.conf
  --ro-bind-try /etc/passwd /etc/passwd
  --ro-bind-try /etc/group /etc/group
  --ro-bind-try /etc/ssl/certs /etc/ssl/certs          # 只挂证书和配置，不含 private/
  --ro-bind-try /etc/pki/tls/certs /etc/pki/tls/certs
  --ro-bind-try /etc/pki/ca-trust /etc/pki/ca-trust
  --ro-bind-try /etc/alternatives /etc/alternatives
  # 4. 设备与进程
  --dev /dev
  --proc /proc
  # 5. 租户 skills 只读，再叠加共享 skill
  --ro-bind <ws>/<project>/tenants/<t>/skills /skills
  --ro-bind <ws>/<project>/shared_skills/<name> /skills/<name>   # 每个有效的共享 skill
  # 6. 共享目录只读
  --ro-bind <ws>/<project>/shared /shared
  # 7. HOME 与共享条目（第 8.6、8.7 节）
  --bind <th>/tenants/<t> <home>
  --ro-bind <th>/shared_home/<entry> <home>/<entry>     # 每个共享条目
  --chdir /
  --cap-drop ALL
  --seccomp <fd>
  -- /bin/sh -c <command>
```

要点：

- **网络**：`network = "allow"`（默认）允许出站访问，但屏蔽宿主回环和云元数据地址，见第 8.9 节。`network = "deny"` 时只用 `--unshare-all`，沙箱内无网络。
- **租户根的 `--bind` 必须第一个**。
- **占位目录必须先存在**。宿主在每次 execute 前检查并补建。
- **系统环境来自宿主**。管理员用发行版包管理器安装所需软件，服务不安装任何包。`required_commands` 列出的命令必须能在沙箱内执行，`check-env` 检查这一点。所有租户共享同一套宿主系统环境。
- **`/etc` 不绑定整个宿主目录**。最小文件集由 `check-env` 列出。
- **`/tmp` 是租户的持久目录**，位于租户根下的 `tmp/`，权限 `1777`。execute 写入的内容会保留，计入配额。
- **不使用 `--bind / /`**。
- **`--uid`/`--gid`**：在 user namespace 内映射为非 root。服务的宿主用户应为专用系统用户，如 `fast-sandbox`。

Python 实现要求：参数以 `list[str]` 形式传给 `subprocess.run`，禁止拼接 shell 字符串。`<ws>`、`<project>`、`<t>` 等路径在拼接前已经过规范化。

### 8.3 seccomp

bwrap 不会替你加载默认 seccomp 过滤器，需要自行提供。策略：

- 默认 `ALLOW`，显式拒绝：`ptrace`、`process_vm_readv`、`process_vm_writev`、`mount`、`umount2`、`pivot_root`、`keyctl`、`add_key`、`request_key`、`bpf`、`perf_event_open`、`userfaultfd`、`kexec_load`、`init_module`、`finit_module`、`delete_module`、`reboot`、`swapon`、`swapoff`。
- 拒绝 `unshare` 和 `setns` 中的 `CLONE_NEWUSER`，防止沙箱内再建 user namespace。也可以使用 bwrap 的 `--disable-userns`，需确认与常用工具兼容。
- 过滤器以 BPF 二进制存放在 `deploy/seccomp/`，启动时加载到 fd，用 `--seccomp <fd>` 传入。生成脚本进入 CI，保证可复现。

### 8.4 资源限制

bwrap 只做命名空间隔离，不做资源限制。服务以普通用户运行，通常无权调用 `systemd-run` 创建系统级 scope，因此使用 cgroup v2 委派：

- systemd 单元设置 `Delegate=yes`，服务自己管理其 cgroup 子树。
- 启动时服务先把自身移入子组 `supervisor/`，再在父组启用 `memory`、`pids`、`cpu` 控制器。cgroup v2 不允许启用了子控制器的组内直接有进程。
- 每次 execute 新建一个子组，写入 `memory.max`、`memory.swap.max=0`、`cpu.max`、`pids.max`（固定 128），bwrap 子进程在 exec 前加入该组。结束后删除子组。
- 超时由宿主计时。超时后向子组的 `cgroup.kill` 写入 `1`（内核 ≥ 5.14），旧内核向 bwrap 发送 `SIGKILL`。
- 需确认 bwrap 的 PID 1 回收行为（参见 `bwrap.xml` 中 `--as-pid-1` 的说明）。若默认行为不回收孤儿进程，则在沙箱内用小型 init（如 `tini`）作为 PID 1。

拿不到可写的 cgroup 时按第 8.10 节降级。

### 8.5 并发与配额

- 每租户 execute 并发上限为 `max_per_tenant`，默认 2。超出时排队，排队超过 10 秒返回 `QUOTA_EXCEEDED`。
- 全局并发上限为 `max_concurrency`，默认 8。
- 文件读取按租户限并发：同时最多 4 个读操作，搜索另限 2 个。文件操作进行中即使请求取消，名额和锁也保留到线程结束。同一租户的目录上传串行，避免占满解压名额。
- skill 目录最多嵌套 128 层。共享 skill 正在被重新检查时，其他请求沿用上一次结果。
- 租户存储上限为 `[limits].storage_mb`，默认 1 GiB。v1 只做扫描检查：文件工具与上传在写入前检查用量，execute 结束后扫描，超限后拒绝后续写入并告警。空文件和目录不占字节，另由 `[limits].max_files` 限制个数（含挂载点目录）。
- 这是弱保证：单次 execute 可以超出上限，甚至写满磁盘并影响所有租户。部署时建议把数据目录放在单独的分区，避免写满系统盘。
- 硬限制（文件系统项目配额，需要一个 root 权限的助手进程）不在 v1 范围内。

---

### 8.6 HOME 目录

- 沙箱内的 `HOME` 与宿主服务用户的 HOME 路径一致，不设配置项。服务启动时从用户数据库读取（`pwd.getpwuid(os.getuid()).pw_dir`），不依赖环境变量 `$HOME`。该路径为 `/`、不是绝对路径，或与 `skills`、`shared`、`tmp` 等系统使用的顶层名称冲突时，拒绝启动。
- bwrap 进程以宿主的当前用户运行（非特权 user namespace 将该 uid 映射为自身），所以沙箱内的 `HOME` 路径与宿主 `$HOME` 相同，工具按 `~` 找到的缓存目录也一致。
- 沙箱内的 `${HOME}` 对应宿主的 `<tenant_home_root>/tenants/<tenant>/`，单独以读写绑定挂载。宿主服务用户自己的 `${HOME}` 不挂进沙箱。该目录权限 `0700`，execute 启动前检查并补建。
- 租户根中只保留 HOME 路径的空目录作为挂载点。
- 同一租户的所有项目共用一个 HOME。一个项目中的命令能读写它，修改在其他项目可见，因此项目之间不是完全隔离的。这是为了让工具的登录缓存不必按项目重建。
- HOME 是独立挂载，沙箱内跨 HOME 边界的 `rename` 返回 `EXDEV`（`mv` 会退化为复制），硬链接失败，HOME 目录本身不能删除或改名。
- 文件工具和 UI 禁止删除 HOME 及其父目录，也禁止用文件覆盖它们。HOME 内部的内容可以删除。
- execute 启动前，服务逐级检查 HOME：缺失则重建；某一级是软链或普通文件时，改名挪开后重建。
- 文件工具和 UI 可见 HOME 目录，包括以 `.` 开头的认证缓存。认证缓存属于敏感数据，由部署方承担这一可见性。
- HOME 路径不得是保留名（见第 6.2 节）。启动时检查，冲突则拒绝启动。
- 同一租户的多个 execute（可能属于不同项目）可能并发写入 HOME 下的缓存文件，工具自身的文件锁负责互斥。

### 8.7 共享 HOME 子目录（只读）

- `<tenant_home_root>/shared_home/` 的一级子目录和文件（下称共享条目），在每次 execute 启动前以只读 bind mount 挂载到沙箱 HOME 下同名的位置。所有项目、所有租户相同。
- 使用 bind mount，不使用软链。软链指向的宿主路径在沙箱内不可见。`shared_home` 中本身是软链的条目跳过。
- 挂载点由服务在租户 HOME 中创建并记录，类型与来源一致（目录或空文件），清理规则见第 10.1 节。条目在每次 execute 启动前重新枚举。

**共享优先**（与共享 skill 规则相同）：

名称在共享目录中存在时用共享内容，只读；不存在时是租户自己的内容，可读写。判断只看第一级名称在共享来源中是否存在，与租户目录的状态无关。

| 操作 | 名称在共享目录中 | 名称不在共享目录中 |
|---|---|---|
| `ls`、读、`glob`、`grep`、下载 | 读共享来源 | 读租户内容 |
| 写、编辑、上传、新建文件夹、删除 | 返回 `READ_ONLY` | 正常执行 |
| execute | 只读挂载 | 租户目录，可读写 |

- 租户原有的同名内容被遮住，但保留在磁盘上。撤掉共享后恢复可见。用户可在网页上查看和删除被遮住的内容（第 21.7 节）。
- 被共享的工具，租户不能使用自己的账号，也无法刷新 token，过期后由管理员更新。没有共享的工具不受影响。
- execute 启动前，若租户的同名路径是软链，或类型与共享条目不同，服务把它改名挪开，否则 bwrap 会启动失败。判断使用不跟随软链的 `lstat`。

**限制**：

- 只读挂载下工具无法刷新共享 token，过期后由管理员更新。
- 所有租户都能读取并复制共享凭据。部署文档必须列出每个共享目录及其用途。

### 8.8 完整挂载表

**用到的配置项**：

```toml
[tenancy]
workspace_root   = "/var/lib/fast-sandbox/workspace"
tenant_home_root = "/var/lib/fast-sandbox/home"

[sandbox]
network = "allow"
```

宿主目录见第 21.2 节。下表中 `<ws>` 为 `workspace_root`，`<th>` 为 `tenant_home_root`，项目为 `demo`，租户为 `alice`。

**挂载表**（按执行顺序）：

| # | 来源 | 宿主路径（源） | 沙箱路径 | bwrap 方式 | execute | 文件工具 / UI |
|---|---|---|---|---|---|---|
| 1 | 租户根 | `<ws>/demo/tenants/alice` | `/` | `--bind` | 读写 | 读写 |
| 2 | — | `/usr` | `/usr` | `--ro-bind` | 只读 | 不可见 |
| 3 | — | `/usr/bin`、`/usr/sbin`、`/usr/lib`、`/usr/lib64` | `/bin`、`/sbin`、`/lib`、`/lib64` | `--ro-bind` | 只读 | 不可见 |
| 4 | — | 空 tmpfs | `/etc` | `--tmpfs` | 临时 | 不可见 |
| 5 | — | `/etc` 下的 `ld.so.cache`、`resolv.conf`、`hosts`、`nsswitch.conf`、`passwd`、`group`、`alternatives`、`ca-certificates`，以及 `ssl` 和 `pki` 下的证书与 `openssl.cnf`（不含私钥目录） | 同路径 | `--ro-bind`、`--ro-bind-try` | 只读 | 不可见 |
| 6 | — | 内核 | `/dev`、`/proc` | `--dev`、`--proc` | 虚拟 | 不可见 |
| 7 | 租户根 | `<ws>/demo/tenants/alice/skills` | `/skills` | `--ro-bind` | 只读 | 读写（写入校验门） |
| 8 | 项目共享 skill | `<ws>/demo/shared_skills/pdf-tools` | `/skills/pdf-tools` | `--ro-bind` | 只读 | 只读 |
| 9 | 项目共享目录 | `<ws>/demo/shared` | `/shared` | `--ro-bind` | 只读 | 只读 |
| 10 | 租户 HOME | `<th>/tenants/alice` | `/home/fast-sandbox` | `--bind` | 读写 | 读写，目录本身不可删 |
| 11 | 共享 HOME | `<th>/shared_home/.mytool` | `/home/fast-sandbox/.mytool` | `--ro-bind` | 只读 | 只读 |
| 12 | 共享 HOME | `<th>/shared_home/.npmrc` | `/home/fast-sandbox/.npmrc` | `--ro-bind` | 只读 | 只读 |

- `/tmp` 随 #1 挂载，读写并持久化。
- `sandbox.network`：`allow` 时经 `pasta` 启动并加 `--share-net`，`resolv.conf` 换成生成的文件（第 8.9 节）；`deny` 时两者都不做。
- #8 按每个有效的共享 skill 重复。同名时共享 skill 优先。
- #11、#12 按每个共享条目重复。同名时共享内容优先。
- 全程不使用软链。

**沙箱内看到的结果**：

```
/                          读写
├── skills/                只读
│   ├── my-skill/          只读（租户）
│   └── pdf-tools/         只读（共享）
├── shared/                只读
├── home/fast-sandbox/     读写
│   ├── .mytool/           只读（共享）
│   └── .npmrc             只读（共享）
├── tmp/                   读写
└── usr/ bin/ lib/ etc/    只读或临时
```

### 8.9 网络隔离

`network = "allow"` 时的启动顺序：

```
pasta --config-net --ipv4-only --no-map-gw --quiet \
      -t none -u none -T none -U none --dns-forward 192.0.2.53 -- \
  <setup>   # 在新的网络命名空间里添加黑洞规则（ip rule），然后 exec bwrap
    bwrap --unshare-all --share-net --unshare-user --uid <uid> --gid <gid> ...
```

- `pasta`（`passt` 软件包）以普通用户创建独立的网络命名空间并提供出站连接。沙箱不共享宿主网络命名空间。
- 宿主回环：沙箱的 `127.0.0.1` 是它自己的回环。`--no-map-gw` 关闭网关地址到宿主的映射，`-t/-u/-T/-U none` 关闭端口转发。
- 黑洞规则：`169.254.0.0/16`（云元数据）、`100.100.100.200/32`，以及启动时枚举到的宿主全部 IPv4 地址。规则添加失败则拒绝执行。用 `ip rule` 而不是黑洞路由：`pasta` 会复制宿主的路由，宿主上更具体的路由（例如经网关到 `169.254.169.254/32`）会优先于黑洞路由，规则则在任何路由之前匹配。
- 沙箱运行在更内层的 user namespace 且丢弃全部 capability，不能修改这些规则。
- DNS：沙箱的 `/etc/resolv.conf` 由服务生成，指向 `192.0.2.53`，由 `pasta` 转发给宿主解析器。宿主使用 `127.0.0.53` 之类的回环解析器时同样可用。
- v1 只支持 IPv4。
- 沙箱仍可访问内网的其他主机。部署机器的 IP 不应出现在任何内网服务的免认证名单中。

### 8.10 运行环境适配

服务启动时用实际执行的方式探测每项能力（例如真正启动一次 bwrap），不按内核版本、发行版或是否在容器里做判断。每项能力单独选实现：

| 能力 | 首选 | 备选 | 降级项（需显式接受） | 都不可用 |
|---|---|---|---|---|
| 命名空间 | 非特权 user namespace | 有 `CAP_SYS_ADMIN` 时由 bwrap 直接创建 | — | `execute` 不可用 |
| `/proc` | 挂载新的 `/proc` | — | `proc`：只读绑定现有 `/proc` | 启动失败 |
| 网络（`network = "allow"`） | `pasta`（第 8.9 节） | — | `network`：与宿主或容器共享网络 | 启动失败，可改用 `deny` |
| 资源限制 | cgroup v2 子组 | cgroup v1 可写的 memory、pids、cpu 子组 | `limits`：`prlimit` | 启动失败 |
| 路径解析 | `openat2` | 逐级 `openat` 加 `O_NOFOLLOW`（第 6.5 节） | — | — |

`network = "deny"` 不需要 `pasta`，不算降级。

**例外**：建不了用户命名空间、又挂不了新的 `/proc` 时，`execute` 不可用，`allow_degraded` 里写了 `proc` 也一样。此时命令与沙箱外的进程（包括 bwrap 自身的监控进程）是同一用户、同一用户命名空间，经宿主 `/proc/<pid>/root` 可以访问沙箱外的文件系统，读写所有租户的内容。文件工具不受影响。

**降级配置**：`[sandbox] allow_degraded`，可选值 `"proc"`、`"network"`、`"limits"`。

- 默认为空。缺少首选和备选能力、且对应降级项未列出时，启动失败，错误信息列出缺少的能力和解决办法。
- 降级项只在探测失败时生效。能力可用时总是使用首选实现。
- 启动日志和 `check-env` 列出每项能力实际使用的实现。

**各降级项的代价**：

| 降级项 | 代价 |
|---|---|
| `proc` | 仅在能创建用户命名空间时可用。租户能看到其他进程、其命令行参数和打开的文件描述符编号，包括其他租户的命令。环境变量、内存、文件内容和路径读不到（已在内核 4.19 的容器中验证） |
| `network` | 沙箱能访问本机端口和云元数据地址 |
| `limits` | 只限制单个进程，一组进程合起来可以占满整机或整个容器。`RLIMIT_NPROC` 按用户计数且对 root 无效，以 root 运行时进程数完全不受限 |

**运行用户**：建议用普通用户运行服务。以 root 运行时同样支持，差别如下：

- 能创建用户命名空间时使用 `--unshare-user`，沙箱内映射为非 0 的 uid；不能时（例如受限的容器）回退到特权方式，命令以去掉全部 capability 的 uid 0 运行；这种方式要求能挂载新的 `/proc`。
- `pasta` 用 `--runas` 保持当前身份。
- 共享目录的只读只靠挂载和文件层保证，文件权限不再起作用。
- 启动时记录告警。

**发行版差异**：系统目录按实际存在的路径绑定，`/etc` 下的文件缺失时跳过。依赖的外部程序为 `bwrap`，以及按需的 `pasta` 和 `ip`。

**容器部署**：要获得全部能力，启动容器时需要解除 `/proc` 遮蔽（Docker 为 `--security-opt systempaths=unconfined`）并提供 `/dev/net/tun`。部分环境的默认 seccomp 和 AppArmor 策略还会阻止创建命名空间，按 `check-env` 的提示放开。不使用 `--privileged`。无法修改启动参数时用 `allow_degraded`，并用容器自身的内存和进程数上限约束整体资源。

**代码结构**：`adapters/sandbox/` 中每项能力一个接口、多个实现，组合根按探测结果装配。业务层不感知差异。

## 9. MCP 接口

### 9.1 传输与端点

| 端点 | 方法 | 用途 |
|---|---|---|
| `/mcp` | POST、GET、DELETE | MCP Streamable HTTP。请求头 `X-Project` 指定项目（第 21.6 节）。带 `transfer` 查询参数的 POST 是文件传输。 |
| `/healthz` | GET | 存活检查，无认证。 |
| `/home` | GET | 浏览器 UI 静态页。 |
| `/api/v1/...` | GET、POST | UI 使用的 JSON 接口，见第 11 节。 |

会话采用无状态模式。每个请求独立携带 token，不使用 `Mcp-Session-Id` 绑定身份。

### 9.2 工具注册与注解

工具名称与 deepagents 一致。MCP 注解：

- `readOnlyHint`：`ls`、`read_file`、`glob`、`grep` 为 true。
- `destructiveHint`：`write_file`、`edit_file`、`delete`、`execute` 为 true。
- `openWorldHint`：网络开启时的 `execute` 为 true。

注解只是提示。安全依据是第 5.4 节的 scope 检查，在每个工具入口强制执行。

### 9.3 错误分层

- 认证失败：HTTP 401 与 `WWW-Authenticate: Bearer`。配置了 `auth.platform_issuer` 时，提供 RFC 9728 元数据（`/.well-known/oauth-protected-resource/mcp`），401 带 `resource_metadata`；否则只返回 `Bearer`。
- scope 不足：HTTP 403。
- 工具执行错误：HTTP 200 加 `isError: true`。协议层错误使用 JSON-RPC error。

---

## 10. 配置

完整示例：

```toml
# /etc/fast-sandbox/config.toml

[server]
listen = "127.0.0.1:8443"                     # 通常由反向代理终止 TLS
public_url = "https://sandbox.example.com"    # 资源元数据与 audience 的来源

[auth]
platform_issuer = "agent-platform"                                # 平台 JWT 的 iss，必须一致
platform_jwks = "https://agent-platform.example.com/.well-known/jwks.json"   # 平台签名公钥
# platform_user_claim = "sub"                 # 用户身份所在的 claim，可为列表，如 ["sender_sub", "sub"]
# platform_max_lifetime = 300                 # 秒，令牌有效期上限
# platform_default_scopes = []                # 令牌没有 scope claim 时使用的权限
# platform_actor_claim = "act"                # 审计中调用方 agent 所在的 claim
# pat_allow_never = false                     # 是否允许创建永不过期的访问令牌
user_claim = "preferred_username"                            # 登录结果中作为 username 的字段
admins = []                                                  # 系统管理员：管理所有项目和全部共享内容，含共享 HOME

[tenancy]
workspace_root = "/var/lib/fast-sandbox/workspace"   # 各项目：租户根、共享目录、共享 skill
tenant_home_root = "/var/lib/fast-sandbox/home"      # 租户 HOME 和共享 HOME

[sandbox]
network = "allow"                   # allow（默认，屏蔽宿主回环和云元数据）| deny
timeout = 60                        # 默认秒数，上限固定为 600
memory = "512M"
cpu = "100%"
max_concurrency = 8                 # 全局并发上限
max_per_tenant = 2                  # 每租户并发上限，跨项目合计
required_commands = ["sh", "python3"]   # 沙箱内必须可执行，check-env 检查
allow_degraded = []                 # 可接受的降级："proc"、"network"、"limits"，见第 8.10 节

[limits]
read_mb = 10
upload_mb = 100
storage_mb = 1024                   # 每个租户在每个项目中的存储上限
home_mb = 1024                      # 每个租户 HOME 的存储上限
projects_per_user = 10              # 每个系统管理员最多创建的项目数
max_files = 200000                  # 每个租户每个项目、以及每个 HOME 的文件和目录数上限
shared_mb = 1024                    # 每个项目的共享目录与共享 skill 合计上限

[ui]
enabled = true
login = "oidc"                                             # oidc | proxy-jwt | 插件名
oidc_issuer = "https://idp.example.com/realms/agents"
oidc_client_id = "fast-sandbox-ui"
oidc_client_secret_file = "/etc/fast-sandbox/oidc_secret"
# login = "proxy-jwt" 时改用：
# proxy_header = "X-Auth-Token"
# proxy_public_key = "/etc/fast-sandbox/proxy_pubkey.pem"

[database]
url = "sqlite:////var/lib/fast-sandbox/db/fast-sandbox.db"   # 连接串，决定使用哪个后端

[audit]
path = "/var/log/fast-sandbox/audit.jsonl"
max_mb = 100                        # 单个文件上限，超过后轮转
keep = 10                           # 保留的旧文件数，更早的删除
```

配置校验：

- pydantic 校验，未知字段报错。
- 沙箱所需的 seccomp 过滤器和 `resolv.conf` 放在临时目录，退出时删除；运行中被系统清理时在下次命令前重新生成。
- `workspace_root`、`tenant_home_root` 为绝对路径且互不嵌套。启动时检查两者对服务用户可写。
- bubblewrap 从 PATH 查找，启动时执行 `bwrap --version`，失败则拒绝启动。
- `check-env` 检查：`openat2` 可用性、非特权 user namespace、两个目录的 `noexec` 状态、沙箱内探测脚本可执行、保留名与现有内容的冲突。

---

### 10.1 数据库

**配置**：只有 `[database] url` 一项。URL 的协议部分决定后端，v1 只支持 `sqlite`，其他协议启动时报错。以后增加后端时配置结构不变。含密码的连接串从环境变量 `FAST_SANDBOX_DATABASE_URL` 读取，覆盖配置文件。

**分层**：`ports/` 定义仓储接口，业务层只依赖接口。`adapters/storage/` 用 SQLAlchemy Core（异步，SQLite 驱动为 aiosqlite）实现，启动时按表结构建立缺少的表，不做结构迁移。接口中不出现某个数据库特有的语法。

**存储内容**：

| 表 | 主要字段 | 用途 |
|---|---|---|
| `mount_placeholders` | `tenant`、`project`（HOME 下的占位为空串）、`path`、`kind`（dir/file）、`created_at` | 清理服务创建的挂载占位 |
| `projects` | `name`、`auto_join`、`created_by`、`created_at` | 项目 |
| `project_members` | `project`、`username`、`role`（`admin`/`member`）、`created_at` | 项目角色 |
| `access_tokens` | `id`、`username`、`name`、`hash`、`scopes`、`expires_at`、`revoked_at`、`last_used_at` | PAT，只存哈希 |
| `ui_sessions` | `id_hash`、`username`、`csrf_token`、`expires_at` | UI 会话 |

审计日志仍写 JSONL 文件，不入库。

数据库文件位于 `workspace_root`、`tenant_home_root` 之外，权限 `0600`，不挂载进任何沙箱。

**占位清理**（共享 skill 与共享 home 相同）：

1. 占位由服务在 execute 前创建，不交给 bwrap。只有本次确实由服务新建的才写入 `mount_placeholders`，租户原本就有的目录或文件不记录。
2. 先写记录，再创建占位，避免进程中断后出现无记录的占位。
3. execute 启动前，如果该租户没有运行中的沙箱，检查它的记录：名称已不在共享目录中，且占位仍是空目录或空文件，则删除占位和记录。占位已有内容时只删记录。
4. 清理与沙箱启动在同一把租户锁内执行。删除时不跟随软链。
5. 共享条目在文件和目录之间改变类型时，先删掉服务自己建的空占位，再建新的，不按第 8.7 节改名挪开。

服务依赖的目录（租户根、保留名占位、`/tmp`、HOME 等）若被命令 `chmod` 掉了属主权限，下次访问时自动加回。

---

## 11. UI

### 11.1 功能

- **浏览**：左侧目录树，懒加载；右侧文件列表和面包屑。隐藏保留名。`shared/` 与 `skills/` 带来源标记。
- **查看**：文本文件以纯文本显示，带行号，默认最多 `[limits].read_mb`（10 MiB）。图片以 `<img>` 显示，仅限白名单格式。其他类型显示元数据。
- **下载**：文件直接下载，文件夹打包为 zip（见 11.4）。
- **上传**：选择文件上传到当前目录（见 11.4）。
- **新建文件夹**：在当前目录新建。
- **删除**：文件或文件夹，二次确认（见 11.7）。
- **访问令牌**：单独页面，列出自己的 PAT（名称、scope、创建、到期、最后使用时间），支持创建和撤销。明文只在创建成功时显示一次。
- 符号链接显示为链接图标，不跟随（与第 6.5 节一致）。
- 只读区域（`/shared/`、共享 skill）隐藏上传和新建按钮，后端同样拒绝。

### 11.2 接口

接口清单见第 21.8 节和 `docs/API.md`。

PAT 管理接口只接受 UI 会话，Bearer 凭据一律拒绝。只能操作自己的 PAT，他人的 ID 返回 404。创建响应带 `Cache-Control: no-store`。创建和撤销写审计日志。

网页会话的写请求必须携带 CSRF token（请求头 `X-CSRF-Token`）并通过 `Origin` 检查。

### 11.3 认证与会话

- 登录由 `[ui] login` 指定的适配器完成（见第 5.1.1 节）。各适配器产生同一种会话。
- 登录后设置 `HttpOnly`、`Secure`、`SameSite=Strict` 的会话 cookie，值为服务端会话 ID。token 不放进浏览器。
- 会话与租户绑定。切换租户需要重新登录；切换项目不需要。
- CSRF token 在登录后生成，绑定会话，每个 POST 校验。`SameSite=Strict` 作为纵深防御，不替代 CSRF token。

### 11.4 上传与下载

上传：

- 大小上限 `[limits].upload_mb`（默认 100 MiB）。反向代理的请求体上限必须与之一致。
- 单文件上传带 `scope` 参数（默认 `personal`）。`shared` 时写入共享内容：权限与上传文件夹相同（第 20.4 节），skill 规则与个人文件相同，计入项目共享配额。网页在可写共享内容的目录显示同一个勾选框，上传文件和文件夹都按它处理，传共享内容前弹窗确认。
- 边接收边写入租户根内的临时文件 `.fs-tmp-<uuid>`，同一文件系统内以便原子替换。写入过程中实时计入配额，超限中止并删除临时文件。
- 网页和 MCP 的所有上传（单文件和文件夹）：60 秒收不到数据即放弃；开始 60 秒后平均速度不得低于 16 KiB/s。同时处理的上传每用户 4 个、全局 32 个，超出的排队最多 60 秒。
- `.fs-tmp-*` 是系统内部文件，文件工具的 `ls`、`glob` 和 UI 列表都不显示。`/tmp` 不受影响，仍完全可见可写。
- 不覆盖：目标已存在返回 409。`overwrite=true` 时才替换。无覆盖的提交使用 `renameat2(RENAME_NOREPLACE)`。
- 文件名经 NFC 归一化，禁止 `/`、`\0`、`.`、`..`，长度不超过 255 字节。
- 目标路径经第 6.5 节的 jail，目标目录上的符号链接一律拒绝。
- 不信任 Content-Type，只按字节存储。
- 写入 `/shared/` 返回 403。保留名按不存在处理（见第 6.2 节）。
- `/skills/` 下经过 7.4 的写入校验门。
- 上传目标的父目录不存在时自动创建，规则与 `write_file` 相同。
- `scripts/` 下的上传文件自动设置可执行位。

下载：

- 默认 `Content-Disposition: attachment`，文件名 RFC 5987 编码，支持中文。
- `X-Content-Type-Options: nosniff`。
- 流式输出。`Range` 支持可后做。
- 路径是文件夹时返回 zip，顶层为该文件夹（根目录以项目名命名），内容与用户在界面上看到的一致。不含符号链接和特殊文件。限制：文件解压前合计 `[limits].upload_mb`，条目 10,000 个，全局同时打包 2 个，每个用户同时最多 2 个未传完的压缩包。有读不了的目录时整体拒绝。打包期间目录可能被替换：打包前后都存在却没打进去的条目会触发重新打包一次，仍缺则返回 `CONFLICT`；期间新增或删除的条目不算。超过 8 MiB 的压缩包暂存临时目录，传完或客户端断开后删除。
- 网页用 `fetch` 取回压缩包再保存，出错时在页面上提示。压缩包会整个进浏览器内存，上限由上面的大小限制决定。

新建文件夹：

- 父目录必须存在，`parents=true` 时递归创建。
- 保留名禁止创建。`/shared/`、共享 skill 和共享 HOME 下只有带 `scope=shared` 且有相应权限时可以创建（权限与上传相同，第 20.4 节），skill 内的目录规则与个人 skill 相同。
- `/skills/` 下不允许直接创建 skill 目录，必须先写入 `SKILL.md`。skill 内的子目录也必须在 `SKILL.md` 存在后才能创建。

### 11.5 安全头

- `Content-Security-Policy: default-src 'self'; img-src 'self' data:; frame-ancestors 'none'`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: no-referrer`
- 文本内容用 `textContent` 渲染，不用 `innerHTML`。
- v1 不渲染 Markdown，统一以纯文本显示。

### 11.6 前端实现与视觉风格

结构：单个 `index.html`，一个 JS 文件，一个 CSS 文件。无构建步骤，无 npm 依赖，无第三方 CDN，资源由服务端提供。

视觉风格沿用 OpenViking 前端（`frontend/packages/react/src/theme.css`）的设计基线。只复制风格，不复制内容，也不引入 `@openviking/react` 包。

- **色值**：把基线中的颜色变量原样抄入本项目的 CSS，变量名保持 `--ov-ui-color-*` 与 `--ov-ui-*-default` 的形式。主要取值：主色 `#5252ff`，正文 `#0b0b0f`，次级文字 `#3f3f51`，弱化文字 `#6e718c`，边框 `#f0f2fa`、`#e1e4f2`、`#d7daea`，底色 `#ffffff`、`#fbfbfc`、`#f7f8fd`、`#f1f2f9`，错误 `#c43838`，危险 `#e31b54`，成功 `#1f9d55`。
- **几何**：圆角 4px（列表行）、6px（按钮与输入框）、8px（卡片与浮层）。列表行高 32px。
- **字号**：正文 13px，辅助文字 12px，标题 18px 加粗。字体继承系统字体栈。
- **类名**：`ov-` 前缀加 BEM，例如 `.ov-file-tree__row`。
- **主题**：暗色只认 `<html>` 上的 `.dark` 类，不读 `prefers-color-scheme`。v1 可只实现浅色，但变量结构保留暗色覆盖位。
- **禁止**：在组件样式中写字面色值以外的临时颜色。新颜色先加入基线变量。

### 11.8 文本编辑

- 预览非只读的文本文件时显示“编辑”按钮。大小上限为 `[limits].read_mb`，与 `read_file`、`edit_file` 一致。图片和二进制不可编辑。共享内容只有能上传它的人可以编辑（项目管理员：`/shared` 和共享 skill；系统管理员：另加共享 HOME），保存时带 `scope=shared`，网页先弹窗确认。版本检查与写入在共享内容锁内；`SKILL.md` 照常校验，计入项目共享配额。MCP 工具和 `execute` 对共享内容保持只读。
- 接口为 `GET` 与 `PUT /api/v1/content`。读取返回文件原文和版本（内容的 SHA-256），保存时带回版本，文件已被修改或删除则返回 409，不写入。
- 版本检查与写入在同一租户锁内，覆盖 MCP 工具和网页的并发修改；运行中的沙箱命令直接写磁盘，不在锁内。
- 保存走普通写入路径：`SKILL.md` 照常校验，脚本的可执行位保留。
- 网页保留原文件的换行符。混用两种换行符时提示后统一为 LF。

### 11.7 已确认的 UI 决定

- **删除**：支持。删除文件或文件夹，文件夹递归删除，前端弹出二次确认。接口为 `POST /api/v1/delete`，scope 为 `files.write`。`/shared/`、共享 skill 和保留名下禁止删除。
- **重命名、移动**：v1 不做，后续版本再加。
- **目录打包 zip 下载**：支持，复用下载接口（见 11.4）。
- **上传上限**：100 MiB，可通过 `[limits].upload_mb` 配置。

---

## 12. 可观测性与审计

审计日志为 JSON Lines，只追加，权限 `0640`。服务按大小轮转：超过 `max_mb` 后改名为 `audit.jsonl.1`，保留 `keep` 个旧文件，更早的删除。需要按时间长期保存时，由外部日志采集系统处理。

```json
{
  "ts": "2026-12-25T11:24:00+08:00",
  "request_id": "…",
  "sub": "user-123",
  "tenant": "alice",
  "project": "demo",
  "channel": "mcp",
  "tool": "execute",
  "args": {"command": "…", "cwd": "/"},
  "outcome": "ok",
  "exit_code": 0,
  "duration_ms": 412,
  "error": null
}
```

- 文件工具和 UI 记录路径，不记录文件内容。上传、下载、写入记录大小和 SHA-256。
- `execute` 记录完整命令。内置脱敏规则对 `--password`、`token=`、`Authorization:` 等做脱敏。
- 每个参数超过 4096 字符时截断，只记长度和 SHA-256；列表和字典最多记 100 项。脱敏用线性时间的匹配，避免大参数卡住服务。
- 日志中不记录 token、Authorization 头、cookie 值。

指标（Prometheus，仅本地监听）：

- `fs_ops_total{tool,outcome}`
- `execute_duration_seconds`（histogram）
- `execute_inflight{tenant}`
- `auth_failures_total{reason}`

---

## 13. 错误与失败模式

| 场景 | 行为 |
|---|---|
| JWKS 获取失败 | 使用缓存的 key；缓存过期且无法获取时返回 401，记录告警。 |
| 未知 `kid` 或 JWKS 过期 | 同一时间只发起一次拉取，成功或失败后 10 秒内不再拉取；被删除的公钥在缓存过期（300 秒）后失效。 |
| 请求体超限 | 按实际收到的字节计数，不信任 `Content-Length`；JSON 接口上限 64 KiB；先检查 scope 再读内容。 |
| 大请求体（`/mcp`） | 认证后才读取。超过 1 MiB 的请求只允许 `write_file` 和 `edit_file`。每租户同时最多 2 个，超过部分须在 60 秒内收完，接收期间写临时文件；收完整后才占全局名额（最多 4 个）。任一名额排队超过 10 秒返回 `QUOTA_EXCEEDED`，响应发完才释放。一个请求最多 10 万个 JSON 值。 |
| MCP 客户端在命令执行中断开 | 0.5 秒内发现并取消命令，进程结束后才释放并发名额。 |
| 租户目录不可读 | `grep`、`glob` 跳过并标记结果不完整；配额无法统计，写入返回 `QUOTA_EXCEEDED`，可删除该目录（删除时补属主权限）。 |
| `SKILL.md` 无法解析 | 只有该 skill 无效，不影响其他文件操作。 |
| 上传的 zip 中央目录超过 2 MiB | 解析前拒绝，返回 `TOO_LARGE`。 |
| bwrap 启动失败 | `EXEC_FAILED`，附 bwrap stderr 前 4 KiB。 |
| 上传停住或过慢 | 60 秒收不到数据，或开始 60 秒后平均低于 16 KiB/s 即放弃。同时接收和保存的上传每用户 4 个、全局 32 个，超出的排队最多 60 秒，仍没有名额返回 `QUOTA_EXCEEDED`。网页和 MCP 传输适用。 |
| `grep` 遇到超过 `read_mb` 的文件 | 不搜索，结果标记截断；直接指定该文件时返回 `TOO_LARGE`。 |
| 删除时目录里仍有写入 | 目录改名为 `.fs-tmp-<uuid>` 移出视图，删除照常成功；残留在该用户下次修改文件前重试清理。 |
| 读取套接字、管道等特殊文件 | 返回 `INVALID_ARGUMENT`。 |
| 宿主进程被杀 | `--die-with-parent` 结束沙箱。启动时清理残留的 `.fs-tmp-*`。启动时对数据目录加文件锁（`<tenant_home_root>/.lock`），锁被占用说明另一个进程在用这些目录（例如服务运行时执行 `check-env`），此时不清理。 |
| 占位目录被 execute 删除 | 下次 execute 前补建。 |
| 磁盘满 | 返回 `QUOTA_EXCEEDED` 或底层错误，不吞掉错误。 |
| 租户根内出现符号链接 | 文件工具返回 `PATH_ESCAPE`，不崩溃。 |
| execute 输出超大 | 截断，标记 `truncated: true`。 |

---

## 14. 测试策略

1. **单元测试**：配置校验、租户名规则、JWT 校验（固定密钥生成测试 token）、bwrap 参数构造（断言参数列表，不执行）、skill frontmatter 校验、保留名判断。
2. **路径 jail 测试**：性质测试与对抗样例（见第 6.5 节）。CI 必过门槛。
3. **集成测试（需要 Linux 与 bwrap，标记 `linux`）**：
   - 沙箱内无法读取宿主 `/etc/shadow`、`/home`。
   - `network = "deny"` 时无网络；`allow` 时可解析域名并出站，但访问不到宿主回环、宿主地址、网关映射和 `169.254.169.254`。
   - 无法 `mount`、`ptrace`。
   - 沙箱内写入只落在租户根内。
   - `/shared` 只读。
   - 共享 skill 可见且脚本可执行。
   - 超时后进程被完全回收。
4. **逃逸回归测试**：已知样例（符号链接、`/proc/self/root`、`/proc/*/root`），发布前运行。
5. **MCP 端到端测试**：官方客户端连接本地服务，覆盖全部工具与认证失败。
6. **UI 测试**：POST 无 CSRF token 返回 403；`/shared/` 上传返回 403；上传冲突返回 409；符号链接不跟随；CSP 生效。
7. **Skill 测试**：合法与非法 skill 样例；经 `write_file` 和上传从零新建 skill；非法 `SKILL.md` 不留下空目录；`SKILL.md` 原子替换；脚本可执行位；删除或覆盖 `/skills`、删除 `/` 的各种路径写法均被拒绝；execute 内无法删除或改名 `/skills`（需在 Linux 上验证）。
8. **共享内容测试**（共享 HOME 与共享 skill 共用一套用例）：名称在共享目录中时，全部写操作返回 `READ_ONLY`，读取得到共享内容；租户原有同名内容被遮住且不丢失，撤掉共享后恢复；租户同名路径为软链或类型不同时 execute 仍能启动。

CI：GitHub Actions，`ubuntu-latest` 运行全部测试，另用默认参数和放开参数的容器各跑一遍能力探测与降级路径。显式安装 bubblewrap。macOS 上只跑单元测试，用 `pytest -m "not linux"` 跳过集成测试。

---

## 15. 部署

### 15.1 系统要求

不设内核版本下限，以 `check-env` 的探测结果为准（第 8.10 节）。获得全部能力需要：

- 非特权 user namespace，或具备 `CAP_SYS_ADMIN`。
- 能挂载新的 `/proc`。
- bubblewrap。`network = "allow"` 时还需要 `pasta`（`passt` 软件包）、`ip`（`iproute2`）和 `/dev/net/tun`。
- cgroup v2 委派，或可写的 cgroup v1 子组。
- Ubuntu 23.10 起默认 AppArmor 限制非特权 user namespace。需为 `bwrap` 添加 AppArmor profile，或设置 `kernel.apparmor_restrict_unprivileged_userns=0`。推荐前者。

### 前置认证代理

服务前面如果有做登录跳转的认证代理或 SSO 网关，按路径分别处理：

| 路径 | 代理 | 认证方 |
|---|---|---|
| `/mcp` | 放行，不做登录跳转 | 本服务校验 PAT 或平台 JWT |
| `/healthz` | 放行 | 无 |
| `/home`、`/api/v1/*` | 保持登录 | 代理登录，本服务通过登录适配器校验 |

- MCP 客户端没有浏览器登录态。`/mcp` 不放行时，代理会返回 302 到登录页。
- 按上述两个路径精确放行，不用通配规则连带放开 `/api/v1`。
- 代理必须原样转发 `Authorization` 和 `X-Project` 请求头。部署后用一个有效的 PAT 完成一次工具调用来确认。
- 放行的路径仍由 TLS 保护。`/mcp` 上缺少或无效的凭据一律返回 401。

### 15.2 systemd 单元

```ini
[Unit]
Description=fast-sandbox MCP server
After=network-online.target

[Service]
User=fast-sandbox
Group=fast-sandbox
ExecStart=/opt/fast-sandbox/venv/bin/fast-sandbox serve --config /etc/fast-sandbox/config.toml
Restart=on-failure
Delegate=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/fast-sandbox/workspace /var/lib/fast-sandbox/db /var/log/fast-sandbox
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

注意：服务使用 `ProtectSystem=strict`，bwrap 需要创建新的 user namespace。`NoNewPrivileges=yes` 对 bwrap 通常无影响，但需实测。

### 15.3 发布

- 产物：wheel（由 `uv build` 生成）与容器镜像。容器内跑 bwrap 需要放宽 seccomp，安全性下降，需在文档中说明。
- 语义化版本。安全修复发布补丁版本，并在 `SECURITY.md` 中说明。

---

## 16. 开源工程化

### 16.1 仓库结构

```
fast-sandbox/
├── pyproject.toml            # uv 管理
├── uv.lock
├── .python-version
├── README.md
├── LICENSE                   # Apache-2.0
├── NOTICE                    # 列出运行时依赖 bubblewrap（LGPL-2.0-or-later）
├── CONTRIBUTING.md
├── SECURITY.md
├── CODE_OF_CONDUCT.md
├── CHANGELOG.md
├── docs/
│   ├── DESIGN.md
│   ├── DEPLOYMENT.md
│   └── THREAT_MODEL.md
├── deploy/
│   ├── systemd/fast-sandbox.service
│   ├── seccomp/              # 过滤器源与生成脚本
│   └── apparmor/
├── scripts/
│   └── verify_sandbox.py     # 在 Linux 上验证挂载与资源限制行为
├── src/fast_sandbox/
│   ├── app/                  # 组合根：唯一引用 adapters 的包
│   │   ├── server.py         # 装配服务端
│   │   ├── identity.py       # 按配置选择认证方式
│   │   ├── storage.py        # 数据目录
│   │   └── commands.py       # 本地命令行用到的操作
│   ├── cli/                  # serve / check-env / token / project / skills
│   ├── config/               # 配置模型与加载
│   ├── core/                 # 纯领域规则：主体、租户名、路径与保留名、skill 校验
│   ├── ports/                # 认证、执行器、文件存储、仓储、审计等接口
│   ├── services/             # 用例
│   │   ├── workspace.py      # 各服务访问租户文件的公共入口：视图、项目门、租户锁、读名额
│   │   ├── usage.py          # 配额与用量缓存
│   │   ├── files.py          # 单个文件和目录的读写
│   │   ├── search.py         # glob、grep
│   │   ├── tree.py           # 整个文件夹的上传和删除
│   │   ├── execution.py      # execute 与挂载占位
│   │   ├── projects.py       # 项目与成员
│   │   └── ...               # gate、view、tenancy、skills、replace、maintenance 等
│   ├── adapters/             # auth/、filesystem/、storage/、sandbox/、audit/
│   └── interfaces/
│       ├── asgi.py           # 装配 MCP、网页接口和静态页面
│       ├── http.py           # 外层中间件：认证、安全响应头、错误转换
│       ├── mcp/              # server.py、按类别分组的工具、请求体限制
│       └── web/              # api.py 是路由表，其余按主题分模块；static/
└── tests/
    ├── support/              # 多个测试文件共用的辅助代码
    ├── conftest.py           # 配置、测试服务器和浏览器
    └── test_*.py             # 按模块划分
```

依赖方向向内：`core` 不引用项目内其他层，`services` 只用 `ports`，只有 `app/` 引用 `adapters`（由 import-linter 检查）。新增一类功能时，在 `services/` 加一个依赖 `Workspace` 的服务，在 `app/server.py` 装配，在 `interfaces/` 加对应的工具或接口模块。

### 16.2 加锁顺序

所有锁和名额都在进程内，所以服务只能单进程部署。同一条路径按下表从左到右获取，新代码不要反过来。

| 操作 | 顺序 |
|---|---|
| 读（`ls`、`read` 等） | 租户读名额 → 项目门 |
| 搜索 | 租户搜索名额 → 租户读名额 → 全局搜索名额 → 项目门 |
| 写、删单个文件 | 租户锁 → 项目门 |
| 删除文件夹（网页） | 租户锁 → 项目门 → 共享内容锁（仅删共享内容时） |
| 上传文件夹 | 该租户的上传锁 → 解压名额 → 租户锁或共享内容锁 → 项目门 |
| execute | 项目门 → 租户命令名额 → 全局命令名额 → 该租户的挂载锁 |
| 删除被遮住的内容 | 该租户的挂载锁 → 租户锁 → 项目门 |
| 修改项目和成员 | 项目服务锁 → 关闭项目门 |
| `/mcp` 大请求体 | 租户大请求名额 → 全局大请求名额，之后才进入上面各行 |

- 项目门（`services/gate.py`）只计数，不等待：关闭时若有操作在进行就直接报错，因此不会参与死锁。
- 共享 skill 缓存的线程锁（`services/skills.py`）和 JWKS 缓存锁在最内层，持有期间不取其他锁。
- 上传文件夹等租户锁超过 0.5 秒时先释放解压名额再等，避免占着全局名额。

### 16.3 威胁模型

`docs/THREAT_MODEL.md` 列出：

- 信任边界：MCP 客户端不可信，模型输出不可信，租户内容不可信，内核可信，bwrap 可信（依赖其安全公告）。
- 资产：租户数据、宿主文件、服务凭据、共享目录。
- 不防护的内容：内核漏洞导致的逃逸、bwrap 漏洞、侧信道、同一租户内部的互相访问。

### 16.4 许可证

Apache-2.0，与仓库中已有的 `LICENSE` 一致。bubblewrap 为 LGPL-2.0-or-later，本项目以子进程方式调用其可执行文件，不链接其库。NOTICE 中列出该运行时依赖。

---

## 17. 里程碑

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| M0 | 在目标 Linux 上跑通 `scripts/verify_sandbox.py`；仓库骨架（uv 已完成）、CI、配置、`check-env` | `check-env` 检测 bwrap、openat2、userns、noexec，给出结论。 |
| M1 | 路径 jail、保留名、全部文件工具（宿主进程） | 性质测试通过，对抗样例全部返回 `PATH_ESCAPE` 或成功在租户根内。 |
| M2 | bwrap 封装、占位目录、seccomp、`execute` | 集成测试：读不到宿主文件、`network = "deny"` 时无网络、`/shared` 只读、超时回收。 |
| M3 | Skills：校验器、写入门、挂载、脚本可执行 | 合法与非法样例通过；共享 skill 在 `/skills/` 可见。 |
| M4 | 认证（JWT/JWKS）与租户解析（静态与动态） | 错误 audience、issuer、过期、非法租户名被拒绝。 |
| M5 | MCP Streamable HTTP 端到端 | 官方客户端可调用全部工具；scope 不足返回 403。 |
| M6 | UI：浏览、查看、上传、下载、新建文件夹、删除、PAT 管理，CSRF 与审计 | 第 14 节 UI 测试通过。 |
| M7 | 审计、指标、资源限制、部署文档 | systemd 部署在干净 Ubuntu 上一次成功。 |
| M8 | 威胁模型评审、安全加固、首个公开版本 | 评审记录归档，已知问题列入 issue。 |

---

## 18. 待确认问题

目前没有阻塞设计的待确认项。其余待确认项已全部决定，见第 11.7 节。多租户 token（`tenants` 数组加 `X-Sandbox-Tenant`）v1 不做，只支持单值 `tenant_id`。

已确认的决定：

- 删除工具暴露，scope 为 `files.write`。
- UI 登录使用可替换的登录适配器。MCP 凭据为 PAT（个人 agent）和平台签名 JWT（多租户 agent 平台）。
- 文件操作在宿主进程执行。
- 租户根为 `<workspace_root>/<project>/tenants/<tenant>/`，文件工具与 execute 都映射为 `/`。
- 保留名占位目录，文件工具隐藏并禁止使用。
- `/tmp` 持久化到租户目录。
- execute 中的系统目录只读可见。
- UI 支持浏览、查看、上传、下载、新建文件夹、删除（二次确认）。重命名、移动 v1 不做。
- 上传上限 100 MiB。
- 前端视觉风格沿用 OpenViking 基线，色值和变量名复制到本项目 CSS，不引入 npm 包。

---

## 19. 实现与设计的差异（首版代码）

| 章节 | 设计 | 当前实现 |
|---|---|---|
| 6.5 | 使用 `openat2` | 一律逐级 `openat` 加 `O_NOFOLLOW`，不调用 `openat2` |
| 6.3 | `grep` 用正则并放在子进程 | 按字面字符串匹配（与 deepagents 一致），在服务进程的线程中执行，10 秒超时 |
| 11.4 | 上传边接收边写入租户目录 | 先由框架缓存到系统临时目录，再复制到租户目录 |
| 14 | 性质测试、集成测试、逃逸回归 | 真实沙箱只有一个用例，需要 Linux；逃逸回归未写 |
| 12 | Prometheus 指标 | 未实现 |
| 7.5 | `check-env` 检查 `noexec` 并执行探测脚本 | `check-env` 只做能力探测和 `required_commands` 检查 |
| 8.3 | seccomp 过滤器以二进制文件进仓库 | 启动时由 `adapters/sandbox/seccomp.py` 生成 |

真实沙箱、`pasta` 网络和 cgroup 限制尚未在 Linux 上端到端验证。

---

## 20. 文件夹上传与删除

### 20.1 目标

把一个本地文件夹整体上传到沙箱或共享目录，服务解压后保存。文件夹本身成为目标目录的子目录。典型用途：调用方 `git clone` 仓库后上传其中的 skill 目录。服务不访问 git 服务器，也不接触 git 凭据。只提供 HTTP 接口，不提供 MCP 工具。

### 20.2 接口

`POST /api/v1/tree?scope=<personal|shared>&path=<目标父目录>`，请求体为 zip（`Content-Type: application/zip`）。

| 参数 | 说明 |
|---|---|
| `scope` | `personal`（默认）写调用者自己的沙箱；`shared` 写共享内容，权限见第 20.4 节 |
| `path` | 目标父目录。上传的文件夹成为它的子目录 |

- 认证：`Authorization: Bearer <PAT>`，需要 `sandbox:files.write`。网页会话也可用，需带 CSRF token。
- zip 顶层必须是且只能是一个文件夹，它的名字就是子目录名。
- 返回：最终路径、文件数、字节数。

```sh
git clone --depth 1 <仓库地址> repo
(cd repo/tools && zip -r ../../skill.zip my-skill)
curl -X POST "https://<服务地址>/api/v1/tree?path=/skills" \
  -H "Authorization: Bearer $PAT" -H "Content-Type: application/zip" \
  --data-binary @skill.zip                     # 得到 /skills/my-skill/
```

项目管理员上传共享 skill 时加 `scope=shared`。下文接口路径省略了 `/api/v1/projects/<project>` 前缀。

### 20.2.1 删除接口

`DELETE /api/v1/tree?path=<目标>`

不带 `scope`。路径指向什么由文件视图决定，和用户在 `ls` 中看到的一致：

| 路径解析到 | 普通用户 | 管理员 |
|---|---|---|
| 个人内容 | 删除 | 删除 |
| `/shared/` 下的内容 | 403 `READ_ONLY` | 删除 |
| 共享 skill（`/skills/<name>`） | 403 `READ_ONLY` | 删除 |
| 共享 HOME 条目及其内容 | 403 `READ_ONLY` | 删除 |

- 认证与上传相同，需要 `sandbox:files.write`。管理员角色规则见第 20.4 节。
- 删除文件，或递归删除目录。目标不存在返回 404。
- 任何人都不能删除 `/`、`/skills`、`/tmp`、`/shared`、HOME 及其父目录和保留名本身。
- skill 内删除 `SKILL.md` 返回 `SKILL_INVALID`，只能删除整个 skill。
- 同名时看到的是共享 skill，删除的也是它。删除后同名的个人 skill 重新可见，再删一次才删到个人的。
- 审计记录用户、目标，以及删除的是个人还是共享内容。

### 20.2.2 文件接口的认证

`/api/v1` 下的接口按下表接受凭据。带 `Authorization: Bearer` 头时按 Bearer 处理，否则按网页会话处理。

| 接口 | 网页会话 | Bearer（PAT、平台 JWT） | 所需 scope |
|---|---|---|---|
| `GET /list`、`/stat`、`/read`、`/raw`、`/download` | 支持 | 支持 | `files.read` |
| `POST /upload`、`/dirs`、`/tree`，`DELETE /tree` | 支持 | 支持 | `files.write` |
| `GET /me` | 支持 | 支持 | 任意 |
| `/tokens` 下的接口、`POST /logout` | 支持 | 拒绝 | — |

- CSRF token 和 `Origin` 检查只用于网页会话的写请求。Bearer 请求不带浏览器自动附加的凭据，不需要 CSRF 防护。
- 访问令牌管理只接受网页会话，避免泄露的令牌给自己签发权限更高的新令牌。
- 现有的 `POST /api/v1/delete` 由 `DELETE /api/v1/tree` 取代，网页一并改用新接口。
- 单文件上传带 `scope=shared` 时也可写入共享内容，权限和目标规则与文件夹上传相同；新建文件夹带 `scope=shared` 时同样可在共享内容中创建。

### 20.3 语义

- **解压保存**：服务解压 zip，存为普通文件和目录，不保留压缩包。
- **整个子目录替换**：`<path>/<文件夹名>` 完成后与上传内容一致，原有的多余文件会删除。父目录中的其他内容不受影响。父目录不存在时创建。
- **原子替换**：先在临时目录写完并校验，再改名替换：旧目录改名为 `.fs-tmp-old-<12 位>-<原名>`，新目录改名到位，然后删除旧目录。任何一步失败，原目录的内容都保留。
  - 两次改名之间运行中的命令又建了同名条目时，上传返回 `CONFLICT`，原目录以 `<原名>.original-<6 位>` 保留。
  - 进程在两次改名之间被杀时，启动时把 `.fs-tmp-old-*` 改回原名（原名已占用则用上述可见名称）。
  - 旧目录删不掉时（例如命令还在往里写），上传照常成功，该用户下次修改文件前重试删除。
- 压缩方式只接受不压缩和 deflate。Python 3.12 解 bzip2、LZMA 时不限制内存，几百字节可以占用数 GB。
- 忽略 macOS 自带的 `__MACOSX/`、`.DS_Store`。`.git/` 照常保存：整体替换文件夹时，带着仓库上传不会丢历史。网页和 `upload` 工具一样。
- 保留压缩包记录的可执行位。

### 20.4 角色

- 项目的 `shared/` 和 `shared_skills/`：本项目的项目管理员和系统管理员可写入、删除。
- 全局的 `shared_home/`：只有系统管理员可写入、删除。
- 第 20 章中的“管理员”按上两条理解。
- 系统管理员按用户名在每次请求时判断，修改配置并重启后生效。
- 只有 PAT 和网页会话带系统管理员或项目管理员身份。平台 JWT 不带，因为平台可以签任意用户名。
- 没有相应权限的请求返回 403。

### 20.5 目标限制

`scope` 决定 `path` 指向哪里：

| `scope` | `path` | 写入位置 |
|---|---|---|
| `personal` | 租户根下任意目录，含 `/skills` | 调用者的租户目录 |
| `shared` | `/shared` 及其子目录 | 项目的 `shared/` |
| `shared` | `/skills` 及 skill 内子目录 | 项目的 `shared_skills/` |
| `shared` | HOME 及其子目录，如 `/home/fast-sandbox` | 全局的 `shared_home/`，影响所有项目 |

- 最终子目录不能是 `/skills`、`/tmp`、`/shared`、HOME 及其父目录或保留名。
- `personal` 下不能写入共享内容，包括与共享 skill 同名的目录，返回 `READ_ONLY`。
- 最终路径已存在且是文件时拒绝。

共享 HOME（`scope=shared`，`path` 为 HOME 或其下）：

- `path` 用沙箱内的 HOME 路径。客户端从 `GET /api/v1/me` 的 `home` 字段取得。
- `path` 为 HOME 时，zip 顶层可以是一个文件夹，也可以是一个文件（如 `.npmrc`），成为一个共享条目。
- 更深的 `path` 要求所在条目已经存在。
- 保存的目录权限 `0700`，文件 `0600`（有可执行位的 `0700`），只有服务用户可读。

目标在 `/skills/` 下时走现有的 skill 校验（第 7.3、7.4 节），个人和共享相同：

| `path` | 规则 |
|---|---|
| `/skills` | 上传的文件夹作为一个 skill 校验：有 `SKILL.md`，`name` 与文件夹名一致，顶层只有 `SKILL.md`、`scripts/`、`references/`、`assets/` |
| `/skills/<name>/...` | skill 必须已存在，目标须在 `scripts/`、`references/`、`assets/` 之内或本身是它们 |

`scripts/` 下的文件设为可执行。

### 20.6 安全与限额

- 拒绝软链条目、绝对路径和含 `..` 的路径，整个请求失败。
- 压缩包不超过 `[limits].upload_mb`，解压后总大小不超过同一上限，文件和目录数不超过 20,000（仓库的 `.git` 通常就有上千个文件）。按实际解压字节计数，不信任压缩包头。
- 个人上传在替换前检查租户存储配额。共享目录不计配额。
- 审计记录用户、`scope`、目标、文件数、字节数和内容摘要。

### 20.7 对共享目录权限的影响

接口要能写共享内容，因此这些目录必须对服务用户可写（它们都在两个根目录之下）。第 7.1 节的“操作系统权限”这一层不再存在，只读由沙箱只读挂载、文件层和 UI 保证。共享目录和共享 skill 对项目内所有租户生效，共享 HOME 对所有项目的所有租户生效，管理员账号的 PAT 需要按高权限凭据保管。共享 HOME 里放的是凭据和工具配置：所有租户都能读取，工具配置还能决定其他租户执行什么命令。上传前应确认内容可以公开给全部用户。删除或替换共享条目不会让旧凭据失效，撤销需在认证服务端操作。

### 20.8 网页

文件页增加“上传文件夹”，浏览器打包后调用同一接口。有权限的管理员在 `/shared`、`/skills`（项目管理员、系统管理员）和 HOME（仅系统管理员）下可以选择上传到共享内容。目标子目录已存在时提示将被整体替换。浏览器读不到可执行位。

---

## 21. 项目

### 21.1 目标

隔离单位从租户改为“租户 × 项目”。沙箱内看到的文件系统和原来一致，文件工具和 execute 的行为不变（HOME 成为独立挂载带来的差别见第 8.6 节）。

### 21.2 目录结构

只配置两个根目录：

```
<workspace_root>/
├── demo/                       # 项目
│   ├── tenants/
│   │   └── alice/              # 租户根，沙箱的 /
│   │       ├── skills/         # 租户 skill
│   │       ├── tmp/
│   │       └── ...             # 用户内容和挂载点
│   ├── shared/                 # 项目共享目录
│   └── shared_skills/          # 项目共享 skill
└── _trash/                     # 正在删除的项目

<tenant_home_root>/
├── tenants/
│   └── alice/                  # alice 的 HOME，跨项目
└── shared_home/                # 共享 HOME，跨项目、跨租户
```

- `shared/`、`shared_skills/` 在创建项目时建立。租户根和租户 HOME 在首次访问时建立。两个顶层目录及其固定子目录在服务启动时建立。
- 项目名规则与租户名相同：`^[a-z][a-z0-9_-]{0,62}$`，保留 `.`、`..`、`_system`。创建后不可改名。`_trash` 不符合规则，不会与项目冲突。
- 共享内容的含义和限制与原来相同，只是共享目录和共享 skill 改为按项目划分。

### 21.3 沙箱视图

租户 `alice` 在项目 `demo` 中的沙箱由以下部分组成（挂载顺序见第 8.8 节）：

| 沙箱路径 | 来源 | 权限 |
|---|---|---|
| `/` | `demo` 中 alice 的租户根 | 读写 |
| `/skills/<name>` | 项目共享 skill，优先于租户同名 skill | 只读 |
| `/shared` | 项目共享目录 | 只读 |
| `$HOME` | alice 的租户 HOME | 读写 |
| `$HOME/<entry>` | 共享 HOME 条目，优先于租户 HOME 中的同名条目 | 只读 |

文件工具在宿主进程中按同一规则把虚拟路径映射到来源目录，每个来源各自做路径 jail 检查。

### 21.4 角色与权限

| 角色 | 说明 |
|---|---|
| 系统管理员 | `[auth] admins`。可访问和管理任何项目，不受成员关系限制；唯一能创建项目和修改共享 HOME 的角色。 |
| 项目管理员 | 修改本项目的共享目录和共享 skill，管理成员和 `auto_join`，删除项目。创建者自动成为项目管理员。 |
| 普通成员 | 使用项目：读写自己的文件，读共享内容，执行命令。 |

- 项目属性 `auto_join`，默认 `true`，创建时可指定，项目管理员可修改。为 `true` 时，没有任何角色的用户首次通过 API 或 MCP 访问该项目即成为普通成员。为 `false` 时只能由项目管理员按用户名添加。
- 项目管理员可以移除成员。移除只删除角色：在 `auto_join` 开启的项目中，该用户下次访问会再次成为成员；要让移除持续生效，需先关闭 `auto_join`。用户的租户根保留。
- 项目不存在、用户无权访问（非成员且项目未开放），都返回 404 `NOT_FOUND`，不暴露项目是否存在。
- 项目最后一个项目管理员不能被降级或移除。系统管理员可以先指定新的管理员。
- 角色在每次请求时读取，并在操作实际执行时（收完请求体、拿到锁、排到命令槽位之后）复查，修改立即生效。项目被删除后同名重建视为另一个项目，删除前收到的请求不会作用于它。
- 项目管理员不能查看其他成员的个人文件。
- 共享 skill 和共享文件由项目管理员控制。成员执行项目里的脚本时，脚本能读写成员自己的 HOME（跨项目），因此加入项目意味着信任它的管理员。
- 令牌的 scope 照常生效：角色决定能访问哪些项目，scope 决定能做什么操作。
- 平台 JWT 调用者可以自动加入项目，但不具有系统管理员和项目管理员身份，即使该用户本身是管理员。

### 21.5 项目生命周期

- **创建**：只有系统管理员（`[auth] admins`），经网页会话；其他人返回 403。关闭认证时，只有 `auth.disabled_user` 在 `admins` 中才能创建。服务器上的 `fast-sandbox project create`（未启用网页时使用）由运维执行，视为系统管理员，`--user` 指定谁做项目管理员。每人最多创建 `[limits] projects_per_user` 个。重名返回 409。
- **删除**：项目管理员或系统管理员，只能用网页会话。项目中有命令、上传或其他文件操作在进行时返回 409，删除过程中不接受新操作。目录先整体移到 `<workspace_root>/_trash/`，再删除记录和文件，**不可恢复**；移动失败时项目保持原样。删不掉的部分记日志，下次启动再删。租户 HOME 不受影响。
- **同名重建**：新项目是空的。磁盘上若有无记录的同名项目文件（例如数据库丢失），创建返回 409，文件既不交给新建者也不删除，由运维人员处理。
- 令牌属于租户，跨项目，签发和撤销不变。

### 21.6 指定项目

- **MCP**：每个 `/mcp` 请求带请求头 `X-Project: <project>`。缺少返回 400。没有默认项目。工具参数不携带项目。端点地址、令牌的 `aud` 和认证元数据不变。前置代理必须原样转发该请求头。
- **HTTP API**：项目内的接口以 `/api/v1/projects/<project>/` 为前缀。

认证先于项目检查：凭据无效时返回 401，不管项目是否存在。

### 21.7 被遮住的个人内容

与共享内容同名的个人内容（`/skills/<name>`，或 `$HOME/<name>`）在普通视图中不可见：`ls`、读、写、删除、execute 看到的都是共享内容。

- 个人侧不能新建、上传与现有共享内容同名的条目，返回 `READ_ONLY`。`/shared` 整体只读，个人内容不会出现在其下。
- 遮挡只在管理员后来发布同名共享内容时产生（项目管理员发布共享 skill，系统管理员发布共享 HOME）。被遮住的内容仍占配额。
- 两个专用接口用于列出和删除它们，只接受网页会话。MCP 和 Bearer 凭据看不到。
  - `GET /api/v1/projects/<project>/shadowed`：返回路径、类型、大小、修改时间。包含本项目中的个人 skill 和租户 HOME 中的条目。服务创建的空挂载占位不算。
  - `DELETE /api/v1/projects/<project>/shadowed?path=<路径>`：只删个人内容，不影响共享内容。该租户有命令在运行时返回 409。
- 网页在对应目录中把它们显示为 `<name>.old`，附说明“已被共享内容替换”，只能删除。磁盘上的名称不变。
- execute 启动前，若 HOME 中同名条目的类型与共享条目不同，仍按第 8.7 节改名挪开，改名后它是普通的个人内容。

### 21.8 接口

不带项目的接口：

| 接口 | 凭据 | 说明 |
|---|---|---|
| `GET /api/v1/me` | 会话、Bearer | 当前用户、是否系统管理员 |
| `/api/v1/tokens...`、`POST /api/v1/logout` | 会话 | 不变 |
| `GET /api/v1/projects` | 会话、Bearer | 我有角色的项目及角色；系统管理员看到全部 |
| `POST /api/v1/projects` | 会话 | 创建，body `{"name": "demo", "auto_join": true}` |

项目内的接口（前缀 `/api/v1/projects/<project>`）：

| 接口 | 凭据 | 权限 |
|---|---|---|
| `GET ''` | 会话、Bearer | 成员。项目信息和我的角色 |
| `POST /join` | 会话 | 开放项目的任何用户 |
| `PATCH ''` | 会话 | 项目管理员。修改 `auto_join` |
| `DELETE ''` | 会话 | 项目管理员 |
| `GET /members` | 会话 | 项目管理员 |
| `PUT /members/<username>` | 会话 | 项目管理员。body `{"role": "admin"}`，取值 `admin`、`member`；用户可以尚未登录过 |
| `DELETE /members/<username>` | 会话 | 项目管理员。移除成员 |
| `GET /list`、`/stat`、`/read`、`/raw`、`/download`、`/content` | 会话、Bearer | 成员，`files.read` |
| `POST /upload`、`/dirs`、`/tree`，`PUT /content`，`DELETE /tree` | 会话、Bearer | 成员，`files.write`；写共享内容另需第 20.4 节的权限 |
| `GET /shadowed`、`DELETE /shadowed` | 会话 | 成员 |

表中“项目管理员”都包括系统管理员。原有的无项目前缀的文件接口移除。

### 21.9 配额与并发

- 租户根：每个租户在每个项目中 `[limits] storage_mb`。
- 租户 HOME：每个租户 `[limits] home_mb`。写 HOME 下的路径计入它。
- 项目的 `shared/` 与 `shared_skills/` 合计 `[limits] shared_mb`。任何用户都能建项目并上传共享内容，没有上限会占满磁盘。
- 共享 HOME 只有系统管理员可写，不计配额。
- 命令并发上限按租户跨项目合计（`max_per_tenant`），全局上限不变。
- 同一租户的写操作跨项目串行（HOME 是共用的）。HOME 占位的清理要求该租户在任何项目中都没有运行中的命令。

### 21.10 网页

- 顶部项目下拉框与“访问令牌”并列，只列出有权限的项目，记住上次选择。
- 没有任何项目时，文件区显示“没有任何项目权限，需要先创建或者加入已有项目”。
- 提供“新建项目”和“加入项目”（输入项目名）。
- 项目管理员和系统管理员看到“项目设置”页：成员列表和角色修改、按用户名添加、`auto_join`、删除项目。
- 访问令牌页的安装命令带上当前项目的 `X-Project`；没有项目时用占位符 `<project>`。

### 21.11 审计与数据

- 审计记录增加 `project`。项目创建、删除、加入、角色和设置变更都记录。
- 数据库新增 `projects`、`project_members` 两张表，`mount_placeholders` 带 `project` 列。

### 21.12 验收

每项都要有测试，包括边界情况。

- 两个项目之间，租户根、共享目录和共享 skill 互不可见；HOME 和共享 HOME 在两个项目中相同。
- 文件工具与 execute 看到的内容一致。
- 角色矩阵：四种角色和“无角色”对每个接口和 MCP 的结果；`auto_join` 开和关；不存在与无权限都返回 404。
- 项目管理员只能修改本项目的共享内容，不能修改共享 HOME 和其他项目；平台 JWT 不具备任何管理员身份。
- 最后一个项目管理员不能被移除；删除项目后同名重建是空的。
- 配额按“租户 × 项目”和租户 HOME 分别计算；并发上限跨项目合计。
- 被遮住的内容只能经网页会话看到和删除；删除不影响共享内容。
- 项目名不能构造出根目录之外的路径。

---

## 附录 A：参考资料

- bubblewrap 源码与选项：https://github.com/containers/bubblewrap ，版本 0.13.2，选项见 `bwrap.xml`，挂载目标创建见 `bubblewrap.c`。
- agentskills.io 规范：https://agentskills.io/specification
- MCP 授权规范：https://modelcontextprotocol.io/specification/draft/basic/authorization
- MCP 授权教程：https://modelcontextprotocol.io/docs/tutorials/security/authorization
- deepagents 文件系统中间件：https://reference.langchain.com/python/deepagents/middleware/filesystem/FilesystemMiddleware
- deepagents backends：https://docs.langchain.com/oss/python/deepagents/backends
- RFC 9728、RFC 8707、RFC 9068、RFC 7636

---

## 附录 B：OpenViking 的 Rust 文件系统（ragfs）分析

**事实**：

- `OpenViking/crates/ragfs` 是 AGFS（Go 实现）的 Rust 重写。`ORIGIN.md` 中写明，通过 `RAGFS_IMPL=rust|go|auto` 切换。Go 原实现的目录 `third_party/agfs/` 已不在仓库中。
- 通过 PyO3 绑定 `ragfs-python`，在 OpenViking 的 Python 进程内直接调用，不走 HTTP。FAQ 说明 AGFS HTTP client 模式已移除。
- 它是可挂载多后端的虚拟文件系统抽象，包含 MemFS、KVFS、QueueFS、git、加密、缓存、Redis 路径锁等插件。
- `shell` 目录的入口目前只打印 "Coming soon"。

**推断的动机**（仓库中没有明确的决策记录）：

- 进程内调用，避免 HTTP 跳转。
- 路径锁的延迟。`benches/pathlock_perf.md` 对比了内存、本地文件、SQLite、Redis 的 P50/P95。

**对 fast-sandbox 的结论：v1 不采纳 Rust。**

- 我们的文件层只做一件事：在一个目录内做受限的读写。没有多后端插件、锁或缓存。
- 延迟主要来自 bwrap 启动和网络往返，不是文件操作的 CPU 时间。
- 安全关键路径是路径逻辑（符号链接、TOCTOU、`openat2`）。Rust 的内存安全不能防止这类逻辑错误。
- 系统中攻击面最大的组件是 bwrap，它本身是 C。用 Rust 写文件层不会改变整体攻击面。
- 直接复用 `ragfs` 也不合适。它是插件式虚拟文件系统，不提供我们需要的 jail 语义，我们仍需自己实现符号链接拒绝。

**何时重新考虑**：profiling 显示文件层是瓶颈，或需要复用 `ragfs` 的插件生态。`fs/jail.py` 是独立模块，届时可替换为 PyO3 扩展，接口不变。
