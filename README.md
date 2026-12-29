# Telegram 媒体组下载器（频道/Forum 话题）

本项目用于：
- 以 **用户账号（Telethon）** 读取频道/超级群 Forum 话题中的消息
- **仅下载媒体**（包含相册/媒体组 `grouped_id`）到本地目录
- 按 **媒体组** 记录下载完成与进度（最后消息 ID，重启可继续）
- 可选用 `rclone` 上传到 PikPak 等网盘，失败时发送 Telegram 提醒，重启后继续补传。

> 本版本已移除：转发/推送到目标群、任何中转频道逻辑、标题润色/AI 相关能力。

## 依赖

- Python 3.8+
- `pip install -r requirements.txt`
- （可选）安装 `rclone` 并配置好 remote
- （可选）如启用代理（`PROXY_ENABLED=true`），需要 `PySocks`（已包含在 `requirements.txt`）

## Docker（上云部署）

1) 准备 `.env`（参考 `.env.example`），并确保 `sessions/` 会持久化（挂载卷）。

2) 首次生成用户会话（推荐在 Bot 内扫码或从安全 Mini App 进行手机号登录）：

```bash
docker compose --profile tools run --rm tg-login
```

会生成 `sessions/user_session.session`。

也可以先启动管理 Bot，然后在 Telegram 里对 Bot 执行“账号登录”打开安全面板；验证码和可选两步验证仅在面板中输入。扫码登录入口仍可用。

3) 启动管理 Bot（会同时跑下载监听/克隆）：

```bash
docker compose up -d tg-manager
```

### 更新代码后重建（Docker）

本项目默认不会把源码目录挂载进容器（镜像内通过 `COPY . /app` 打包代码），因此你修改 `bot.py/manager_bot.py` 等代码后，需要重建镜像：

```bash
docker compose up -d --build tg-manager
```

如需强制重建并重建容器（一般不必）：

```bash
docker compose up -d --build --force-recreate tg-manager
```

### rclone 配置（容器内上传）

本项目使用 `RCLONE_REMOTE`（例如 `pikpak:`）指向 rclone 的 remote 配置。Docker 场景下需要把 rclone 配置文件持久化到宿主机目录 `./rclone/`，并挂载到容器的 `/root/.config/rclone/`。

初始化/编辑 rclone remote（交互式）：

```bash
docker compose --profile tools run --rm tg-rclone config
```

验证 remote 是否可用（示例把 `pikpak:` 替换成你的 remote 名称）：

```bash
docker compose --profile tools run --rm tg-rclone lsd pikpak:
```

然后在 `.env` 中开启：
- `RCLONE_ENABLED=true`
- `RCLONE_REMOTE=pikpak:`
- （可选）`RCLONE_REMOTE_BASE_DIR=TGDownloads`

如果你的 `rclone.conf` 里是 `type = pikpak`，需要使用“支持 pikpak 后端”的 rclone 版本。若宿主机已安装该版本，可在 `docker-compose.yml` 里把宿主机 rclone 挂载到容器（覆盖容器内自带的官方 rclone）。

### 代理（Docker）

如果你的代理跑在宿主机上，容器内不能用 `127.0.0.1` 访问宿主机代理端口。请把 `.env` 的 `PROXY_HOST` 改为：
- `PROXY_HOST=host.docker.internal`

并确认 `PROXY_PORT` 是代理的 socks5/http 监听端口。

日志查看：

```bash
docker compose logs -f tg-manager
```

## 配置

1) 复制 `.env.example` 为 `.env` 并填写 `API_ID` / `API_HASH` / `BOT_TOKEN` / `ADMIN_USER_IDS`。
   （`USER_PHONE` 为可选，仅用于命令行登录脚本）

常用参数说明（都在 `.env.example` 里）：  
- `MEDIA_GROUP_FLUSH_SECONDS`：相册（`grouped_id`）聚合等待时间  
- `MAX_DOWNLOAD_CONCURRENCY`：同时下载的媒体消息数量（消息级并发；相册/单条媒体都按“消息数”计）
- `MAX_GROUP_CONCURRENCY`：同时处理的媒体组数量（组级并发；控制同时创建多少组目录/同时跑多少组任务）

2) 首次登录生成会话（推荐 Bot 安全面板或二维码登录）：

- 方式 A：启动管理 Bot，在 Telegram 中选择“账号登录”，打开安全面板以手机号登录
- 方式 B：使用“二维码登录”入口扫码；如需两步验证，继续在安全面板中完成
- 方式 C（可选）：命令行登录脚本

```bash
python setup_user_session.py
```

会生成 `sessions/user_session.session`。

## 添加来源

你可以使用两种方式管理来源：Bot 交互（推荐）或命令行工具。

### 方式 A：管理 Bot（推荐）

1) 启动管理 Bot：

```bash
python manager_bot.py
```

如启动时出现“session 已有授权用户，bot_token 未生效”的提示，删除 `sessions/manager_bot.session` 后重试。

2) 在 Telegram 中对 Bot 操作（推荐直接用输入框下方的菜单键盘）：

- `/menu`（呼出菜单键盘）
- “频道列表”里每个来源都有按钮：`开始/暂停监听`、`克隆`（历史下载）、`补克隆`（只补指定消息 ID 或链接对应的媒体组）、`删除`。补克隆不推进历史断点；启用 rclone 时，上传成功才计入成功数。
- “频道列表”默认按新增顺序倒序展示（最新在前），方便对新添加来源立即操作

提示：运行 `python manager_bot.py` 会同时启动下载监听；来源“开始监听”后会自动下载新媒体。
若用户账号掉线，管理 Bot 会提示重新登录。登录面板通过 Telegram Mini App 官方 `initData` 校验管理员身份；手机号、验证码及两步验证只发往 HTTPS 面板，不经 Bot 消息传递。

### Telegram Mini App HTTPS 配置

- 将 `.env` 中 `BOT_WEBAPP_URL` 配置为 BotFather 已绑定域名下的 HTTPS 地址（例如 `https://downloads.example.com`），然后在 BotFather 对应 Bot 执行 `/setdomain` 并设置相同域名。
- `manager_bot.py` 的 WebApp API 默认只监听 `127.0.0.1:8765`；需由同机 HTTPS 反向代理将 `/login`、`/login_webapp.js` 与 `/api/login/*` 转发至该地址，并保留 HTTP/1.1 请求头和请求体转发。不要把 API 暴露在明文 HTTP 公网。
- Docker 中该回环地址位于 `tg-manager` 容器网络命名空间内，HTTPS 反向代理须与其共享网络命名空间；本次不改容器网络或部署配置。
- 反向代理访问日志不要记录查询参数、请求正文或 `X-Telegram-Init-Data` 请求头；登录 URL 仅含短时不透明引用，POST 正文包含敏感输入。
- `BOT_WEBAPP_BIND_PORT` 可调整本地监听端口；监听地址固定为回环地址。
- 这是手机号登录所需的外部 HTTPS 配置；未配置时 Bot 保留扫码入口，手机号面板不会开放。

### 旧库升级与历史重扫

升级前请先停止所有使用同一数据库的旧进程，并确保数据目录有足够空间。Bot、下载 CLI 和来源管理 CLI 共用数据库入口。首次打开旧库时，程序在连接 SQLite 前尝试取得排他文件锁，将主库和现有 `-wal`、`-shm`、`-journal` 复制到同目录并校验大小及 SHA-256。完整备份目录为 `aggregator.db.upgrade-*.backup`，请将里面的文件作为一组保留。`.partial` 目录表示备份未完成，不要用于恢复。

在 Linux 上升级旧库需要 64 位 Python 和支持 `F_OFD_SETLK` 的内核、Python `fcntl` 模块及本地文件系统。请先停止所有访问该库的旧进程，再启动新版。锁冲突、平台不支持所需文件锁或备份不完整时会停止升级。请检查旧进程、数据目录权限及磁盘空间后重试。迁移事务提交后，后续启动不会重复备份。迁移未提交时保留已有备份，重试会重新取快照。

旧版 `last_message_id` 可能被实时监听或启动对账抬高，**无法据此判断历史缺口**。升级会在 `clone_origins.legacy_cursor` 保留旧值。普通启动不会批量启用来源或发起历史下载，实时监听仍遵循原设置。

1. 旧来源第一次点“继续克隆”或发送 `/clone 12`（示例来源编号为 12）时，默认从当前账号能访问的最早消息重扫。主动运行 `python bot.py --backfill` 会对全部来源发起克隆，同样遵循这条规则。重扫可能重复下载或上传，无法找回已删除或不可见的消息。
2. 已核实更早部分完整时，可选“指定 ID/链接”，或发送 `/clone 12 350`，从消息 350 开始，包含该条。更早部分不会被检查。显式选择会重设该来源的工作断点，不改写升级时保存的旧值。
3. 中断后选“继续克隆”或发送 `/clone 12`，从新流程已确认的断点继续。历史组按遍历顺序确认，隔离组保留在队列中供单独重试。实时消息与补克隆不推进历史断点。远端成功而本地确认前中断，重试可能重复上传。

### 待处理队列

克隆时收到的新消息按组排队。队列消息连续两次正常读取仍缺失媒体，或 Telegram 明确报告消息、媒体或文档无效时，程序保留整组记录并隔离，继续处理其他组。隔离组不计入成功数。网络异常、限流、取消、上传失败等情况不自动隔离，请排查后继续克隆。管理员可以在来源停止克隆后操作。

- `/queue 12` 查看首组和已隔离的组。
- `/queue 12 isolate 350` 保留消息 350 所在整组并从待处理队列跳过，随后点“继续克隆”处理其他组。
- `/queue 12 retry 350` 解除整组隔离，再点“继续克隆”重试。历史遍历会跳过仍处于隔离状态的组。即使历史断点已经向后推进，解除隔离的组也会通过待处理队列重试。

### 方式 B：命令行工具

### 1) 添加频道

```bash
python manage_sources.py add-channel @channel_username
```

### 2) 添加超级群 Forum 话题

会拉取话题列表并选择加入工作列表：

```bash
python manage_sources.py add-group -1001234567890
```

如果是私密超级群：请确保 `setup_user_session.py` 登录的用户账号已加入该群，并在 Telegram 客户端里打开过一次该群（让它出现在会话列表），否则仅凭 `-100...` ID 可能无法解析实体。

也可直接指定选择序号：

```bash
python manage_sources.py add-group -1001234567890 --select "1,3,5"
```

### 3) 查看来源

```bash
python manage_sources.py list
python manage_sources.py list --active
```

## 运行下载器

如你不想启用管理 Bot，也可以只运行下载器（仅媒体）：

```bash
python bot.py
```

启动时先执行一次历史克隆下载（按媒体组），然后继续监听：

```bash
python bot.py --backfill
```

## 目录结构

下载到 `DOWNLOAD_ROOT_DIR` 下：

```
<DOWNLOAD_ROOT_DIR>/
  <来源标题>/
    2024-12-22/
      TG@BieLaoZai_7304/
        TG@BieLaoZai_7304.jpg
        TG@BieLaoZai_7305.mp4
      TG@BieLaoZai_9999.mp4
```

- `YYYY-MM-DD` 优先从消息文本中提取 `YYYY年MM月DD日`，否则使用消息发送日期。
- 相册子目录名与文件名前缀可配置（见 `.env` / `.env.example`）：`TG_MEDIA_FOLDER_PREFIX`、`TG_MEDIA_FILE_PREFIX`；留空则不加前缀。
- 相册子目录 `<前缀><id>` 中的 `id` 为该相册最小的消息 ID（便于从指定 ID 计算/定位，重启也不会“目录编号一直冲下去”）。

## 网盘上传、补传和恢复提醒

在 `.env` 中设置：
- `RCLONE_ENABLED=true`
- `RCLONE_REMOTE=pikpak:`
- `RCLONE_REMOTE_BASE_DIR=TGDownloads`（可选）

在 `.env` 中指定上传失败、网盘异常、恢复提醒和登录验证码的通知位置。以下 ID 为示例。

```dotenv
NOTIFY_CHAT_ID=-1001234567890
NOTIFY_TOPIC_ID=42
RCLONE_RETRY_INTERVAL_SECONDS=1800
```

把管理机器人加入群组并允许它在目标话题发言。群内消息链接 `https://t.me/c/1234567890/42/100` 对应群 ID `-1001234567890` 和话题 ID `42`，末尾的 `100` 是消息 ID。留空话题 ID 会发到默认会话。留空群 ID 时请同时留空话题 ID，机器人会私信 `ADMIN_USER_IDS` 中的管理员。话题投递失败也会尝试私信管理员。账号登录提醒仍由管理员接收。

- 当前激活账号会监听 Telegram 官方服务号（777000）的登录验证码消息，提取验证码并发送到上面的通知位置。通知正文直接显示验证码，官方原文折叠在详情里。
- 自动上传、历史补传、手动上传和远端校验共用告警。网盘空间不足、登录鉴权失败、文件或目录缺失分别提醒。首次失败立即推送，同一网盘的同类错误跨来源、跨媒体组合并。故障持续时，距上次送达满 6 小时后再次失败才发一条汇总。
- 开启网盘上传并配置通知后，机器人在启动时检查网盘，之后每隔 15 分钟再次检查。检查与上传串行执行，仅列出根目录第一层的子目录，目录名直接丢弃。即使没有新文件或已关闭自动补传，检查也会继续。
- 鉴权失败和网盘访问故障由成功的巡检或上传校验确认恢复。空间不足、目录缺失等上传故障，要等受影响的任务全部上传并校验通过。手动上传失败后需对该来源重新发起上传，至少核对到一个文件才能确认恢复。
- 确认恢复后等待 5 分钟，期间同类故障复发会继续合并。恢复消息包含故障原因和累计失败次数。告警状态保存在 `data/upload_alerts.json`，重启后接着处理。群组和管理员私信均未送达时，5 分钟后重试通知。

自动上传使用 `rclone copy` 和 `rclone check --one-way` 逐组核对，单条媒体仅处理对应消息的文件。失败后保留本地文件和待补传记录。启动时扫描历史积压，每轮结束后默认等待 1800 秒，设为 `0` 可关闭自动补传。缺失的文件会尝试从原话题或频道重新下载。机器人 `/status` 显示待确认上传的组数。

`RCLONE_DELETE_LOCAL_AFTER_UPLOAD=true` 只清理校验通过的文件。`RCLONE_CLEANUP_DB_AFTER_UPLOAD=true` 会清理成功记录。首次核对历史积压时可将两项都设为 `false` 来保留文件和记录。可以用 `RCLONE_EXTRA_ARGS` 配置限速，例如 `--bwlimit 8M`。
