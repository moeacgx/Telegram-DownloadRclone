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

2) 首次生成用户会话（推荐在 Bot 内完成；支持扫码登录、手机号验证码登录和 2FA）：

```bash
docker compose --profile tools run --rm tg-login
```

会生成 `sessions/user_session.session`。

也可以先启动管理 Bot，然后在 Telegram 里进入“账号管理”，对当前激活账号执行扫码登录或手机号验证码登录。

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

2) 首次登录生成会话（推荐在 Bot 的“账号管理”里完成）：

- 方式 A（推荐）：启动管理 Bot，在 Telegram 中选择“账号管理”，使用扫码登录或手机号验证码登录完成
- 方式 B（可选）：命令行登录脚本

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
- “账号管理”支持：保存多个账号、切换当前工作账号、扫码登录、手机号验证码登录、2FA
- “频道列表”里每个来源都有按钮：`开始/暂停监听`、`克隆`（历史下载→完成后自动监听）、`补克隆`（从指定消息ID/链接开始）、`删除`
- “频道列表”底部支持：`开启全部监听`、`全部暂停监听`
- “频道列表”底部还支持：`一键补齐并开启全部监听`（按各来源上次 `last_message_id` 串行补历史，再恢复实时监听）
- “频道列表”默认按新增顺序倒序展示（最新在前），方便对新添加来源立即操作

提示：运行 `python manager_bot.py` 会同时启动下载监听；来源“开始监听”后会自动下载新媒体。
若当前激活账号掉线，管理 Bot 会提示重新扫码登录或使用手机号验证码登录。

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

## 网盘上传、补传和失败提醒

在 `.env` 中设置：
- `RCLONE_ENABLED=true`
- `RCLONE_REMOTE=pikpak:`
- `RCLONE_REMOTE_BASE_DIR=TGDownloads`（可选）

在 `.env` 中指定上传失败、网盘异常和登录验证码通知的位置。以下 ID 为示例。

```dotenv
NOTIFY_CHAT_ID=-1001234567890
NOTIFY_TOPIC_ID=42
RCLONE_RETRY_INTERVAL_SECONDS=1800
```

把管理机器人加入群组并允许它在目标话题发言。群内消息链接 `https://t.me/c/1234567890/42/100` 对应群 ID `-1001234567890` 和话题 ID `42`，末尾的 `100` 是消息 ID。留空话题 ID 会发到默认会话。留空群 ID 时请同时留空话题 ID，机器人会私信 `ADMIN_USER_IDS` 中的管理员。话题投递失败也会尝试私信管理员。账号登录提醒仍由管理员接收。

- 当前激活账号会监听 Telegram 官方服务号（777000）的登录验证码消息，提取验证码并倒序发送到上面的通知位置。通知正文直接显示倒序后的验证码，`从右往左读取`即为原验证码；官方原文折叠在详情里，其中的验证码同样替换为倒序。
- 上传失败提醒覆盖自动上传、历史补传、手动上传及远端校验。自动上传同一组的相同错误在本次运行中送达一次后静默重试。
- 开启网盘上传并配置通知后，机器人在启动时检查网盘，之后每隔 15 分钟再次检查。检查与上传串行执行，仅列出根目录第一层的子目录，目录名直接丢弃。即使没有新文件或已关闭自动补传，检查也会继续。
- 如果网盘拒绝鉴权，机器人单独发送网盘授权提醒。上传时遇到这个问题还会发送该文件的失败提醒。网盘访问恢复后再次出错会重新提醒。令牌自动续期成功时保持静默，网络异常和容量不足按实际原因提示。

自动上传使用 `rclone copy` 和 `rclone check --one-way` 逐组核对，单条媒体仅处理对应消息的文件。失败后保留本地文件和待补传记录。启动时扫描历史积压，每轮结束后默认等待 1800 秒，设为 `0` 可关闭自动补传。缺失的文件会尝试从原话题或频道重新下载。机器人 `/status` 显示待确认上传的组数。

`RCLONE_DELETE_LOCAL_AFTER_UPLOAD=true` 只清理校验通过的文件。`RCLONE_CLEANUP_DB_AFTER_UPLOAD=true` 会清理成功记录。首次核对历史积压时可将两项都设为 `false` 来保留文件和记录。可以用 `RCLONE_EXTRA_ARGS` 配置限速，例如 `--bwlimit 8M`。

## 状态与每日数据文章

管理 Bot 的 `/status`（以及菜单里的“状态”）改为文章式 HTML 排版，并新增每天定时推送一次的每日数据文章。两者共用同一套统计与排版（`status_report.py`）：

- 按 24 小时、3 天、7 天统计活跃更新的来源数和下载/上传的媒体组数，并列出近 7 天活跃来源、常驻状态（已下载记录、下载失败、待确认上传、上传失败、待上传队列）。
- 汇总当前账号、已保存账号、来源与启用数量、超级群组记录、批量补齐和克隆任务进度。
- 启用 rclone 时执行 `rclone about <RCLONE_REMOTE> --json` 显示已用、剩余、总容量和使用率；未启用、查询失败或超时只显示降级提示，不会导致文章或 `/status` 失败。
- 上传成功后即使已被 `RCLONE_CLEANUP_DB_AFTER_UPLOAD` 清理，下载/上传时间仍保留在 `download_history` 表中，时间窗口统计不会因此丢失；旧数据库升级时会自动补录现有记录。

每日数据文章由管理 Bot 每天定时推送一次，沿用 `NOTIFY_CHAT_ID` / `NOTIFY_TOPIC_ID`；未配置群时回退私信 `ADMIN_USER_IDS`。在 `.env` 中配置：

```dotenv
DAILY_REPORT_ENABLED=true
DAILY_REPORT_TIME=09:00
DAILY_REPORT_TIMEZONE=Asia/Shanghai
```

- `DAILY_REPORT_ENABLED`：启用每日推送，默认 `true`，设为 `false` 可关闭。
- `DAILY_REPORT_TIME`：每天推送时间（24 小时制 `HH:MM`，默认 `09:00`）。
- `DAILY_REPORT_TIMEZONE`：推送时间的时区，默认 `Asia/Shanghai`，也可用 `UTC` 等 IANA 时区名。
