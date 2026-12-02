# 库内中文换版作业

## A/GARDEN 直连 115

`REPLACE_CN_DIRECT_115=1` 才会启用，沿用 Worker 的每日中文扫描时段，固定扫 forum-103 前三页。每轮核对结束后等五分钟再轮询，单次只处理一笔，每天最多提交和换版一部。已有未确定请求时不提交第二部。请求满六小时且仍查不到回执时标记为卡住，保留番号，避免重投。

直连只替换每日中文换版的新下载渠道。每日扫描前继续合并已登记的 qB 中文任务并补齐 Weekly 缺失元数据，Weekly 磁链仍按原规则更新。处理已有 qB 任务时关闭全库清扫，普通 qB 下载保持原有行为。直连模式与 `replace-cn.owner` 独立作业标记互斥。

启用前需单独批准配置和切换，核对旧在途请求并明确处置。直连提交、回执查询和取件全部通过 CloudDrive2 gRPC 完成，不再读取或依赖 A/GARDEN 自己的 115 Cookie（`/db/p115_config.json`）；状态仍沿用状态目录中的 `chinese_115_jobs.json`。旧记录仍保留番号占用，直连模式只推进自身创建的记录。提供以下 Worker 参数。

| 参数 | 用途 |
|---|---|
| `REPLACE_CN_DIRECT_CLOUDDRIVE_URL` | CloudDrive2 HTTP(S) 地址和端口 |
| `REPLACE_CN_DIRECT_CLOUDDRIVE_TOKEN_FILE` | Worker 可读的单行令牌文件（如 `/home/.avgarden-direct115-secret/token`，`0:0`、`0400`），必须位于 `owner-keeper` 挂载根（`docker/AVGARDEN`）之外；限专用目录的列目录、读文件、新建子目录、添加离线下载（`allow_add_offline_download`）、查询离线任务权限（无需删除/修改离线任务权限） |
| `REPLACE_CN_DIRECT_CLOUDDRIVE_FOLDER` | CloudDrive2 上已存在的专用 115 目录，如 `/115open/中文换版`（须归属 `115`/`115open` 挂载且支持离线下载与离线任务管理） |
| `REPLACE_CN_DIRECT_WORKSPACE` | Worker 私有的库外工作目录，归 Worker 用户所有（`0:0`），模式 `0700`，必须位于 `owner-keeper` 挂载根（`docker/AVGARDEN`）之外；生产启用路径为 `data2/.avgarden-direct115-live`（`data2/.avgarden-direct115-work` 保留作方案 A 回滚金库） |
| `REPLACE_CN_HEALTH_URL` | 直连 Worker 的 Server 健康地址，默认 `http://server:31471/api/version`。Server 使用其他容器服务名时填写 Worker 可达地址 |
| `REPLACE_CN_HEALTH_TIMEOUT` | 单次探测超时秒数，必须为正整数，默认 10 秒 |

每笔提交先核对专用目录存在且支持离线下载与管理，在其中新建独立空子目录并落盘目录绑定后，通过 CloudDrive2 `AddOfflineFiles` 单次提交确切磁链（不自动重试）。收到完成回执后核对任务、目录、正片番号、字节数和 SHA-1。直连取件限速 24 MiB/s，打开下载前探测 Server，读取期间每隔约 15 秒串行复查。超时或返回非 200 时关闭当前传输、清理未完成的库外文件，保留原请求供下次轮询重试。每次探测只发一个请求，下载不在当前轮询内重试。

换版前用 `ffprobe` 确认首个视频流，保留原片路径及时间，写中文标记和来源记录。已有标记和来源记录的属主、属组必须匹配 Worker 恢复时的身份，否则在换版前拒绝。同号多目录候选留待处理。

媒体通过传输校验及回执复查后登记为 `downloaded`。如果视频流、旁车属主、原片或暂存件身份等安装前检查拒绝，登记转为终态 `blocked`，保存 `blocked_reason` 和 `blocked_at` 并写日志。番号和库外暂存件留待人工处理，后续轮询跳过此任务。发生在传输中的暂时性超时、短流和 Server 健康失败仍可在下轮重试。

### 回滚与备份

管理员经 Vigo 批准后，在能访问原媒体目录、队列状态、qB 和原工作目录的 Worker 环境中，指定已批准的请求号执行：

```sh
/app/venv/bin/python3 /app/replace_chinese.py --rollback-direct-115 "$REQUEST_ID"
```

命令使用库外备份，仍检查目标是否由 qB 或队列占用。直连开关可保持关闭，命令无需 CloudDrive2 凭据。成功或重复确认均输出 `rolled_back`。回滚按换版前登记恢复中文标记和来源记录。

新提交启用后，新建直连请求仅在事务中临时保存旧正片。安装目录回读 SHA-1/SHA-256、标记与来源均通过后进入 `cleaning`。先按本次回执中的 ID、路径、大小/可用 SHA-1 核实云端成员，再从叶到根调用 CloudDrive2 `DeleteFile`；只移除已确认空的自建目录。超时先核对先前记录的删除意图和远端实际结果。此方法为路径式 RPC，专用请求目录应始终由这一笔作业独占。程序不清空 115 回收站、不操作离线任务记录。随后删除本地请求工作区的 `cloud-folder.json` 和临时 `original`。目标、旁车、工作区、云目录或其他成员发生变化就停止，保留原片或仍在的事务副本，journal/log 给出阶段或错误。

成功清理后 journal 的 `phase=installed`、`local_cleanup_complete=true`、`cloud_cleanup=done` 表示本次换版已提交，原片手动回滚入口会明确拒绝。旧版已创建的请求继续沿用原先的留存与回滚逻辑；生产路径 `data2/.avgarden-direct115-work` 的方案 A 备份及已有云目录不属于新请求。

复制旧片备份、换版前校验原片与备份 SHA-256、跨挂载换版复制及换版后回读校验均按 24 MiB/s 限速，开始前及读写期间约每 15 秒复查 Server 健康。
- 备份阶段健康探测失败时清理备份半成品，保留已校验的 `incoming.mp4`，下轮从 `downloaded` 复用暂存件继续。
- 正式交换前分块核对原片与备份的 SHA-256：内容不一致时拒绝换版并转为 `blocked`，保持原片不动；核对通过后将 `backup_sha256` 持久化进登记。
- 跨挂载换版复制中途 Server 不健康时立即清理未提交的 `.part` 交换副本，保持原片、已核验备份和 `incoming.mp4` 完好，下轮从 `installing` 继续，无需重新下载或重复备份；回滚跨挂载复制同样按 24 MiB/s 限速且不因 Server 健康探测阻塞紧急恢复。
- 交换完成、写入 `installed` 与旁车之前，对安装路径限速回读核对回执 SHA-1（及接收 SHA-256）：校验通过后记录 `installed_sha1`；内容不符时走现有 `rolling_back` 自动恢复原片并记录 `rollback_reason`；回读中途 Server 不健康时暂停并保持 `installing`，下轮重试回读而不误触发回滚。

## 每日自动换版

启用 [Compose 覆盖模板](examples/replace-cn-job.compose.yaml) 的 `replace-cn` profile 后，两个服务每五分钟轮询。取件在当地时间 13:00 至 18:00 之间完成一次每日发现，通过 `CHINESE_FORUM_DAILY_PAGES=3` 扫描 98 堂中文板 forum-103 前三页。只提交库中已有唯一非中文正片的精确番号，下载交给现有 Peach 115 服务。`REPLACE_CN_DAILY_LIMIT` 由两服务共用，默认 1，分别限制每日新请求数和成功安装数。耗尽额度的候选计作跳过。`--once` 可单轮运行，现有常驻实例须先停止以释放独占锁。

`-UC` 和紧贴番号的 `UC` 算中文。同号组存在有效中文版时，整个番号跳过。只有一个无后缀原版、其余均为同号非中文 `-U` 目录时，每日 115 作业以原版为换版目标，将 `-U` 目录列为伴随目录。其他多目录组合记为歧义并跳过。

临时在取件服务设置 `REPLACE_CN_BACKFILL_SINCE=2026-09-01` 可补扫旧帖。发现从 forum-103 第 1 页按发帖日期翻到指定日，含当日。每日额度、时间窗口和门禁照常生效。日期必须为有效的 `YYYY-MM-DD`，非法值会拒绝启动。该设置持续生效，补扫结束后移除该变量即可恢复常规前三页扫描。

| 服务 | 身份与挂载 |
|---|---|
| `replace-cn` | 非 root、零能力、`NoNewPrivs=1`。附加组仅允许主 GID、IPC GID、节流 GID 和队列 guard GID。媒体库、实时 guard、Peach socket 及安装完成目录只读。取件状态目录私有，工作根由取件 UID/GID 持有，模式 `0750`。 |
| `replace-cn-install` | `0:0`、零能力、`NoNewPrivs=1`、无网络。唯一非零附加组为取件主 GID。媒体库读写，取件工作根只读，安装工作和状态目录为 `0:0`、`0700`。安装侧看不到 Peach socket 和取件状态目录。 |

取件通过实时 guard 按目标番号及伴随目录名检查队列四份文件，目标状态仅允许 `done` 或 `failed`，并只读确认 qB 未持有相关目录或任务。取件要求本请求的 115 回执为完成态、回执中唯一大视频匹配精确番号，并在下载流中核对长度和回执校验和。取件进入 `staged` 后发布 `handoff.json`。记录包含原件和目录身份、权限、来源、磁链摘要、回执成员及暂存 SHA-256。旧任务的原件 SHA-256 可继续读取，新任务该字段为空。`companions` 随取件登记和交接保存，每项含 `name` 和 `identity: [dev, ino, uid, gid, mode]`，无伴随目录时为空列表。取件无需写入媒体库。安装发布完成记录后，取件删除暂存件、登记 `completed`，再开始下一部的取件。已经提交的 115 云端下载可同时等待。

安装每轮最多处理一个请求，无需单片审批。安装从可信的取件交接开始，逐项核对文件权限、身份、长度和路径，复制到私有工作区时同时核对长度和暂存摘要。正片须由 `0:0` 持有，拒绝 other 可写，允许 `0764` 的组写位。事务备份原件后在原路径换版，保留文件权限、文件 mtime、作品目录 mtime 和原有 NFO、图片等文件。换版前后核对文件身份及长度，文件身份检查失败时尝试恢复原片，保留备份和取件暂存件。每日作业不执行视频探测、整片解码或额外的整文件摘要读取。质量依赖中文板源文件，源文件已有的播放故障可能随换版进入库。

验证通过后写入 `.av_garden_chinese` 和 forum-103 来源记录。备份删除前再核对目标文件身份和长度，随后立即删除备份，登记 `installed` 和 `backup_deleted_at`。已删除备份的请求没有回滚入口。随后登记 `companions_delete_pending_at`，对交接登记的 `-U` 目录核对身份和中文标记。仅当目录内全是普通文件时，逐文件删除并移除空目录，恢复库根 mtime。存在目录身份变化、中文版、子目录或符号链接时，保留该目录并登记 `companions_kept`，安装状态仍为 `installed`。

安装重启按 journal 恢复清理。若进程在移除空目录与恢复 mtime 之间被强制终止，重启会补齐清理记录，库根 mtime 可能保留删除时间。处理完所有伴随目录后登记 `companions_deleted_at`，通过 `done/<请求号>.json` 原子发布已删目录名 `companions_deleted`，模式 `0644`。完成目录须预建为 `0:0`、`0755`，并单独只读挂载给取件服务。

### 跳过名单与卡住的请求

在取件状态目录的 `skip-codes.json` 中列出已下载或需跳过的番号，例如 `["DEMO-036", " demo-037-UC "]`。默认容器路径为 `/replace-state/skip-codes.json`，可用 `REPLACE_CN_SKIP_CODES_FILE` 指定其他文件。每次尝试提交前都会重读名单，按规范化后的番号匹配。文件缺失视为空名单，非法 JSON 或非字符串数组会报错。

设置 `REPLACE_CN_HEALTH_URL`（如 `http://192.168.5.17:31471/api/version`）后，取件在开始从 115 取回文件及发布交接前先探测该地址，超时（`REPLACE_CN_HEALTH_TIMEOUT`，默认 10 秒）或非 200 时暂停并记日志，下一轮重试。未设置时不探测。已发布的交接不受影响，安装服务无网络，不做此探测。

每日取件请求处于 `awaiting_receipt`、状态查询查不到回执且距创建超过 `REPLACE_CN_STALL_HOURS` 时，登记为 `stalled` 并记录 `stalled_at`。此变量须为正整数，默认 6 小时。`running` 回执代表下载中，继续轮询。`stalled` 释放当天的取件额度并停止轮询，原番号保留在 journal 中，后续扫描仍会跳过该番号，需人工处理。

### 切换条件

1. 保持 guard 为与普通 Worker 同步变化的实时目录视图。两份队列 txt 的写入模式为 `0640`。启用模板时，普通 Worker、Queue API、自愈及 pending 写入使用同一 guard 配置，保留 JSON 的组读权限。切换时核对现存四份文件和后续原子替换文件的属组、可读性和目录遍历权限。`REPLACE_CN_GUARD_GID` 须对应实际文件的读组。
2. 普通 Worker 与取件共用同一个 `PLWT_SEARCH_RATE_PATH`。在原节流锁下移交最后请求时间和限流标志，预建 `.slot.lock`、`.lock` 为固定组的 `0660`。Peach socket 目录由服务端有效 UID 持有，模式 `2750`，两端使用同一 UID 映射。
3. 确认所有普通入口已安装候选代码，在原登记 `chinese_115_jobs.json.lock` 的独占锁下原子发布 `replace-cn.owner`，文件内容为 `standalone-v1` 加换行。普通 Worker 继续处理既有 qB 任务。所有旧入口和取件使用同一个归属标记。停用或撤销标记前先停取件和安装两个服务。
4. 旧登记按原请求号、原片和工作区身份导入，保留番号占用登记。旧在途登记缺少每日交接所需的磁链原文摘要或事务证据，切换前单独核对在途任务。旧请求的 socket 证明仍可用 `--prepare-legacy-claim REQUEST_ID` 准备。
5. 取件发布前检查 qB 和队列，安装重核媒体文件。离线安装侧与外部写入者没有共享锁，尤其 zfuse 的链接数只是弱证据。上线验收须核对发布交接后至安装结束之间的同番号写入边界。

## 单样本取件与安装

用 [单样本 Compose 模板](examples/replace-cn-sample.compose.yaml) 启动一次性进程。审批人先选定一部权限为 `0644` 的正片，核对 qB 未持有该文件，并在提交、安装和回滚期间维持审批约定的独占窗口。日常调度停用，使用专用的单样本状态和工作目录。

| 角色 | 身份与挂载 |
|---|---|
| `fetch` | 有效 UID/GID 均为非 0，补充组只允许自身有效 GID 和环境变量 `REPLACE_CN_IPC_GID` 指定的正整数 GID。只读挂载 `/data` 媒体库、`/db` 实时 guard、`/replace-ipc` Peach socket 目录和审批文件。可写 `/replace-state` 及 `/replace-work`。状态及预建的 `/replace-state/sample-slot` 由取件身份持有，模式 `0700`。工作根 `/replace-work` 由取件 UID 和自身有效 GID（`REPLACE_CN_GID`）持有，模式 `0750`。 |
| `install` | 有效 UID/GID 都是 0，补充组必须含交接根的非零 GID（取件的 `REPLACE_CN_GID`），只允许该 GID 和 0。无 IP 网络，固定 Peach socket 路径不得存在。只挂载批准的 `/data/<作品目录>`（可写）、同一个取件工作根 `/replace-handoff`（只读）、独立的 `/replace-install-work` 及 `/replace-install-state`（`0:0`、`0700`、可写）和审批文件（只读）。 |

两个进程均要求 `NoNewPrivs=1`，`CapPrm`、`CapEff`、`CapBnd`、`CapAmb` 全为 0，并使用只读容器根。共用的 `/run/replace-cn-sample/approval.json` 由 root 持有，接受 `0400` 或 `0440`。两角色共用时设为 `root:${REPLACE_CN_GID}`、`0440`，取件按组读取，安装以 root 属主身份读取。两个角色每次都核对审批原始字节的 SHA-256。

审批保留原字段 `request_id`、`path`、`code`、`original`、`access`、`directory`、`roots`、`old_sha256`、`info_hash`、`magnet`、`magnet_sha256` 和 `exclusive_target_window`。`roots` 绑定取件的 `library`、`work`、`state`、`guard`、`slot`。新增 `install_roots`，每个值为对应挂载目录的 `[dev, ino]`。

| `install_roots` 字段 | 目录 |
|---|---|
| `target` | 批准的作品子目录，与 `directory` 的前两项一致 |
| `handoff` | 与取件 `roots.work` 相同的目录 |
| `work` | 安装私有工作目录 |
| `state` | 安装私有状态目录 |

```sh
python3 -m src.replace_cn_sample fetch submit --request "$REQUEST_ID" --approval-sha256 "$APPROVAL_SHA256"
python3 -m src.replace_cn_sample fetch recover --request "$REQUEST_ID" --approval-sha256 "$APPROVAL_SHA256"
python3 -m src.replace_cn_sample install install --request "$REQUEST_ID" --approval-sha256 "$APPROVAL_SHA256"
python3 -m src.replace_cn_sample install verify --request "$REQUEST_ID" --approval-sha256 "$APPROVAL_SHA256"
python3 -m src.replace_cn_sample install rollback --request "$REQUEST_ID" --approval-sha256 "$APPROVAL_SHA256"
```

`fetch submit` 在调度锁和两端入队锁内检查取件门禁、精确路径、原件签名、权限身份、SHA-256 和取件区空间。落盘登记和独占 `spent` 印记后只提交一次。`fetch recover` 查同一请求，核对完整成员、长度和摘要，执行 `validate_video_file` 和整片解码。取件达到 `staged` 后保留 `incoming.mp4`，在同一请求目录原子发布并同步 `handoff.json`。请求目录和两个文件沿用取件 UID 与自身有效 GID，模式依次为 `0750`、`0640` 和 `0640`。安装逐一核对它们的属主和组与交接根一致。发布前中断可用同一请求补写交接记录。再次恢复已暂存任务只核对并保留原暂存件。

取件要求 `replace-cn.owner` 标记有效，guard 和专用状态目录中的 `chinese_115_jobs.json` 只允许缺失或为空登记。取件按规范化后的审批番号检查普通队列。目标在 `queue_state.json` 中的所有记录必须是 `done` 或 `failed`。目标出现在 `download_queue.txt` 或 `current_download.txt` 的任一行时拒绝取件。`chinese_pending.json` 的值按字符串番号或对象中的 `avid` 检查，命中目标即拒绝。其他番号的记录在格式有效时放行。四份队列文件都必须可读，每份上限为 8 MiB。文件缺失、UTF-8 解码失败、JSON 重复键或结构不符时拒绝取件。

交接记录字段为 `request_id`、`code`、`path`、`approval_sha256`、`task_id`、`file`、`received_sha256`、`staged`。`file` 记录 `file_id`、远端成员 `path`、`size` 和回执摘要 `sha256` 或 `sha1`。`staged` 为取件区暂存件的 `[dev, ino, size, mtime_ns]`。安装以取件进程核验并发布的 Peach 回执为信任起点，核对交接与审批的绑定、打开后的文件身份，并在复制到私有目录时重验长度和摘要，再核对原片、备份容量并换版。验收和回滚期间须保留交接和两个角色的状态目录，并为暂存件、安装副本、备份、库内交换槽位预留空间。安装登记绑定本次交接，`install verify` 只读检查已安装文件和备份，或已回滚的原片。`install rollback` 按同一请求号恢复，保留原片内容、mtime、权限和作品目录 mtime。

安装在 Linux 上按打开描述符的挂载 ID 查找文件系统。只有 `zfuse.zfsv3` 允许 NAS 实测的 `user.prjid`、`user.labels`、`user.nshare`、`user.duration`、`user.height`、`user.width`、`user.ori`、`user.transcode`、`user.brtime`、`user.crtime`。其余扩展属性会被拒绝，其他文件系统仍要求属性为空。只有 zfuse 普通文件的 `FS_IOC_GETFLAGS` 返回 `EIO` 时放行，zfuse 目录须能读取 flags。`0x10` 或 `0x20` 均拒绝，保留原有的 tmpfs `ENOTTY` 兼容。备份和跨挂载槽位复制保留时间与权限，由 ZSpace 为新 inode 重新生成索引属性。`st_nlink == 1` 在 zfuse 上只是弱证据，须由审批人核对 qB 无该文件的任务及占用。
