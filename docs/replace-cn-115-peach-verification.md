# 事项 36 第二轮 · Peach 接入 CloudDrive2

2026-11-28。A/GARDEN 日常 ReplaceCN 已用 Peach 服务端适配器，从回环 CloudDrive2 取回本次请求的合成影片，自动替换库中的原片并按请求号回滚。Peach 的真实扫描器在临时账本上三次读到同一资产及播放事件。现阶段可交付两个隔离树的代码。**实际容器间的授权通道、真实 115 返回字段和 NAS 替换语义仍待验收，生产保持原配置。**

## 代码与边界

| 位置 | 行为 |
|---|---|
| Peach `web_downloads.build_download_service` → `DownloadService.replacement_115()` | 使用既有 115 渠道、保存的目标目录、CloudDrive2 地址和 CredentialStore。只在显式请求时构造适配器。普通作品下载、PikPak 和落地逻辑沿用原路径。 |
| Peach `downloads_replacement.Replacement115.submit` | 在 Peach 状态根的私有 `replacement-115/<请求号>/` 中独占登记。核对指定目录的离线管理能力和云账号，刷新父目录，排除请求目录已存在，再建 `replace-<请求号>`，核对返回的目录 ID 及空清单。持久记录提交意图后直接发一次 `AddOfflineFiles`，保持原磁链字符串。此通道关闭 gRPC 重试。重新启动、并发调用、响应不明都不能触发第二次提交。 |
| Peach `status` / `open_member` | 按请求号重新校验服务、账号、目录 ID、唯一离线条目的 parentId 和信息哈希。要求 OFFLINE_FINISHED、唯一完成根对象 fileId。耗尽递归目录流，核对各成员 ID、受限路径及账号，拒绝重名、重复 ID、总长度不一致；将完成清单固化。对指定文件 ID 在同源读取前后复核清单，通过服务端返回的 SHA-1 和长度验流。 |
| Peach `downloads_clouddrive.proto` 及客户端 | 复用既有 gRPC 目录、提交和状态调用，补入官方同源 `GetDownloadUrlPath` 与 `CloudDriveFile.fileHashes[2]`。读取走已配置服务的同一主机、端口和协议，只接收 200、精确 Content-Length 和原始编码。第三方直链、跳转、额外鉴权头均不转发。错误只返回固定故障码。 |
| A/GARDEN `replace_chinese.peach_cloud_replacements` → `launcher.merge_watcher` | 接受由受信启动端提供的窄服务对象，将回执转换成已有 ReplaceCN 文件合同。取回同时核对云端 SHA-1、计算本地 SHA-256，与原件比较，将接收摘要写入来源与恢复记录。可读取第一轮仅有 SHA-256 的登记。库外私有暂存、唯一正片规则、全片解码、qB 占用保护、保留原件和按请求回滚复用第一轮事务。 |
| 两个进程之间 | 联测由测试父进程持有的匿名管道调用 Peach 子进程，只传请求参数、脱敏回执和合成影片的字节。管道与控制假云端完成的命令只存在测试文件中。生产进程没有注册新监听、路由、定时器、环境开关或远端凭据。 |

云端以官方 v1.2.0 协议为依据，文件 SHA-256 为 `279ad6a16fb0218430bd94f222cfc5cbfe1fc15c64a7aa5a32e39e53b1d1acdd`。协议给出方法、字段和同源 URL 模板；内容供应情况取决于具体 115 挂载。离线缓存缺项目文档所列的 grpcio-tools 1.84.0 生成器，本轮用缓存中的 libprotoc 3.21.12 生成 Python 消息，在仓库锁定的 grpcio/protobuf 环境中以实际 wire 编解码验证。另行编译官方协议描述符，核对本次实际使用的 6 个 RPC、14 个消息、45 个字段及 SHA-1 映射结构一致。原仓对 GetSubFiles 使用了字段兼容的 FileRequest，本次按官方签名改为 ListSubFileRequest。运行依赖和锁文件均沿用项目版本。[CloudDrive2 官方协议](https://www.clouddrive2.com/api/clouddrive.proto)

新增存储只在显式调用时建立，包括 Peach 侧每请求一份提交意图、一份完成证据及远端隔离目录；它们用于停机恢复及区分同号同哈希旧成品。没有迁移现有账本。任务结束后保留来源证据、远端目录及 A/GARDEN 本地备份。正式运行前须确认私有暂存位置与保留容量。提交意图已写入、云端却始终没有唯一记录时，请求留待人工核对；不以再次投递来消除不确定性。

## 离线验收

- 跨仓用例通过现有 `merge_watcher`、日常选源及事务驱动真实 gRPC 和 HTTP 客户端。回环服务中预置同编号历史文件，四次日常调用分别经历提交、运行、完成替换与回滚后再次扫描。云端只收到一次原样磁链，替换和回滚后均校验全文件 SHA-256。选择、下载、移入最终路径都由代码执行。
- Peach 按请求丢掉提交回执，重建 DownloadService 后从磁盘恢复，只读找回绑定任务。并发两次认领只产生一次提交。已存在的专属目录、错误父 ID、错误完成对象、相互冲突的哈希、歧义记录、枚举半途出错、总大小不符、完成后成员 ID 被换、短读、等长错内容和外部链接均被拒绝。
- 第一轮回归继续覆盖两个候选论坛帖、多个正片、本地同号歧义、原片/qB 占用、未知回执、被人工更动的目标，以及交换前后中断恢复。双进程用例用两段不同的 FFmpeg 合成 MP4，把主片大小阈值临时调低；第一轮真实大小阈值用例一起复跑。
- 三次使用 Peach 真实迁移和扫描逻辑，核对同一来源与相对路径上的资产 ID、播放次数 3、最后播放时间和播放事件 ID、关联资产、位置 61.5 秒。证明范围是此路径下的原位替换与回滚。NAS 挂载、真实播放器及字幕画面仍需现场验收。

| 仓库检查 | 结果 |
|---|---|
| A/GARDEN 定向 | `python3 -m unittest -v test_peach_replacement_integration test_replace_cn_cloud test_replace_chinese_daily test_replace_chinese test_p115_offline test_cloud_queue`，66 项通过，显式指向本轮 Peach 隔离树。 |
| A/GARDEN 第 1 层 | `bash scripts/check.sh --layer 1` 退出 1。Python 发现 489 项，477 项通过，12 项跳过；语法和前端构建通过。另跑 `npm test` 28/28。对照 lockfile 后使用临时前端依赖副本。Go vet 缺 `github.com/mattn/go-sqlite3@v1.14.28`，GOPROXY=off；本机模块缓存只有锁文件，还没有模块源码。Go test 未执行。 |
| Peach 定向 | `UV_OFFLINE=1 bash scripts/test.sh auto --focus test_downloads_replacement --focus test_downloads_clouddrive --focus test_clouddrive_proxy`，44 项通过。另用同一入口覆盖全部 test_downloads*.py、test_web_downloads 和 test_clouddrive_proxy，共 354 项，353 项通过，1 项跳过。测试起本机回环 gRPC 与 HTTP，不接触真实云盘。 |
| Peach 自动选域 | 最终 `UV_OFFLINE=1 bash scripts/test.sh auto` 退出 1。选中 5 域 190 个文件，复用 467 个已验证单元，复跑 79 个单元。常规 16 片中 14 片通过，18 个失败用例单独重跑仍失败：17 个 test_web_js 均缺锁定的 i18next，另一项是 v0.58.0 旧客户端读取发布包时缺 followSecrets 的翻译键，在未修改的相同基线独立复现。离线 npm ci 缺 ws 8.21.3 缓存，主检出的依赖版本与此锁文件不同。先前后端文案检查指出适配器带有 29 条中文字面量，已换成稳定的故障码；该项在最终综合检查通过，另与 CloudDrive2 等定向合跑 65/65。 |
| 补丁 | 两个补丁均在临时目录通过 git apply 检查、应用并逐文件与工作树比对。两仓 git diff --check 通过。 |

复现跨仓测试时，将 `PEACH_TEST_CHECKOUT` 和 `PEACH_REPLACEMENT_TEST_TREE` 都设为本轮 Peach 工作树的绝对路径；该树需有依照 uv.lock 同步的 .venv，主机需有 ffmpeg、ffprobe。首次使用限制外连的 macOS sandbox-exec 包装运行 Peach 定向测试时，系统也拒绝了回环 gRPC；后续通过仓库测试入口和限定 127.0.0.1 的替身完成验证。所有媒体、下载设置、凭据替身、任务状态及 Peach 账本均为测试临时数据。

## 交付与复放

A/GARDEN 基线 `ac61fa7113e000763b56cfd99360472a2fc41a17`。Peach 基线 `3832aeb2d09366e912aabacfa7f8947a2485e6b1`。Peach 官方工作树脚本创建时会按时间触发全局 prune 并设置 Git hooks。为保护主检出和其他已登记的树，先做本地无硬链接独立克隆，再在该克隆内运行 `scripts/agent_worktree.py create --agent codex --task replace-cn-115`。实际 Peach 工位为 `outputs/issue36-peach/peach-worktrees/codex-replace-cn-115`，原 Peach 主检出复核为干净。两仓均未提交、推送或部署。

| 补丁与顺序 | 文件数 | SHA-256 |
|---|---:|---|
| A/GARDEN 先应用原件 [第一轮源码补丁](../outputs/replace-cn-115-source.patch) | 8 | `3b51be66da4b176f9271baa459a7a6489b32a40fc6d6b2a15ec13f5ec50e9623` |
| A/GARDEN 再应用 [第二轮增量](../outputs/replace-cn-115-ag-round2.patch) | 3 | `07da26503dd25d3aae30ec319fd975d04670884f721565e36d770018254a8934` |
| Peach 在上述基线上应用 [服务端补丁](../outputs/replace-cn-115-peach.patch) | 9 | `79fb685272179de0e7c36333783e65fb8dc9199a88f56439203d1058a3794d50` |

第一轮报告和补丁原件保留。A/GARDEN 两份补丁收录源码和测试；本报告、交接说明及更新日志在当前工位。Peach 补丁包含协议说明、实现和测试。可在相应隔离检出依次执行 `git apply --check <补丁>` 和 `git apply <补丁>`。

## 上线前需决定与验收的事项

1. **确定窄授权通道的部署位置。** Peach 的 `routes_avgarden.py` 是由 Peach 向 A/GARDEN 转发的白名单路由。反向的 A/GARDEN Worker 缺少可独立认证、只允许本项提交／查状态／读取指定对象的服务身份。Peach 的网页会话或开放模式不能证明调用者是此 Worker。最小决策是是否授权两服务使用专属私有通道，并给出可验证的访问主体、可达范围和启动位置。若实际为同宿主的两个容器，可优先评估只让这两个容器访问的 Unix socket，以及限定调用方身份和三个操作所需的最小挂载变更；这项部署决策尚待批准。当前默认启动方式未连接此适配器。
2. 用经授权的实际 115 挂载验收一次独立样本，确认 CreateFolder 返回肯定的新建结果，离线列表准确返回 parentId、fileId 和完成字节数，目录全量列出单一完成根，正片对象具有 SHA-1；同源读取返回确定长度且内容相符。丢回执时需在同一目录恢复，旧同哈希任务不能被归入本次。若实际接口省略必要字段，维持暂停并记录缺失字段。
3. 核实 NAS 的库外暂存及备份容量、权限、原子替换和目录同步语义，以及其他写入者的互斥。在同一 Peach 来源、同一最终路径做授权样本的替换、重新扫描、播放和回滚，确认观看事件、访问权限、字幕内容、普通下载和在途 qB 均符合预期。
