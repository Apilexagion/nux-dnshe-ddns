# nux-dnshe-ddns

带网页控制台的 DNSHE 动态域名解析工具。支持 A / AAAA 记录、自动或手动获取公网地址，以及 Windows 宿主机 IPv6 采集。使用 Python 标准库提供后台，通过 curl 调用 DNSHE DDNS 接口，无需安装 Python 第三方包。

页面提供解析配置、Token 管理、自动更新开关、手动更新、执行倒计时、成功率及最近 500 条更新日志。每个实例管理一条 DNSHE 记录，网页与自动任务使用同一个调度器。

## Docker 快速开始

安装 Docker 和 Docker Compose，获取源码后，在项目目录运行：

```sh
git clone https://github.com/Apilexagion/nux-dnshe-ddns.git
cd nux-dnshe-ddns
docker compose up -d --build
```

首次启动不需要准备 DNSHE secret 文件，默认未配置域名、未启用自动更新，也不会发送 DNS 更新请求。先在本机终端初始化管理员，按提示输入密码：

```sh
docker compose exec ddns python3 /app/auth.py set-admin --data-dir /data --username admin
```

然后打开 **http://127.0.0.1:6789/**，在网页登录。用户名支持 3–64 位字母、数字、点、下划线和连字符；密码为 6–128 个字符。

在页面的「解析配置」中：

1. 填写完整域名，例如 `blog.example.com`，不包含协议或路径。
2. 选择记录类型：`A` 对应 IPv4，`AAAA` 对应 IPv6。
3. 选择 IP 地址来源，并填写该来源需要的设置。
4. 在 DNSHE「域名管理 → DDNS」为目标记录生成 DDNS 专用 Token，粘贴到页面。
5. 保存配置，检查地址状态，然后点击「恢复自动更新」；也可以先手动更新并查看日志。

Token 绑定的是 DNSHE 中的一条具体记录。页面的域名字段用于本地配置和日志标识，**实际更新目标由 Token 的绑定记录决定**，域名、记录类型与 Token 必须对应。请使用 DDNS 专用 Token，而不是账户 API Key / API Secret。

Token 保存后不再回显；输入框留空会保留现有 Token。修改域名或记录类型时，需要同时提交与新记录绑定的 Token。页面每 5 秒刷新状态，未保存的配置不会被刷新覆盖。

## 后台页面与导航

左侧四个导航项分别打开独立页面，地址栏会随页面切换。各页面支持直接访问、收藏、刷新，以及浏览器前进和后退。
更新日志使用分页表格，默认每页 5 条，可切换为 10 或 20 条，通过页码、上一页和下一页查看历史，无需滚动浏览全部记录。切换成功／失败筛选或每页条数时回到第一页，自动刷新与切换后台页面保留当前页。表格卡片填满页面剩余高度，超长结果悬停可查看完整内容。

| 页面 | 根路径部署 | `/ddns/` 子路径部署 |
| --- | --- | --- |
| 运行概览 | `/overview` | `/ddns/overview` |
| 解析配置 | `/configuration` | `/ddns/configuration` |
| 更新日志 | `/logs` | `/ddns/logs` |
| 账号设置 | `/account` | `/ddns/account` |

例如，使用示例域名与子路径部署时，可直接打开 `https://ddns.example.com/ddns/configuration`。刷新后仍显示解析配置页面；反向代理应将整个 `/ddns/` 路径范围转发给后台，仓库中的 Caddy 示例已采用这一方式。所有页面均使用同一登录会话，配置和日志等敏感数据仍需登录后读取。

## 选择 IP 地址来源

| 页面选项 | 配置值 | 适用情况 |
| --- | --- | --- |
| 自动获取公网 IP | `public` | 每次执行时获取容器当前网络的公网 IPv4 / IPv6，适用于有对应协议出站连接的环境。 |
| Windows 宿主机 IPv6 | `host` | Windows 后台任务导出宿主机地址，容器读取后提交。仅支持 AAAA，适合 Docker Desktop。 |
| 手动指定 IP 地址 | `manual` | 提交页面保存的公网 IP，地址类型必须与 A / AAAA 对应。 |

`public` 和 `manual` 不需要安装 Windows 采集任务。`public` 的地址在执行时获取，页面首次显示「执行更新时自动获取」属于正常状态。IPv6 自动获取需要容器具有 IPv6 出站连接；宿主机有 IPv6 并不代表容器也具备。

### Windows 宿主机模式

在 Windows 上选择 `host` 时，需要安装本项目的地址采集任务。在项目目录的 PowerShell 中执行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ./Start-IPv6.ps1 -SkipBuild
```

该命令适用于已按快速开始构建镜像的情况；尚未构建时去掉 `-SkipBuild`。脚本会启动 Docker 服务，并注册默认名称为 `DNSHE-HostIPv6` 的 Windows 计划任务，每分钟执行一次地址导出。任务采用 S4U 非交互模式运行，不存储 Windows 账户密码，执行时不会弹出 PowerShell 窗口。Docker Desktop 仍需保持运行。

在网页中配置：

- **宿主机网卡索引**：默认 `0`，自动选择默认 IPv6 路由对应的网卡；也可以填写具体索引。
- **地址分配方式**：`Dhcp` 或 `Link`，需与宿主机上稳定公网 IPv6 的实际类型一致。

采集任务会读取页面保存的网卡设置，下一次执行时应用。`state/ipv6.json` 保存导出的地址；超过 **180 秒**未刷新、采集失败或候选地址不唯一时，本轮不会向 DNSHE 提交地址。失败详情写入 `state/last-error.txt`，采集恢复后自动清除。

查看任务和采集结果：

```powershell
schtasks.exe /Query /TN 'DNSHE-HostIPv6' /V /FO LIST
Get-Content ./state/ipv6.json
```

计划任务上次结果 `0` 表示成功。`Start-IPv6.ps1` 支持通过 `-TaskName` 指定其他任务名；使用自定义名称时，查询和删除命令也需使用同一名称。

## 更新与日志

- 更新间隔支持 **5–1440 分钟**，保存后生效，无需重建镜像。
- 两次实际 DNSHE 更新请求至少间隔 **300 秒**。手动、自动请求共用冷却时间，重启后继续遵守已保存的时间。
- 暂停自动更新后，仍可在冷却结束且配置就绪时手动更新。
- 获取地址失败、HTTP 失败或 DNSHE 未确认成功，都会记录失败；不会改用其他来源的地址。
- `good` 表示解析已更新，`nochg` 表示地址未变化，两者都记为成功。

网页日志显示执行时间、触发方式、域名、记录类型、IP、结果及耗时，时间按浏览器所在时区显示。也可以查看容器日志：

```sh
docker compose ps
docker compose logs --tail=50 -f ddns
```

Compose 配置了健康检查和日志轮转，每份 Docker 日志最多 2 MB，最多保留两份。请保持同一条解析记录由一个更新器管理。

## 数据、访问与备份

默认端口映射为 `127.0.0.1:6789:6789`，本机与域名入口均使用内置网页登录。后台同时校验 Host、Origin、会话与操作用的 CSRF Token。可按下节配置 HTTPS 反向代理入口。

Docker 数据映射如下：

| 宿主机路径 | 容器路径 | 内容 |
| --- | --- | --- |
| `dashboard-data/state.json` | `/data/state.json` | 配置、历史、统计、冷却与调度时间，不包含 DDNS Token。 |
| `dashboard-data/credentials.json` | `/data/credentials.json` | DDNS Token 及其本地绑定信息。 |
| `dashboard-data/auth.json` | `/data/auth.json` | 管理员用户名、密码盐与哈希，不保存明文登录密码。 |
| `state/` | `/run/dnshe-host/` | Windows 采集地址及错误信息，只读挂载到容器。 |

Token 以**明文**写入 `credentials.json`，程序按 POSIX 权限 `0600` 创建文件。在 Windows 或 Docker Desktop 的宿主机共享目录上，还需通过宿主机文件权限限制访问。直接运行 Python 时，默认文件位置为 `data/credentials.json`。

备份时先停止容器，再保存整个 `dashboard-data/` 目录；还原目录后重新启动即可保留配置、Token 与历史。备份包含明文 Token，应按凭据保管。`docker compose down` 会停止服务，保留这些宿主机文件。

`.gitignore` 已排除 `dashboard-data/`、`data/`、`state/`、`secrets/` 及本地环境文件。Docker 构建上下文只包含运行所需源码和静态资源。不要将凭据、运行数据或备份提交到仓库。

## 通过域名与 HTTPS 访问（可选）

默认的本机入口 `http://127.0.0.1:6789/` 无需配置域名。增加 HTTPS 入口后，本机入口仍可使用，两者均通过内置登录页面认证。可信反向代理负责 HTTPS，并向后台传递专用密钥；不需要 Caddy `basic_auth` 或浏览器弹窗认证。仓库提供了部署在 `/ddns/` 子路径的 `deploy/Caddyfile.example`。

### 配置后台入口与代理密钥

复制 `.env.example` 为 `.env`，填写以下两项；必须同时设置，或同时留空：

```dotenv
DNSHE_PUBLIC_ORIGIN=https://ddns.example.com
DNSHE_PROXY_SECRET_FILE=/data/proxy-secret
DNSHE_PUBLIC_PATH=/ddns/
```

这里的域名是示例，请替换为自己的域名。`DNSHE_PUBLIC_ORIGIN` 是 HTTPS 的 origin，只包含协议、主机及可选端口，**不包含 `/ddns/` 路径**。`DNSHE_PUBLIC_PATH` 则是公开访问路径，用于限定登录 Cookie 的范围，根路径部署填 `/`。后台监听端口和本机回环映射保持原配置。

在宿主机创建 `dashboard-data/proxy-secret`，写入一行随机生成的、长度至少 32 个字符的可见 ASCII 密钥，不包含空格。该文件通过现有数据目录映射为容器内的 `/data/proxy-secret`。例如，在项目目录用 Python 生成文件而不把密钥打印到终端：

```sh
python -c "import os,pathlib,secrets; p=pathlib.Path('dashboard-data/proxy-secret'); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(secrets.token_urlsafe(48),encoding='ascii'); os.chmod(p,0o600)"
```

将相同的密钥通过私有配置提供给 Caddy 的 `DDNS_PROXY_SECRET` 环境变量，勿提交到仓库。这个密钥用于后台识别可信代理，与 DNSHE DDNS Token、浏览器登录密码都不同。修改 `.env` 或密钥文件后，重新创建后台容器：

```sh
docker compose up -d --build
```

### 配置 Caddy

为运行 Caddy 的进程或容器设置以下环境变量，再使用或合并 `deploy/Caddyfile.example`：

| 环境变量 | 内容 |
| --- | --- |
| `DDNS_DOMAIN` | 已解析到服务器的访问域名，例如 `ddns.example.com`，不含协议和路径。 |
| `DDNS_UPSTREAM` | 后台地址，见下方部署方式说明。 |
| `DDNS_PROXY_SECRET` | 与 `dashboard-data/proxy-secret` 文件内容完全一致的密钥。 |

这些变量需要传给 **Caddy 自己**；项目的 `.env` 向 DDNS 容器传递 `DNSHE_PUBLIC_ORIGIN`、`DNSHE_PROXY_SECRET_FILE` 与 `DNSHE_PUBLIC_PATH`，不会自动配置另一个 Caddy 进程。

- **Caddy 在宿主机运行**：设置 `DDNS_UPSTREAM=127.0.0.1:6789`。
- **Caddy 在 Docker 中运行**：将 Caddy 加入外部网络 `dnshe-ddns_default`，设置 `DDNS_UPSTREAM=ddns:6789`，或使用默认容器名 `dnshe-ddns-ddns-1:6789`；容器内的 `127.0.0.1` 指向 Caddy 自身。

Caddy 示例会申请并续期 HTTPS 证书，把 `/ddns` 重定向到 `/ddns/`，然后去掉 `/ddns` 前缀转发到后台。它会覆盖 `X-DDNS-Proxy-Secret` 为配置密钥、移除旧的 `Authorization`，并保留原始 `Host` 和浏览器 `Origin`。

打开 `https://ddns.example.com/ddns/`，在登录页面输入管理员账号。后台要求域名 Host 与配置 origin 对应，外部请求必须带有正确代理密钥；配置与日志等敏感 API 还要求已登录的会话，保存配置和执行更新须通过同源与 CSRF 校验。代理密钥不会替代面向用户的登录认证。未初始化管理员时，只能通过本机终端初始化，不提供远程注册。

如果已有网站和 Caddy，可把示例的 `/ddns/` 路由并入同一站点：复用现有域名解析和证书，不需要为子路径添加 DNS 记录。将 `DNSHE_PUBLIC_ORIGIN` 设为该站点的 origin，并把原网站路由放在最后的 `handle` 中。

## 修改与重置登录账号

登录后打开“账号设置”，输入当前密码，再修改用户名或设置 6–128 个字符的新密码。新密码留空表示只修改用户名。保存会使所有登录会话失效，请使用新账号重新登录。右上角可退出登录。

现有管理员用户名和密码保持不变；调整密码长度要求不会自动重置账户。只有在页面保存新账户信息，或执行本机重置命令时，实际账号密码才会变更。

忘记密码时，在服务器本机执行初始化时的命令，即可重置用户名和密码：

```sh
docker compose exec ddns python3 /app/auth.py set-admin --data-dir /data --username admin
```

重置后旧会话失效，无需重启容器。直接运行 Python 时，使用 `python auth.py set-admin --data-dir data --username admin`。不要手工修改 `auth.json` 的哈希字段。旧部署的 `domain-login.txt` 只是备忘文件，修改它不会变更实际账号密码；通过网页改密后，备忘也不会自动更新。

密码通过带随机盐的 PBKDF2 哈希存储；登录会话保存在服务内存中，最长 8 小时，重启需重新登录。域名入口 Cookie 使用 Secure、HttpOnly、SameSite=Strict，并限定到公开路径。登录失败有请求频率限制。

## 直接运行 Python（可选）

需要 **Python 3.12+**、可执行的 **curl** 和可用的 CA 证书。Node.js 只用于开发时检查 JavaScript，运行服务不需要。

直接运行前，先停止占用同一端口的 Docker 实例。在项目目录执行：

```sh
python auth.py set-admin --data-dir data --username admin
python server.py
```

默认监听 `127.0.0.1:6789`，数据写入项目内的 `data/`。可通过环境变量调整：

| 环境变量 | 直接运行时的默认值 | 用途 |
| --- | --- | --- |
| `DNSHE_BIND` | `127.0.0.1` | 监听地址。Compose 在容器内设置为 `0.0.0.0`，宿主机映射仍为回环地址。 |
| `DNSHE_PORT` | `6789` | HTTP 监听端口。 |
| `DNSHE_DATA_DIR` | 项目内 `data/` | 配置、凭据与运行历史目录。 |
| `DNSHE_HOST_DIR` | 项目内 `state/` | `host` 模式读取地址的目录。 |
| `DNSHE_PUBLIC_ORIGIN` | 未设置 | 可选的 HTTPS origin，不包含路径；须配合代理密钥文件使用。 |
| `DNSHE_PROXY_SECRET_FILE` | 未设置 | 可信代理密钥文件路径；须与公开 origin 同时设置。 |
| `DNSHE_PUBLIC_PATH` | `/` | 域名入口路径及 Cookie 范围，子路径部署例如 `/ddns/`。 |

若直接运行 Python 并复用已安装的 Windows 采集任务，应让 `DNSHE_DATA_DIR` 指向 `dashboard-data/`，与采集脚本读取的页面配置路径一致。示例：

```powershell
$env:DNSHE_DATA_DIR = Join-Path (Get-Location) 'dashboard-data'
python server.py
```

## 开发与测试

在项目目录运行：

```sh
python -m unittest discover -s tests -v
node --check web/app.js
node --check web/login.js
docker compose config --quiet
docker build -t nux-dnshe-ddns:test .
```

Python 测试覆盖配置与凭据保存、地址校验、调度、冷却、持久化及本机 HTTP 接口，使用模拟更新结果，不会调用真实 DNSHE 接口。

GitHub Actions 的 `Test and build` 工作流在 push、pull request 及手动触发时执行：Python 3.12 / 3.13 测试、JavaScript 语法检查和生产镜像构建。

主要文件：

- `server.py`：HTTP 后台、配置持久化、地址获取与更新调度。
- `auth.py`：管理员账号、密码哈希、登录会话与本地重置命令。
- `web/`：无外部依赖的网页控制台。
- `Start-IPv6.ps1`、`Export-HostIPv6.ps1`：可选的 Windows 宿主机采集。
- `tests/`：Python 单元测试与 HTTP 测试。

更新统一由 `server.py` 调度，Windows 采集任务只负责导出地址。

## 停止与升级

```sh
docker compose down
docker compose up -d --build
```

如需卸载可选的 Windows 采集任务：

```powershell
schtasks.exe /Delete /TN 'DNSHE-HostIPv6' /F
```

本项目维护 DNS 解析。域名生效后，服务的入站端口、防火墙、路由器规则及 HTTPS 仍由对应服务自行配置。
