# A/GARDEN 运维、部署与版本对齐

本页保留原 Agent Guide 的运维规则；极空间完整操作步骤见 [deploy-zspace.md](deploy-zspace.md)。关键入口表中的 `handlers.go` 位于 `backend/`。

## 快速参考

| 操作 | 命令 |
|------|------|
| 在家 Mac 部署 | `AVGARDEN_PASS=… bash deploy.sh`（rsync→NAS；可 `AVGARDEN_DEPLOY_SERVICES=server\|worker\|all`） |
| 外面飞书 / NAS 本地部署 | `bash deploy_local.sh`（`server`/`worker`/`all`；`AVGARDEN_HOT=1` 热补 worker；**不要**跑 Mac `deploy.sh`） |
| 版本对齐 | `./check_version.sh`（Mac vs 运行中 `/api/version`） |
| 状态 | `curl -s http://192.168.5.17:31471/api/videos` |
| Worker 日志 | `ssh zspace 'sudo docker logs avgarden-worker --tail 40'` |
| 周更新 | `docker exec avgarden-worker … weekly_updater.py` |
| 未看图回填 | worker 内 `plwt_art_backfill.py`（默认 `BACKFILL_UNWATCHED_ONLY=1`） |

## 关键入口

| 组件 | 路径 / 端口 |
|------|-------------|
| Go API + 前端 | `backend/main.go`、`handlers.go` → **31471** |
| Queue API | `queue_api.py` → **31473** |
| Worker / 入口 | `worker.py`、`launcher.py` |
| 每日推荐 | `weekly_updater.py` + `src/weekly/` |
| 元数据 | `metadata.py`、`src/scraper.py` |
| 前端 | `frontend/`（Vue 3 + Vite） |
| NAS 部署 | `/tmp/zfsv3/sata11/13049108160/data/docker/AVGARDEN`（极空间 `/42/docker/AVGARDEN`） |
| qB | NAS **8888** |

## NAS 要点

- IP `192.168.5.17`；SSH 常用别名 `zspace` 或 `13049108160@192.168.5.17 -p 10000`
- 媒体库与 qB 保存目录须同一挂载（现为 `…/data/data2/115生活备份` → 容器 `/data`）；`/db` `/app/cfg` `/app/logs`。115 云下载与极空间同步是独立链路，不得将其同步目录软链接或映射进本地媒体库。
- 出站刮削依赖 `PROXY`（mihomo mixed-port）；javdatabase / MGS / DMM 走固定 rules（日本组等）
- mihomo：**订阅** `Clash_sub_v2.yaml` vs **固定** `config.yaml`（groups/rules）。98堂 `url-test` 组与 `kpqq4.com`/`plwt` 规则见 [`docs/mihomo-fixed-snippet.yaml`](../docs/mihomo-fixed-snippet.yaml)；勿用订阅覆盖固定配置
- 前台系统日志默认只读 `av-garden.log`（入队/开始/完成/失败）；明细在 loguru 日文件 / docker logs，`/api/logs?debug=1` 可看全量；日志保留约 **30 天**
- **自愈** `heal_runner.py`（launcher 默认每 1h）：补缺 `titleZh`、队列/qB 状态对齐、qB/翻译服务/98堂/115 Cookie 探活告警。翻译及探测只使用 DeepSeek（`DEEPSEEK_API_KEY`），中继选项已移除，`TRANSLATE_*` 中继配置不生效。115 Cookie 失效只黄不红，前台 `/api/p115/config` 带 120s 缓存活探测。**不**次日自动重刮、**不**自动删种。开关：`HEAL_ENABLE`、`HEAL_TITLEZH`、`HEAL_QUEUE_SYNC`、`HEAL_PROBE`、`HEAL_INTERVAL_H`
- mihomo **98堂** url-test 候选含日本（暂时失败的节点会被测活跳过）
- 一次性存储清理只能通过 `tools/maintenance/storage_cleanup.py` 的 dry-run manifest → apply 两阶段执行；日常 Weekly 图片清理使用 `weekly_cache_maintenance.py`，默认只处理不在当前 JSON 且超过 30 天的直接子目录。两者都必须保留 manifest/结果并在应用前重新验证签名和运行态。

## 版本对齐（Mac vs NAS）

部署前/回家后先核对本地源码是否与正在跑的 NAS 构建一致，避免“以为改了其实线上还是旧的”：

```bash
./check_version.sh              # local vs http://192.168.5.17:31471/api/version（分 server/worker）
./check_version.sh --nas-tree   # 额外 ssh zspace 指纹 NAS 现役源码目录
```

- 身份由 `tools/build_identity.sh` 计算：
  - `tree_hash_server` — Go/Vue/Dockerfile.server/VERSION
  - `tree_hash_worker` — Python/src/requirements/Dockerfile.worker
  - `tree_hash` — 两侧组合（兼容旧逻辑）
  - `git_dirty` — **仅**当未提交改动落在指纹路径内时为 true
- **部署前提（2026-10-31 核实）**：NAS 拒绝 ssh 密码登录，必须走密钥，所以要带 `AVGARDEN_SSH_HOST=zspace`；`AVGARDEN_PASS` 只用于 NAS 上的 sudo。在 Mac 终端执行：`cd <项目> && read -rs "AVGARDEN_PASS?NAS sudo 密码: " && export AVGARDEN_PASS AVGARDEN_SSH_HOST=zspace && bash deploy.sh; unset AVGARDEN_PASS AVGARDEN_SSH_HOST`。
- `build_identity.sh` 固定 `LC_ALL=C` 排序（`7d9d7c0`），`tree_hash` 与 locale 无关；更早（中文 locale）算出的 hash 与之不同，会让 `check_version.sh` 显示一次 MISMATCH，重新部署后恢复。
- 部署脚本构建前先跑 `tools/build_identity.sh --write` 生成 `BUILD_INFO.json`，`Dockerfile.server` 用 `COPY VERSION BUILD_INFO.jso[n] /app/` 把它构建进镜像，容器重建后 `/api/version` 仍带 `tree_hash`（不再有 `dev` 占位）。`docker cp` 热更新保留，仅作 HOT 模式补充；`/api/version` 透传 BUILD_INFO 字段。BUILD_INFO 不含任何凭据。
- `build_identity.sh` 遇到不可读路径会退出非 0，并在 stderr 列出具体路径，不再静默算出不完整的 hash。
- `--nas-tree` 通过 `ssh zspace` 在 NAS 部署目录运行该脚本，并原样显示远端 stderr。若报不可读：ssh 用户需对部署目录（含 `src/`、`frontend/src`）有读权限（例如在 NAS 上对该目录执行 `chmod -R o+rX`，或换有权限的用户）；`sudo -n` 只能免密执行 docker，读普通文件需要密码，所以不采用 sudo，也不在容器内算（镜像里没有完整源码）。
- `check_version` 结果：`MATCH` / `SERVER_MISMATCH` / `WORKER_MISMATCH` / `BOTH_MISMATCH` / `UNKNOWN`。
- 退出码：`0` 两侧对齐、`1` 不对齐或部分对齐或 identity dirty、`2` API 不可达。

## 飞书 / Hermes 部署（NAS 本地）

- 脚本：[`deploy_local.sh`](../deploy_local.sh)；技能：[`skills/avgarden-deploy/SKILL.md`](../skills/avgarden-deploy/SKILL.md)
- Hermes 内路径：`/opt/data/projects/AVGARDEN`（bind-mount 到 NAS 现役树）
- **禁止**在 Hermes 里跑 Mac 的 `deploy.sh`（依赖 rsync/sshpass）
- Hermes `hermes-agent` 需要挂载：`AVGARDEN` 目录 + `/var/run/docker.sock`（见 skill 文末）

## 部署后镜像清理

- `deploy.sh` 会先对比临时目录和现役源码，Python/Worker 输入只构建 `worker`，Go/前端输入只构建 `server`，Compose 或未知运行时文件才重建两者；纯文档变化不重启容器。
- Mac 部署的影响预览和正式同步均保留 NAS 现役 `docker-compose.yml`。Compose 配置由运维人员单独维护。
- Docker 构建输出写入 NAS `/tmp` 临时日志，成功时只打印末尾摘要并删除日志，失败时保留日志并输出末尾内容；不要恢复持续传输完整 BuildKit 输出的做法。
- 新容器必须先确认处于 `Up`，且版本、队列等关键接口健康，再清理被替换的旧镜像。
- 清理前核对所有容器实际引用的 image ID，只删除未被引用的旧 `avgarden-server` / `avgarden-worker` 镜像。
- 回滚镜像使用 `avgarden-rollback/<服务>:<批次>` 标签，`deploy.sh` 会保留带该前缀的旧镜像。标签检查失败时也保留镜像。
- 不使用 `docker image prune -a` 等宽泛清理命令，不删除当前镜像、其它项目镜像或仍被容器引用的共享镜像；清理后再次检查容器和接口。

## 直连 115 运维红线

- **工作区与令牌隔离**：直连工作区（生产启用路径 `/tmp/zfsv3/sata11/13049108160/data/data2/.avgarden-direct115-live`，`0:0`、`0700`）与 CloudDrive2 令牌目录（`/home/.avgarden-direct115-secret`，`0:0`、`0700`，令牌文件 `0400`）**必须位于 `owner-keeper` 挂载根（`docker/AVGARDEN`）之外**。`owner-keeper` 每 10 分钟会将 `docker/AVGARDEN` 下非 `1000:1000` 文件改回 `1000:1000`，落在其范围内的工作区或令牌会触发 root Worker 权限检查失败关闭。直连提交改走 CloudDrive2 gRPC（`AddOfflineFiles`），不再读取或依赖 `/db/p115_config.json` 的 115 Cookie；CloudDrive2 令牌需具备专用目录（如 `/115open/中文换版`）的列目录、读文件、新建子目录、添加离线下载（`allow_add_offline_download`）与查询离线任务权限（无需删除/修改离线任务权限）。方案 A 历史目录 `data2/.avgarden-direct115-work` 原封保留作为 ADN-798 / IPZZ-890 的回滚金库，不与直连工作区混放。
- **Compose 保护**：`deploy.sh` 在影响预览与正式同步中均排除 NAS 现役根目录 `docker-compose.yml`，并保留 `avgarden-rollback/` 标签旧镜像；直连环境变量与挂载变更由运维人员按操作单单独维护。
- **回滚命令**：需要恢复已换版影片时，先通过 `MERGE_ENABLE=0` 临时覆盖栅住直连调度，经 Vigo 批准后按精确请求号执行 `docker exec avgarden-worker /app/venv/bin/python3 /app/replace_chinese.py --rollback-direct-115 "$REQUEST_ID"`（期望输出 `rolled_back`）。方案 A 已完成的两部走独立窄挂载回滚通道（`two-titles-a-run.sh rollback ADN-798|IPZZ-890`）。
- **成功换版后的清理**：新请求按 [直连换版说明](replace-cn-job.md) 比对本地媒体、旁车和云端精确清单，逐个普通删除本次生成的文件、清空后的目录及本地临时副本。只使用 `DeleteFile`；Vigo 另开了永久删除权限，当前 115 流程没有调用该方法或清空回收站。离线任务修改权限保持关闭。旧请求、方案 A 金库及部署回滚批次由各自生命周期管理。


## 库内中文替换回补

2026-08-13 刮削流水线调整后，每日库内扫描漏调，`merge_watcher` 当时只合并已完成任务；恢复后每天执行完整日常模式。回补是独立的一次性运行，**先演练再正式执行**。以下命令在 NAS 主机执行（本次任务仅准备命令，未连接 NAS 或运行）：

```bash
sudo -n docker exec \
  -e CHINESE_FORUM_BACKFILL=1 \
  -e CHINESE_FORUM_BACKFILL_SINCE=2026-08-13 \
  -e CHINESE_FORUM_DRY_RUN=1 \
  avgarden-worker /app/venv/bin/python3 /app/replace_chinese.py
```

核对输出的 `DRY_RUN would add`（番号、目标目录、磁链前缀）及末尾 `hits`（库内缺中文且列表命中）、`added`（通过查重且有磁链、拟新增）、`skip`（重复任务）、`no_magnet` 和 `result`。这里只统计条目，不包含种子大小；需要另行核对容量，不能按 hits 直接当作 GB。演练仍访问论坛及只读 qB/队列，并复用安全门会话与节奏文件；不改媒体、pending、weekly 或 qB 任务，不写 ReplaceCN 应用日志。

确认目标与空间后，用相同日期正式运行（正式模式会先合并、随后加入新中文版）：

```bash
sudo -n docker exec \
  -e CHINESE_FORUM_BACKFILL=1 \
  -e CHINESE_FORUM_BACKFILL_SINCE=2026-08-13 \
  -e CHINESE_FORUM_DRY_RUN=0 \
  avgarden-worker /app/venv/bin/python3 /app/replace_chinese.py
```

SINCE 是**发帖日**下限，包含当天；未设置时才回退到库内最早 NFO 作品日。非法日期直接报错退出；无 NFO 作品日但指定了合法 SINCE 仍能回补。`CHINESE_FORUM_MAX_PAGES` 可限制回补列表页数，默认 0 表示按日期停止（内部安全硬顶 5000 页）。设置较小页数只是预估，不代表已补完日期缺口。无需修改容器持久环境配置；不要同时手动运行多份替换任务。

请求预算：设实际翻页 P、需进帖的唯一番号 H（H 不超过缺中文库条目数），正常约 `P + H + 1～2` 次论坛请求（额外 1～2 次为初始安全门）。每次请求前使用与未看补链、手动搜索相同的跨进程槽位，默认至少 31 秒；另有列表 12～20 秒、进帖 25～40 秒随机等待，通常与槽位等待重叠。例如 P=100、H=100，无重试和其他进程争用约需 1.8～2.0 小时，加上网络耗时。初次 DRY_RUN 与正式回补各自都会发出这些请求。

最坏请求量取决于库大小和论坛翻页：P 最多 5000，重试默认每处最多 5 轮；安全门每轮最多 2 次请求，详情/列表遇门重认证也会增加请求。保守上界 `10 + 70 × (P + H)` 次（含每处重认证和重试），因此不能承诺固定完成时长；按 31 秒槽位计算就可能达数天，另有超时、退避、其他进程争用，没有可靠的墙钟上界。正常 5000 页、H=0 也约 43 小时。实际遇安全验证失败按原逻辑中止/返回失败，不自动答题；请求最终失败会让本轮返回非零，不登记当天成功，留待重试。建议先限制页数演练，观察实际 P/H 后估算完整回补；不要通过缩短 31 秒节奏提速。
