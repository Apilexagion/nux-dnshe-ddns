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

打开 **http://127.0.0.1:6789/**。首次启动不需要准备 secret 文件，默认未配置域名、未启用自动更新，也不会发送 DNS 更新请求。

在页面的「解析配置」中：

1. 填写完整域名，例如 `blog.example.com`，不包含协议或路径。
2. 选择记录类型：`A` 对应 IPv4，`AAAA` 对应 IPv6。
3. 选择 IP 地址来源，并填写该来源需要的设置。
4. 在 DNSHE「域名管理 → DDNS」为目标记录生成 DDNS 专用 Token，粘贴到页面。
5. 保存配置，检查地址状态，然后点击「恢复自动更新」；也可以先手动更新并查看日志。

Token 绑定的是 DNSHE 中的一条具体记录。页面的域名字段用于本地配置和日志标识，**实际更新目标由 Token 的绑定记录决定**，域名、记录类型与 Token 必须对应。请使用 DDNS 专用 Token，而不是账户 API Key / API Secret。

Token 保存后不再回显；输入框留空会保留现有 Token。修改域名或记录类型时，需要同时提交与新记录绑定的 Token。页面每 5 秒刷新状态，未保存的配置不会被刷新覆盖。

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

默认端口映射为 `127.0.0.1:6789:6789`，内置页面无登录功能，默认仅供本机访问。后台还校验 Host、Origin 和操作用的 CSRF Token；这些检查不能代替登录认证。可按下节配置带登录认证的 HTTPS 反向代理入口。

Docker 数据映射如下：

| 宿主机路径 | 容器路径 | 内容 |
| --- | --- | --- |
| `dashboard-data/state.json` | `/data/state.json` | 配置、历史、统计、冷却与调度时间，不包含 DDNS Token。 |
| `dashboard-data/credentials.json` | `/data/credentials.json` | DDNS Token 及其本地绑定信息。 |
| `state/` | `/run/dnshe-host/` | Windows 采集地址及错误信息，只读挂载到容器。 |

Token 以**明文**写入 `credentials.json`，程序按 POSIX 权限 `0600` 创建文件。在 Windows 或 Docker Desktop 的宿主机共享目录上，还需通过宿主机文件权限限制访问。直接运行 Python 时，默认文件位置为 `data/credentials.json`。

备份时先停止容器，再保存整个 `dashboard-data/` 目录；还原目录后重新启动即可保留配置、Token 与历史。备份包含明文 Token，应按凭据保管。`docker compose down` 会停止服务，保留这些宿主机文件。

`.gitignore` 已排除 `dashboard-data/`、`data/`、`state/`、`secrets/` 及本地环境文件。Docker 构建上下文只包含运行所需源码和静态资源。不要将凭据、运行数据或备份提交到仓库。

## 通过域名与 HTTPS 访问（可选）

默认的本机入口 `http://127.0.0.1:6789/` 无需登录，也无需配置域名。增加 HTTPS 入口后，本机入口仍可使用。远程访问需要在可信反向代理上配置登录认证，并由代理向后台传递专用密钥。仓库提供了部署在 `/ddns/` 子路径的 `deploy/Caddyfile.example`。

### 配置后台入口与代理密钥

复制 `.env.example` 为 `.env`，填写以下两项；必须同时设置，或同时留空：

```dotenv
DNSHE_PUBLIC_ORIGIN=https://ddns.example.com
DNSHE_PROXY_SECRET_FILE=/data/proxy-secret
```

这里的域名是示例，请替换为自己的域名。`DNSHE_PUBLIC_ORIGIN` 是 HTTPS 的 origin，只包含协议、主机及可选端口，**不包含 `/ddns/` 路径**。后台监听端口和本机回环映射保持原配置。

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
| `DDNS_ADMIN_USER` | 自行设置的登录用户名。 |
| `DDNS_ADMIN_HASH` | 使用 `caddy hash-password` 为登录密码生成的哈希值。 |
| `DDNS_PROXY_SECRET` | 与 `dashboard-data/proxy-secret` 文件内容完全一致的密钥。 |

这些变量需要传给 **Caddy 自己**；项目的 `.env` 只负责向 DDNS 容器传递 `DNSHE_PUBLIC_ORIGIN` 与 `DNSHE_PROXY_SECRET_FILE`，不会自动配置另一个 Caddy 进程。

- **Caddy 在宿主机运行**：设置 `DDNS_UPSTREAM=127.0.0.1:6789`。
- **Caddy 在 Docker 中运行**：将 Caddy 加入外部网络 `dnshe-ddns_default`，设置 `DDNS_UPSTREAM=ddns:6789`，或使用默认容器名 `dnshe-ddns-ddns-1:6789`；容器内的 `127.0.0.1` 指向 Caddy 自身。

Caddy 示例会申请并续期 HTTPS 证书，把 `/ddns` 重定向到 `/ddns/`，对整个 `/ddns/*` 执行 `basic_auth`，然后去掉 `/ddns` 前缀转发到后台。它会覆盖 `X-DDNS-Proxy-Secret` 为配置密钥、移除登录用的 `Authorization`，并保留原始 `Host` 和浏览器 `Origin`。

打开 `https://ddns.example.com/ddns/`，使用自行设置的用户名和密码登录。登录认证必须覆盖页面、静态资源和 `/ddns/api/*` 的全部请求；不要另设绕过认证的 API 路由。后台要求域名 Host 与配置 origin 对应，外部请求必须带有正确代理密钥；保存配置和执行更新还要求 `Origin` 与配置的 HTTPS origin 完全一致，并通过 CSRF 校验。代理密钥不会替代面向用户的登录认证。

如果已有网站和 Caddy，可把示例的 `/ddns/` 路由并入同一站点：复用现有域名解析和证书，不需要为子路径添加 DNS 记录。将 `DNSHE_PUBLIC_ORIGIN` 设为该站点的 origin，并把原网站路由放在最后的 `handle` 中。

## 直接运行 Python（可选）

需要 **Python 3.12+**、可执行的 **curl** 和可用的 CA 证书。Node.js 只用于开发时检查 JavaScript，运行服务不需要。

直接运行前，先停止占用同一端口的 Docker 实例。在项目目录执行：

```sh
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
docker compose config --quiet
docker build -t nux-dnshe-ddns:test .
```

Python 测试覆盖配置与凭据保存、地址校验、调度、冷却、持久化及本机 HTTP 接口，使用模拟更新结果，不会调用真实 DNSHE 接口。

GitHub Actions 的 `Test and build` 工作流在 push、pull request 及手动触发时执行：Python 3.12 / 3.13 测试、JavaScript 语法检查和生产镜像构建。

主要文件：

- `server.py`：HTTP 后台、配置持久化、地址获取与更新调度。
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
