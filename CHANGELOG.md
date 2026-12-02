# Changelog

本文件记录本地功能变更。新功能先写入 `Unreleased`；提交、推送和部署须经 Vigo 明确授权（见 `AGENTS.md`「Git 与 Changelog 规则」），高风险改动仍需先确认。

当本文件过长时，将较早的已发布条目移动到 `docs/changelog-archive/`，这里只保留近期记录和归档链接。

## Unreleased

- 直连新请求成功换版后核对正片摘要、中文标记和来源。按原回执绑定逐项清理 115 请求目录及本地临时原片，最后保留新版正片、正式旁车与 journal。身份变化时停止并报告；中断可从上一个已确认的删除操作继续。既有账本及方案 A 保持原样。

- 直连 115 换版的磁链提交改为走 CloudDrive2 gRPC（`AddOfflineFiles`），不再读取或依赖 A/GARDEN 自己的 115 Cookie（`src/p115_offline.py` / `/db/p115_config.json`）。提交前校验专用目录（如 `/115open/中文换版`）的离线下载与管理能力、大小写同名冲突与单条磁链格式，落盘 `cloud-folder.json` 后单次提交且不泄露远端原文或凭据；同步更新运维文档明确令牌需含 `allow_add_offline_download` 权限。

- 直连 115 换版补齐三项本地安全校验与限速：跨挂载换版复制按 24 MiB/s 限速并每约 15 秒探测 Server，不健康时清理未提交 `.part` 并保留暂存与备份供下轮续做（回滚跨挂载复制同样限速且不阻塞恢复）；交换前分块限速校验原片与备份 SHA-256 并持久化 `backup_sha256`，内容不一致拒绝换版并保持原片不动；确认安装前对安装路径限速回读核对回执 SHA-1/SHA-256，不符时通过 `rolling_back` 自动恢复原片。同步更新运维文档与交接，明确直连工作区（`data2/.avgarden-direct115-live`）与令牌须位于 `owner-keeper` 挂载根之外、Compose 保护、回滚入口及观察期备份保留策略。

- Mac 部署保留 NAS 现役 Compose 文件和带回滚标签的旧镜像。

- 直连 115 完成取件后会记录已校验的暂存件。确定性换版拒绝进入终态并保留原因。旧片备份按 24 MiB/s 限速，Server 不健康时保留暂存件供下轮继续。

- 直连 115 取件限速 24 MiB/s，Server 健康探测失败后延至下次轮询。每日换版继续合并已有 qB 中文任务并执行 Weekly 补量，换版前检查视频流，新增直连回滚命令。

- 修复直连 115 回滚时残留中文字幕标记和来源记录的问题。回滚恢复换版前的旁车文件状态，同一请求可重复回滚确认。

- 新增默认关闭的 A/GARDEN 直连 115 中文换版。原定时任务每天扫描中文板前三页，最多换一部。用 CloudDrive2 核对完成回执和正片，保留旧片备份。

- 修复 115 回执仅含 SHA-1 时每日中文换版误判文件与原片相同的问题，保留取件时的字节数和 SHA-1 校验。

- 每日 115 取件支持 `REPLACE_CN_HEALTH_URL` 健康探测：Server 探测超时或非 200 时暂停取回文件与发布交接，恢复后自动继续。

- 每日 115 中文换版凭 forum-103 请求的完成回执、精确文件和长度执行。保留传输过程校验和路径身份检查，取消整片解码及单独整文件重读，取件与离线安装按部串行。

- 每日 115 取件支持随提交重读的番号跳过名单，无回执请求超时后保留番号登记并释放当天取件额度。

- root 写入取件门禁文件时按 `REPLACE_CN_GUARD_GID` 立即设置属组，使取件服务可以直接读取新文件。

- 库内中文换版识别 `-UC` 和 `UC` 中文标记。每日 115 作业可换版带同号 `-U` 伴随目录的原版，验证并删除备份后按交接身份逐文件清理伴随目录，完成回执列出已删目录。已有中文和其他同号歧义组合仍跳过。可临时设置 `REPLACE_CN_BACKFILL_SINCE` 按发帖日补扫 forum-103。

- 每日 115 中文换版由只读取件和离线安装两服务完成，默认扫描 forum-103 前三页、每天最多换一部。保留原片权限和时间，换版验证失败自动恢复，成功后立即删除备份并发布完成记录。

- 单样本取件按审批番号检查普通队列，仅允许目标的已完成或失败历史，队列缺失或格式异常时拒绝取件。

- 单样本换版拆为非 root 只读取件和隔离的零能力 root 安装，通过核验交接件实现 zfuse 同路径换版与按请求回滚。交接使用取件自身的非零 GID，安装通过该附加组读取。备份和交换复制保留时间与权限，由 ZSpace 重新索引新文件。

- 新增默认关闭的单样本换版验收命令，按批准的相对路径、原件、磁链及请求号持久限额。

- 库内中文换版可由专用非 root 作业通过 Peach 私有 Unix socket 调度。默认关闭，切换后旧入口仅处理既有 qB 在途任务。作业先核验目标属主、目录和备份能力，绑定原磁链与请求，只读恢复不确定回执。支持同路径替换、来源登记及按请求号回滚。

- Fix forum-103 list post dates: read the author column only (`title` for recent posts, plain text such as `2026-10-05` for older ones). Posts older than a week used to take the last-reply date or today, so a `CHINESE_FORUM_BACKFILL_SINCE` backfill never reached its stop date (a dry run paged 3651 pages over 34 hours). Listing also stops after 3 consecutive pages without new codes, since the site repeats its last page.

- 按 Vigo 2026-11-16 的决定，标题/文本翻译锁定只用 DeepSeek；服务端拒绝 `mode=auto`，旧模式和环境变量均不能启用中继。Weekly、详情回填和自愈探测移除中继分支；旧 base/key/model 仅兼容保存并明确标注不生效，补充离线替身回归测试。
- Restore daily library Chinese replacement scanning lost since the 2026-08-13 scrape-pipeline change: merge first, scan forum-103, then add exact missing-Chinese hits, with daily completion/retry and ReplaceCN counters. Allow completed original qB tasks backed by valid local video through the existing superseded-task pause path while retaining active/Chinese duplicate guards. Add strict `CHINESE_FORUM_BACKFILL_SINCE` post-date backfill, read-only dry-run targets/counts, and per-request shared 31/60-second forum slots.

- Restrict `/file/` to exclude skipped media roots and `incomplete`, checking both requested and resolved directory names while preserving Weekly/online artwork and video Range access; Weekly, genre browsing, and online search now show locally downloaded main videos ahead of `submitted_to_115` history, with other queue-state priorities unchanged.
- `tools/build_identity.sh` pins `LC_ALL=C`, so `tree_hash` no longer depends on the caller's locale (a zh_CN terminal and a C shell produced different hashes for the same tree and `check_version.sh` reported a false mismatch).
- Audit fixes: bake the real `BUILD_INFO.json` into the server image (`COPY VERSION BUILD_INFO.jso[n]`) so rebuilt containers keep `tree_hash`; `tools/build_identity.sh` now fails with the unreadable path on stderr instead of hashing a partial tree, and `check_version.sh --nas-tree` shows the remote stderr plus a permission hint; weekly artwork never hands a local `/file/` cover to the downloader (logs one skip per code per process); Worker loop errors back off 30s doubling to 10 minutes and reset on recovery, with log failures tolerated; the home status bar shows the real failure message (truncated, full text in the tooltip).
- Daily-recommendation items now use the magnet stored in `weekly.json` directly (read-only, `normalize_video_id` match) instead of re-searching 98tang; items missing from `weekly.json`, without a magnet, or entered manually still go through the unified download-source chain. `/api/resolve/` is unchanged.

- Reorganize `AGENTS.md` into a compact index, preserving existing rules in linked product, Weekly, frontend, operations, and verification documents; retain explicit approval requirements and existing handoff paths.

- Add `scripts/check.sh` for layered local verification and optional read-only NAS version/API/container checks, with `--quick`, PASS/FAIL/SKIP logs, machine-readable exit codes, and offline fixture tests. Page acceptance remains manual; missing tools are skipped and Go dependency downloads are disabled.

- Report `has_nfo` instead of `no_folder` in title-translation jobs when an eligible matching media folder already contains NFO metadata. Check existing-NFO folders only after a missing-folder lookup, keep these items skipped even with `force`, and preserve the error kind across restarts without exposing titles.

- Add asynchronous GET/POST `/api/title-translate` for batches of up to 50 code/title pairs with optional forced translation. Reuse the title-only NFO writer without overwriting existing NFOs; persist atomic job progress, classify failures without exposing titles or provider errors, stop remaining requests on auth/quota/config failures, and mark interrupted jobs after restart. Enforce exact routes, JSON POST bodies and a 64 KiB limit in the Go/Queue API path. Include the job module and title writer in the worker image, keep both deployment hot-copy lists aligned (including the existing maintenance-directory copy), and register the job module in both worker identity lists.

- Harden Chinese-title validation against translation refusals and explanatory wrappers, including `Unable to translate`, Chinese refusal prefixes, and `Translation:`. Normalize full-width text, remove invisible controls, and ignore leading presentation punctuation and wrapped codes for checking only. Keep matching at the body start so quoted refusal words in normal title text remain valid. Offline regression tests verify provider fallback; the blacklist cannot identify every possible refusal.

- Add runtime relay translation settings via GET/POST `/api/translate-settings`, with atomic private storage, environment fallback, validated input, credential-free responses and base-change key clearing. Require Base URL in the same request when saving a nonempty key; never copy environment credentials into saved drafts. Return `complete` and an explanatory hint for incomplete drafts, and preserve public base/model text without secret-suffix masking. Add translation source `mode` (`auto` by default or `deepseek` only), expose `relay_enabled`, and skip relay settings/environment fallback entirely in DeepSeek-only mode while retaining saved relay credentials for switching back. Reject query strings, fragments and private literal hosts/localhost unless `TRANSLATE_ALLOW_PRIVATE_BASE=1` or `true`; validation performs no DNS lookup, so DNS rebinding remains a risk. The unauthenticated LAN API still permits settings changes/key clearing. Weekly translation, backfill and health probes reload saved settings on each call and share a redirect-refusing HTTP opener, including DeepSeek requests. Allow settings GET requests without a JSON Content-Type while retaining POST type validation and the 4 KiB body limit for both methods. Bound settings body reads to 10 seconds and include the new module in worker image, hot-copy and identity lists. Share a 2048-token translation budget and reject non-stop completion reasons so truncated output is never accepted; keep health probes at 4 tokens.

- Add `translate_media_titles.py --create-missing --titles-json PATH` to use a validated offline code-to-title JSON instead of fetching pages. Match numeric-prefixed codes before the existing cleaner fallback, handle version suffixes, and retain the matched code in translated titles and NFO filenames. Strip one matching leading code from translation output before adding the selected code, accepting both raw and cleaned codes with colon, whitespace, or hyphen separators; preserve codes within the title body and skip empty or non-Chinese results. Translate only when needed, preserve already translated titles verbatim, and create NFOs containing only title fields plus `<generator>avgarden-title-only/1</generator>`. Both creation paths place the marker after optional `originaltitle` and before other metadata; existing-NFO rewrites never add it. Dry-run reports missing titles and no-translation candidates without network requests or writes.

- Fix NFO title detection so translated Chinese titles ending in Japanese actor names are skipped. After removing the code and trailing actor, two or more hiragana now trigger translation even in Han-heavy Japanese titles; otherwise retain the existing Han/kana ratio rule. Preserve Chinese translations containing katakana series names or a single hiragana; short Japanese titles such as NIMA-083 with only one hiragana remain a known false negative. Add manual `translate_media_titles.py --create-missing` with offline dry-run and opt-in, rate-limited creation of minimal title-only NFOs; never download artwork or overwrite folders containing any NFO. New NFOs use permissions `0644` so non-root readers can access them; in-place rewrites preserve the existing file permissions. Add a metadata-only scraper entry point without changing the existing scrape pipeline.

- Keep the legacy web UI enabled by default; explicitly set `AVGARDEN_WEB_UI=off` to return uncached 404 responses for UI routes while preserving API and file access, including `/api/version`.

- Add read-only `GET /api/resolve/<code>` to return the selected magnet or stream source without creating queue tasks or submitting cloud downloads. Reuse the existing source-selection rules, cache, and search pacing unchanged.

- Keep Weekly details open after saving actor/tag blocks so multiple choices can be made. Show saved choices, require explicit completion or a departure confirmation before removing the current title, and continue within the original filtered browsing order.

- Separate product-specific nicknames, age/job profiles, and DMM amateur credits from actress identities. Preserve them as plain performer descriptions without actor favorite/block/navigation controls; keep formal credits and reject new profile labels in actor preference APIs. New MGS metadata also repairs previously stripped nicknames without guessing a person's identity.
- Keep short given names inferred only from a title as unconfirmed product descriptions; explicit structured actress credits remain valid even when their stage name is short.
- Treat generic cast categories such as personal filming and couples as product descriptions as well, rather than actor identities.

- Preserve media-directory date anchors through metadata scraping and Chinese merges, record first local download completions independently, and restore registered dates during existing health checks. Add a signed, reversible directory-date repair tool with explicit download/release provenance; video-file timestamps stay intact.

- Load Weekly detail previews immediately instead of waiting for the browser's lazy-loading trigger, reducing blank preview tiles after detail navigation.

- Fit full transfer-channel labels in the activity rail without overlapping video IDs, keep cloud submissions under the “active tasks” heading, and prefer actual local transfers in the highlighted task when both lanes are running.

- Let 115 jobs submit through an independent serial lane in Queue API while local/qB/online-stream downloads continue. Queue registration publishes the channel before either consumer can claim it; lifecycle checks protect cancellation/re-addition, and in-flight remote submissions retain their result instead of disappearing mid-request. Existing per-code duplicate protection and shared source/search pacing remain in force.
- Display the actual qB, online-stream, or 115 channel throughout download status; show cloud resolution/submission separately, surface real failure reasons, and restore retry controls for failed details. Growing-TS duration probes now use a two-second deadline and a shared 30-second cache so queue polling no longer routinely exceeds the Go proxy deadline.

- Synced the existing NAS hotfix that reuses the short-lived 98堂 safe-gate session across Worker processes; this preserves the already-running SSL recovery improvement during subsequent deployments.

- Fixed false 115 Cookie warnings when cloud-download controls are disabled; valid Cookies now remain healthy and explicitly show that the feature is off. Activity failure records expire against the current NAS clock and display their daily snapshot time.
- Scaled unwatched Chinese-link follow-up timeouts to the candidate count, with one supervisor for manual and scheduled runs, child cleanup on expiry, and actual SSL/timeout reasons plus timeout progress in activity logs. The shared 31/60-second search pacing and download selection rules are unchanged.

- Reuse the Weekly list for one minute when returning from details, while refreshing watched/favorite state and invalidating the list immediately after preference changes or successful queue additions. Ordinary detail status checks leave the list cache intact.
- Clarified Weekly and download browsing: show tab counts and retryable load errors, keep partial search results and include tags, make preview and card actions keyboard/touch accessible, prioritize metadata on narrow detail screens, and keep qB/115 controls compact below it. Download management now separates cloud submissions, recent failures, and verified local completions; unknown progress is shown as indeterminate and local links use the real detail route.
- Added durable removal for blocked actresses, genres, keywords, and favorite actresses. Settings now uses explicit DELETE requests, reports save failures, keeps each list beside its tab, and the server refreshes folded actress lookups immediately after changes.
- Made queue deletion fail closed when qB is unavailable, a matching task is active, or removal fails; explicit file deletion now validates the exact query and media directory before touching files. Completion follow-ups retry failed writes, old completions stay out of the one-week view, qB outages preserve registrations, 115 submissions keep their own terminal state, and prolonged qB status failures no longer hold the Worker indefinitely.
- Removed the redundant “看预览图” jump link from Weekly details; preview images remain directly below the metadata.
- Added daily recommendation filters for browsing state, subtitles, actors and favorites, tags, duration, release date, and local availability, with the filtered order carried into detail browsing. Existing watched records remain browsed records. Removed the extra want-to-watch and not-interested choices and restored qB/115 controls below the metadata; legacy intent fields remain readable, but new choices cannot be created.
- Removed the retired 115-sync-to-library linker from the launcher, self-healer, deployment hot-copy list, and Compose configuration. 115 cloud downloads remain available when explicitly selected, but their external sync directory is no longer exposed as local A/GARDEN media.
- Excluded the existing external 115 sync directory from the local media cache and queue-status index, so it is never traversed as part of A/GARDEN library scans.

### Added

- Made `POST /api/queue` end-to-end idempotent and removed the handler-wide queue lock from GET/POST. Each add now carries a `request_id` (generated once per logical add in the UI, reused by every retry, forwarded verbatim by the Go proxy) and the first result is persisted atomically in `queue_idempotency.json`, so a replayed `request_id` returns `already_accepted` without appending the queue, rewriting the target or creating another task. In-flight de-duplication now considers `download_queue.txt`, `current_download.txt`, active `queue_state.json` rows and recently accepted requests, which closes the "worker already popped the code" window, and a cross-channel add for an in-flight code is rejected with `409 already_in_flight` instead of silently overwriting `download_targets.json`. `POST /api/queue` no longer performs any external I/O (no 115 probe, no qB login/`torrents/info`, no `du`/`os.walk`); downstream availability is discovered by the worker. `GET /api/queue` was split into snapshot / unlocked slow work / revalidated commit phases with a single `torrents/info` fetch per request, so a slow qB call no longer holds `queue_state_lock`. Worker serial processing, the Go 15s timeout, qB session handling and DELETE semantics are unchanged.

- Added queue timeout observability so the next Go 15s `/api/queue` timeout can be attributed to a specific stage. The Go queue proxy stamps every proxied request with an `X-Request-ID` (reused when already present) and logs `httptrace` phases (`dns_ms`, `connect_ms`, `conns`, `gotconn_ms`, `write_ms`, `ttfb_ms`, `total_ms`, status, error) including partial phases on failure. `queue_api` reads the same id, echoes it back, and logs one `[req]` line with `lock_wait_ms` / `lock_hold_ms` / `handler_ms` / `response_write_ms` / `total_ms` plus `[lock]`, `[flock]`, `[qb]` (per caller, login vs API time) and `[slow]` lines for slow local operations. Default threshold is 500ms (`QUEUE_ACCESS_LOG_MS`, `QUEUE_PROXY_LOG_MS`); `QUEUE_ACCESS_LOG=all` or `AVGARDEN_QUEUE_TRACE=1` logs every request. Diagnostics only: queue timeouts, lock scope and behaviour, worker, qB session handling and deployment are unchanged.

### Fixed

- Hardened Weekly title translation so actress stripping no longer eats closing punctuation, the translator retries with both cleaned and raw titles, and obvious refusal text cannot pass as `titleZh`; this closes the remaining “looks like translated but is actually missing” cases.
- Added relay-to-DeepSeek fallback for title translation so relay-side 403/forbidden replies no longer leave Weekly/search/media titles untranslated; the same fallback chain now backs the worker, online search, and media-title backfill paths.
- Rejected translation-service refusal text and other non-Chinese `titleZh` values across Weekly, online search, local media scrape, and display filtering. Recognize Japanese, English and Chinese refusal prefixes with case/width folding, and reject kana ratios above 35% of kana plus Han while preserving Chinese titles with Japanese series/actress names. Japanese relay refusals now reach the existing fallback provider instead of becoming translated titles or NFO text; existing short Chinese titles remain valid.
- Hardened media replacement and download state handling: single-file torrents can never delete the media root, completed output moves refuse overwrites, optional scraper fields no longer abort metadata generation, watched-state reads use the canonical locked store, and database/status/current-download failures no longer masquerade as missing media or lose concurrent updates.
- Removed the built-in qBittorrent weak password fallback across Python, Go, health checks, and the example Compose file; deployments must provide `QBITTORRENT_PASSWORD` explicitly.
- Online code search now uses the same MGS, DMM, javdatabase, and artwork fallback chain as Weekly details instead of failing immediately when JavBus has no page; metadata and artwork results survive temporary download-source lookup errors, and the route has enough time to finish the rate-limited source chain.
- Unified Weekly, genre, search, and detail title display so incomplete `titleZh` values no longer hide the complete source title.
- Fixed the Worker container entrypoint to use the bundled virtualenv Python, which contains the project's runtime dependencies; the system Python could fail at startup with missing modules such as `curl_cffi`.
- Fixed title translation routing and status reporting: configured OpenAI-compatible GPT relays now take priority over DeepSeek for Weekly and NFO titles, health probes check the active provider, and the dashboard refreshes version identity from `/api/version` instead of showing a stale health snapshot as "version behind".
- Fixed runtime health and queue drift handling: transient 98堂 probe failures no longer alert immediately, stale recovered processing rows are removed, active qB tasks are re-registered, 115 Cookie probes use a short cache and invalidate failed credentials, and the UI now shows concise actionable status messages.
- Fixed online search and deployment edge cases: missing online titles can fall back to source listings, searches have a bounded wait, qB tasks survive Worker shutdowns, and hot-patched Worker files are injected after service recreation.
- Fixed Worker hot deployments so Weekly translation scripts are copied into the running container before restart.
- Fixed slow dashboard loading: added gzip compression middleware to Go server, reducing 240KB JS payload to ~60KB and improving frontend load time from 3.4s to under 1s on local network.
- Fixed undefined `scrapeStatusHandler` route that caused server build failures after gzip optimization was added.
- Fixed duplicate Chinese downloads in `replace_chinese.py`: now checks queue and qBittorrent for any version of the video ID (not just Chinese-marked tasks) before adding Chinese replacements. When a video ID already exists in the system, its Weekly entry magnet is updated if unwatched, preventing redundant downloads while keeping the recommendation list current.
- Fixed concurrent write race condition in `queue_state.json`: added file-level locking (`fcntl.flock`) across Queue API, Worker, and Launcher to prevent state corruption when multiple processes modify the queue simultaneously.
- Fixed path traversal vulnerability in Python file operations: now use `os.path.realpath()` to resolve symlinks before validation, matching Go's `filepath.EvalSymlinks` security posture.
- Fixed qBittorrent file deletion safety: added pre-deletion checks to verify target paths are within `SAVE_PATH`, task status allows deletion (not seeding/checking), and file references are logged for audit trails.
- Fixed resource leak in HTTP responses: now explicitly close all `urllib.request` response objects to prevent file descriptor exhaustion under high-frequency qBittorrent API calls.
- Fixed worker magnet timeout handling: reduced metadata timeout from 120s to 60s, no-speed stall detection from 30min to 10min, and return torrent hash during `MAGNET_PENDING` for retry cleanup.
- Fixed memory leak in speed cache: added LRU eviction (max 10,000 entries) to `_speed_cache` in `queue_api.py`, which previously grew unbounded with one entry per video ID.
- Fixed queue state sync detection: added reverse-orphan detection in `heal_runner.py` to find qBittorrent tasks with `AV_GARDEN` category but missing from `queue_state.json`, and auto-register them during heal runs.
- Fixed 98堂 search rate-limit handling: when forum search detects "30秒" throttle message, mark rate-limited state and extend next search slot interval to 60s to avoid consecutive limit hits.
- Fixed verbose logging: made `queue_api.py` history list details conditional on `DEBUG=1` environment variable; default mode now logs only item count, not full code arrays.
- Fixed javdatabase artwork access and low-resolution MGS covers: route `javdatabase.com` through the mihomo Japan group, reject MGS covers below 300x400, and fall through to DMM for a clearer candidate.
- Fixed preview lightbox image context menus: right-clicking a preview now targets the image itself, restoring the browser's native copy and save image actions.
- Fixed Chinese subtitle merge cleanup: now remove the torrent download directory (e.g., `MNGS-071-U`) after merging to target directory (e.g., `MNGS-071`), preventing duplicate folder remnants with metadata but no video files.

### Changed

- Manual and scheduled Weekly scrapes now share one observable pipeline: `weekly_updater.py` is followed only by exact 98堂 Chinese-magnet refill for unwatched entries, with shared 31/60-second search throttling and live phase/progress in the pink-white UI. This follow-up only updates approved fields in `weekly.json`; it does not create qB/115 tasks, run library replacement, or modify media files.
- Removed an unused Go Feishu test handler and obsolete local deployment/test backup files; the existing Worker notification path remains the single Feishu integration.
- Changed `deploy.sh` password handling: use `sshpass -e` (reads `SSHPASS` env var) instead of `-p` CLI argument to avoid exposing password in process lists.
- Changed Docker build output: deployment now buffers build logs to temporary NAS file, printing only summary on success and tail on failure, avoiding long BuildKit output transmission.

### Added

- Added Mac↔NAS version identity checks: `tools/build_identity.sh` fingerprints deploy-relevant sources (`tree_hash` + git_sha), `./check_version.sh` compares local identity to live `/api/version`, and `deploy.sh` writes `BUILD_INFO.json` then `docker cp`s it into the running server so drift is visible before the next edit/sync.
- Added NAS-local `deploy_local.sh` and Hermes skill `skills/avgarden-deploy` for Feishu/outside deploy without Mac rsync or sshpass (`server`/`worker`/`all`, optional `AVGARDEN_HOT=1` worker hot patch, identity inject).
- Split version identity into `tree_hash_server` / `tree_hash_worker` (plus combined `tree_hash`); `check_version.sh` reports per-side MATCH/MISMATCH; `git_dirty` only considers fingerprint paths; `/api/version` passes through all BUILD_INFO fields.
- Added one shared manual-download source resolver for online search, queue additions, and Worker consumption. It caches the verified result under `/db` so search-to-download never repeats the 98堂/Sukebei lookup, while abandoned one-time searches still clean up their source cache.
- Added guarded daily Weekly retention at 04:30: unviewed entries stay indefinitely, watched entries and their Weekly artwork expire after 30 days, and every run writes and revalidates an exact manifest plus compressed JSON backups.
- Added metadata-first blocking in the Weekly updater. Items matching blocked actresses, genres, keywords, or the existing age filter are recorded as watched, kept metadata-only for 30 days, and never request artwork, magnets, or title translation.
- Added a separate dry-run-first Weekly artwork maintenance command that only selects unreferenced directories older than 30 days by default, validates direct-child paths and signatures again at apply time, and backs up the current Weekly index before deletion.
- Added a guarded NAS storage-maintenance command that first writes an exact JSON manifest, verifies file signatures and live qB state, backs up Weekly/watched/config/database state, and only then performs approved cleanup with `deleteFiles=false` for qB records.
- Added settings-page actress blocking by video ID: resolve Japanese actress names from the local media-library NFO first, fall back to MGS then DMM, require explicit selection for multi-actress titles, and match known rename aliases such as `河北彩花` / `河北彩伽` without confusing translated title text for actress metadata.
- Added exact DMM all-category search after the existing javdatabase and MGS sources, covering both mono DVD CIDs and digital products while rejecting similar codes and `NOW PRINTING` placeholders. DMM GraphQL now reads standard and amateur actress fields; when the search page misses a product, likely CIDs are queried in one batch and accepted only after exact `makerContentId` verification. Unknown maker prefixes can use javdatabase's exact `Content ID` as a resolver without blind CDN probing.
- Switched daily recommendation **list** source to 98堂 `forum-37` (`WEEKLY_FORUM_FID=37`, default 3 pages via `WEEKLY_MAX_PAGES`); Chinese daily remains `forum-103` with 2 pages. JavBus list available via `WEEKLY_LIST_SOURCE=javbus`.
- Cover/preview pipeline (`artwork.py`): **javdatabase** (`javdatabase.py`) → **MGS product images** → **DMM exact GraphQL/CDN** → the item's already-known forum attachments → item URLs. JavBus request code remains available but is currently excluded from active candidates.
- SOAV-style metadata enrich (`enrich.py`, `genre_zh.py`): MGS table fields → exact DMM metadata → exact javdatabase page fallback → artwork download; source-native Japanese/English genres are aligned through `genre_zh` (NTR kept).
- `plwt_art_backfill.py`: bulk cover/fanart fill; default **`BACKFILL_UNWATCHED_ONLY=1`** scopes to frontend 未看 (`/api/weekly` − watched − queue − downloaded), not full `weekly.json`.
- Added Chinese-subtitle forum backfill/daily modes in `replace_chinese.py`: scan local NFO premiered dates, list `forum-103` (stop at earliest work date for one-time `CHINESE_FORUM_BACKFILL=1`, or only 2 pages daily), open matching threads only for library items still missing Chinese, and pull in-post magnets into qB.
- Added a Chinese-subtitle Discuz list source (`src/weekly/chinese_forum.py` + `tools/maintenance/chinese_forum_updater.py`): passes the site `_safe` gate once, reuses the session, paginates `forum-103` list pages only (no thread visits), extracts codes/titles with polite page delays, and writes local verification output under `work/chinese_scrape/`.
- Added a full repository, deployment-tree, and Weekly-cache audit under `docs/`, including exact cleanup boundaries and deferred correctness/security findings.

### Changed

- Reduced NAS deployment work by comparing staged and deployed source before building: Worker-only and Server-only changes now build/recreate only their affected Compose service, documentation-only syncs skip container restarts, unknown runtime paths safely rebuild both services, and an explicit service override remains available. Worker runtime source is copied into one Docker layer, while remote build output is buffered to a temporary NAS log to prevent long BuildKit output from stalling the deployment channel.
- Unified qB torrent selection across Worker and Chinese replacement downloads: every A/GARDEN entry point now strictly enables only the single largest MP4 above 100 MiB and disables every other file, including additional parts and bundled ads. qB v5 `stop/start` and `stoppedDL`/`stoppedUP` states plus legacy `pause/resume` states are supported.
- Chinese replacements now pause lower-priority same-title tasks, persist an explicit `forum-103` source tag, and only treat source-verified pending tasks as Chinese. After the Chinese video completes and passes validation, superseded qB records and only their exact listed files are removed; qB is never allowed to recursively delete the shared media directory.
- Manual download selection now follows one deterministic chain: exact Chinese `forum-103` result from 98堂; otherwise the largest exact Chinese Sukebei torrent; otherwise the earliest-uploaded exact original Sukebei torrent; otherwise online stream. JavBus, Nyaa, and MissAV are no longer magnet candidates in this path.
- 98堂 exact searches are serialized across processes with a 31-second minimum interval and one query per code, avoiding the site's search-rate limit. Sukebei candidates now carry parsed title, size, upload time, and exact/Chinese flags.
- Made Server and Worker share a locked, atomic watched-state format with an internal manual/blocked reason while preserving the existing `/api/weekly-watched` response. The server is authoritative after browser migration, expired IDs absent from Weekly cannot be restored, online abnormal-search cache retention is 30 days, and routine maintenance records retain 30 days with at least the newest three copies.
- Deployment now records the two previously running A/GARDEN image IDs and removes only those exact images after both replacement containers and the public API pass health checks.
- Moved the Worker and Queue API onto the private Compose network, made the Go server use `http://worker:31473`, added server connection timeouts, and changed deployment sync to `rsync --delete` with explicit protection for runtime configuration, database, and logs.
- Upgraded Axios to 1.18.1, Vue to 3.5.40, Vite to 6.4.3, PostCSS to 8.5.24, and the overridden `form-data` to 4.0.6; the official npm audit now reports zero vulnerabilities.
- Canonicalize a trailing `V` edition marker to the base video ID across forum ingestion, Python, Go, and Vue (for example `START-612V` → `START-612`) while preserving other meaningful suffix letters; official DMM release dates now replace forum post dates while `postDate` remains intact.
- Genre labels: expand `genre_zh` Chinese map; persist learned src→zh in `/db/genre_zh_memory.json` (read on scrape, write only new keys); enrich always normalizes genres; `plwt_genre_normalize.py` one-shot rewrites weekly.json.
- Genre output **snaps to exact `blocked_genres.txt` spellings** (fold 繁简/中点) so existing block list keeps matching without re-blocking aliases.
- Blocking a genre/actress invalidates weekly API cache and refreshes the detail browse list so matching 未看 titles disappear immediately (not only the current card).
- Title translate: DeepSeek per-title retries with exponential backoff on 429/5xx, multi-pass for leftovers; `plwt_translate_missing.py` one-shot backfill.
- Soften DMM/javdatabase traffic: global request pacing (`DMM_DELAY`, higher `JAVDATABASE_DELAY`), fewer sample/cid/GraphQL probes, fail-streak backoff.
- Queue status: treat qB `queuedDL` as active; resolve codes from torrent **tags** first; keep `queue_state.json` until job is gone from queue/qB (fixes UI「加入下载队列」while already queued). Worker finds magnets by tags/name, not only save_path.
- Reconciled the current handoff, NAS deployment guide, frontend development guide, environment comments, and bundled operations skill with the deployed A/GARDEN runtime and active paths.
- Moved non-runtime recovery and maintenance commands out of the repository root into `tools/maintenance/`, preserving their runnable project-root resolution.
- Replaced sukebei-based Chinese magnet search in `replace_chinese.py` with the Discuz Chinese-subtitle forum; daily launcher path stays `weekly_updater` then `replace_chinese` (default 2 forum list pages).
- Hardened Chinese merge cleanup: after moving the Chinese video in, recursively delete non-Chinese videos and common promo junk in the target folder (no longer skip whole folders just because the directory name ends with `-C` / 中文); also sweep existing library leftovers that already have Chinese but still keep old non-Chinese files.
- Chinese merge now keeps a strict media set only: Chinese main video, `.nfo`, poster/cover, and fanart previews; removes ads, `.url`/`.html`/`.txt`, and other torrent junk.

- Added shared video ID normalization coverage across Vue, Go, and Python for dashed, compact, numeric-leading, FC2, multi-part, numeric-date, and selected special formats.
- Added automated tests for video ID safety, queue file concurrency, tracked-process cancellation, exact qB task removal, Queue API polling, Go blocked-list concurrency, and JSON escaping.
- Added one-time online code search: exact code searches can fetch a JavBus detail, show it in the weekly-card style, reuse download/favorite/block actions, and mark already-local items with a local badge.
- Added temporary online artwork cleanup under `__online__`: online search/detail cache is removed when leaving the online search flow and never written into `weekly.json`.
- Added a `/api/cover/{id}` lookup endpoint that searches local media, current weekly data, and orphaned `__weekly__` cover folders without mutating `weekly.json`.
- Added a local changelog workflow: completed work is recorded here before commit, then waits for manual testing confirmation.
- Added a media-library NFO title backfill script to translate older local titles while preserving original titles.
- Added preview artifacts for the 02 media-hub direction under `design-demos/`.
- Added a visible-unwatched weekly backfill script for filling details, local covers, magnets, and translated titles only for items that pass current filters and are still 未看.
- Moved the NAS deployment root to `/42/docker/AVGARDEN` and updated local deployment guidance to keep future deploys in the Docker app folder.
- Limited normal weekly scraping to JavBus cards marked 今日新種; 昨日新種 can still be included via `WEEKLY_FRESHNESS_MARKERS` for one-off recovery runs.
- Weekly merge now keeps undownloaded recommendations beyond the old 30-day window, so the 未看 pool can continue accumulating until you watch or download them.
- Kept weekly recommendation artwork on full weekly covers instead of generated portrait crops.
- Ordered blocked actresses by newest addition first in settings.
- Replaced remaining project-visible legacy naming with `AVGARDEN`, including local deployment references and archived package naming.
- Restyled the Vue frontend toward the 02 media-hub layout with a left navigation rail, central media workspace, and right activity rail.
- Updated public-facing documentation wording to use more neutral media-library language.

### Removed

- Applied the first reviewed Weekly-retention manifest in production: expired 844 watched Weekly entries and 1,605 watched-state records, removed 1,315 exact expired/blocked artwork directories containing 7,470 files, and released 795.66 MiB while preserving every unexpired/unwatched entry and creating compressed index/state backups.
- Applied the reviewed NAS storage manifests: removed 1,237 unreferenced Weekly artwork directories, 7 sparse residues, 10 metadata-only shells, 6 exact stale files, 160 `missingFiles` and 7 orphan/false-complete qB records with `deleteFiles=false`, releasing 13.47 GiB of allocated space while preserving 1,811 Weekly entries and 2,017 watched records.
- Removed 21 exact stale paths from the NAS deployment tree using a saved JSON manifest, releasing 25,108,415 bytes while preserving runtime configuration, databases, logs, artwork caches, media, and qBittorrent tasks.
- Cleaned the deployed media library while preserving multipart and metadata-only directories: kept five verified high-bitrate copies, removed their five lower-bitrate duplicates, disabled and removed 152 exact-name bundled promo clips, and removed a stale 135 MiB project copy from the weekly cache.
- Removed the rejected 05-07 design exploration artifacts while retaining the adopted 02 direction and the undecided 01/03/04 explorations.
- Removed the remaining implemented design explorations, the unused Tauri CLI dependency, default Vite/Vue assets, the obsolete cron entrypoint, and the assertion-free legacy test script.

### Fixed

- Fixed incomplete Weekly Chinese titles being treated as successful translations. Pure codes, one-character bodies, severely truncated text, and unclosed paired punctuation now remain retryable; the API immediately falls back to the complete source title until a valid translation is stored, source records containing only a code or short performer name no longer consume repeated translation attempts or retain invented translations, and a short CJK title after the code is no longer mistaken for an actress name.
- Fixed Chinese replacement cleanup deleting a qB-open main video while leaving qB at a false 100%. Chinese merges now select and persist the exact qB file index/path/size, validate the completed video with `ffprobe`, standardize it as `{ID}-C.mp4`, protect every healthy qB-owned media directory, never use file timestamps or a stale `.av_garden_chinese` marker alone to decide which main video can be removed, and remove the completed qB task with `deleteFiles=false` so qB cannot recursively delete the media directory.
- Fixed online search and queue addition selecting different torrents by persisting and reusing the server-verified source result. Exact matching rejects longer similar codes, and original selection no longer follows seed count or file size.
- Fixed freshly added tasks disappearing after Worker popped `download_queue.txt`: Worker now writes `current_download.txt` before starting source resolution, Queue API keeps a short registration grace period, and qB duplicate/status checks cover all categories.
- Prevented blocked Weekly entries from repeatedly consuming image, magnet, and translation requests, and removed the old release-date/downloaded merge eviction so entries that have not been watched are not discarded by age.
- Prevented scheduled title repair from rewriting an unchanged `weekly.json`, so no-op runs no longer invalidate reviewed maintenance manifests or churn the 5.5 MB index.
- Excluded active qB downloads from completed-media poster repair even when a nearly finished sparse file temporarily passes the 95% allocation rule, derived the final repair count from execution-time state while still requiring a source for every poster, and made cleanup apply-time activity guards honor numeric-prefix compatibility aliases.
- Added read-only compatibility aliases from shortened qB labels such as `LUXU-1881` and `MIUM-1389` to their numeric-leading media directories, while keeping explicit short-code directories authoritative. Local `CH` subtitle suffixes such as `fns-224ch` now resolve to the base code instead of a false `FNS-224C` variant.
- Preserved real numeric-leading local IDs such as `300MIUM-*` and `259LUXU-*` while stripping only confirmed source prefixes; old shortened detail URLs remain compatible and resolve to the corrected canonical ID.
- Unified Python and Go completion checks on recursive MP4 lookup, a 100 MiB floor, 95% allocated-byte validation, largest-copy selection, and multipart part-one preference. Completed qB tasks without a valid disk file no longer block recovery or appear local.
- Serialized every `weekly.json` writer through one cross-process lock and atomic replacement, and added server-side 24-hour cleanup for abandoned `__online__` search caches.
- Restricted `/file/` requests to one media, Weekly, or online owner directory, rechecked resolved symlinks after opening, and served Range requests from the opened file descriptor.
- Prevented duplicate downloads when qB already has the same code in another category: Worker now checks all qB categories before any online-stream fallback while ignoring broken `missingFiles` / `error` tasks.
- Unified local main-video detection across the media list, detail playback, weekly local index, video status, and failed queue: recursively select MP4 files above 100 MiB with at least 95% allocated data, prefer part 1 for multipart titles, otherwise choose the largest copy, and hide metadata-only or incomplete sparse directories from the library.
- Audited all 228 selected media files with `ffprobe`: 221 are valid; seven incomplete sparse files with missing MP4 indexes are retained for recovery but no longer exposed as playable local media.
- Filled the DMM search-page blind spot with exact batched GraphQL CID lookup, parsed standard AV actresses in addition to amateur profiles, rejected generic empty MGS pages as false metadata hits, and added exact javdatabase metadata plus known-forum artwork fallbacks for the remaining weekly gaps.
- Normalized MGS amateur performer profiles to nickname-only actress labels, repaired existing weekly labels during detail backfill, and limited metadata backfill to genuinely missing fields. Metadata now uses MGS as authoritative when it has genres and falls back to exact DMM product metadata only when MGS genres are absent; progress is saved per item with remaining-field and failure summaries.
- Reduced scheduled cover refreshes from multi-minute CID/sample probing to exact cover-only searches, bounded fallback probes, and 1-3 second pacing. Weekly updater and backfill jobs now share a cross-process lock and unique atomic temp files so they cannot overwrite each other.
- Fixed unsafe queue input handling by separating format recognition from path safety, rejecting control/path characters, and replacing shell-built downloader commands with argument-based subprocess execution.
- Fixed queue deletion so it sends a cross-process cancellation request, terminates tracked online downloader/ffmpeg processes, removes matching tagged qB tasks, and only hides the frontend row after a successful API response.
- Fixed queue and retry state races with locked, atomic queue/JSON writes shared by Queue API, Worker, and Launcher.
- Fixed repeated qB polling by fetching the torrent list once per queue-status request instead of once per queued item.
- Fixed worker image builds on the NAS by using the configured China-accessible Go module proxy and pinning the runtime to Alpine 3.21/Python 3.12 instead of an incompatible moving `latest` image.
- Fixed Go blocked/favorite list concurrent map access, Queue API proxy requests without timeouts, invalid hand-built JSON responses, wildcard CORS credentials, and the hard-coded actress-age year.
- Fixed MGStage-hosted weekly preview image localization by retrying those images direct with MGStage referers, so filtered weekly backfills can save local fanarts instead of failing through the proxy/JavBus referer path.
- Fixed online/weekly exact code normalization so numeric-leading codes such as `300MIUM-1395` are not mistaken for source-prefixed folder names.
- Fixed broken weekly and online-search preview images by downloading JavBus sample images into local `__weekly__` / `__online__` folders, retrying DMM images through the working `.com` image host, returning `/file/...` URLs, and lazily localizing older weekly detail pages when opened.
- Fixed exact code search without a dash so queued weekly items open the weekly detail instead of being replaced by a one-time online result.
- Fixed online search local badges so active queued/downloading items are not treated as completed local media.
- Fixed weekly `downloaded` status so active queue items are not treated as completed just because a partial `.mp4` exists.
- Fixed weekly cache invalidation to include active queue state, preventing stale downloaded flags while a task is still downloading.
- Matched search-result cover cropping to the weekly 未看 list by using the same right-side cover framing and card aspect.
- Fixed one-time online search to reuse the worker `PROXY` setting for JavBus and magnet lookups.
- Fixed Queue API startup to use the worker virtualenv Python, so online search can import the scraper dependencies installed in the worker image.
- Fixed weekly detail queue buttons so a recent queue submission for one code no longer makes another code display as already queued.
- Reduced weekly detail browsing stalls by reusing the detail component, caching weekly data briefly, and saving watched state without blocking page navigation.
- Reset weekly detail cover and preview image nodes when changing items so the previous page's preview images do not remain visible while new images load.
- Warm weekly recommendation cache on server startup so the first browser request after deploy does not pay the full media-index scan cost.
- Refresh low-resolution weekly covers from JavBus detail-page `bigImage` instead of keeping list-page thumbnails enlarged in detail view.
- Added explicit manual weekly scrape start and finish/failure records to system logs.
- Added a one-off page-scan override for weekly scraping so missed recent JavBus cards can be backfilled from deeper paginated pages without changing the daily default.
- Added a `WEEKLY_LIST_ONLY` fast backfill mode so page-based weekly recovery can skip per-title detail fetch, magnet lookup, and translation when only the list-page cards are needed.
- Made weekly detail backfill treat empty actress lists as valid for omnibus/amateur items and report remaining missing fields instead of a vague `unchanged`.
- Fixed weekly detail artwork so it uses the full weekly cover instead of generated portrait poster crops that can cut artwork in half.
- Fixed source-prefixed codes such as `857OMG-032` so metadata scraping and Chinese-subtitle replacement search with `OMG-032` while keeping the original media folder.
- Fixed weekly detail keyboard navigation so arrow-key paging only fires once per press and does not conflict with image lightbox navigation.
- Made local no-backend preview safer by handling non-array `/api/videos` responses and non-JSON weekly/queue preview responses.
- Fixed manual weekly scrape leaving no completion record: `queue_api.py` now spawns a watcher thread that writes `[ManualScrape] 刮削完成/失败/超时` to `av-garden.log`.
- Fixed race condition in `start_weekly_scrape` by adding a lock to prevent concurrent scrape launches.
- Removed redundant qBittorrent API call in `get_download_info` (dead code in else branch).
- Unified `log_write` default `LOG_DIR` to `/app/logs` to match launcher and docker-compose.
- Guarded `existing_ids` in `weekly_updater.py` against missing `id` field (KeyError crash).
- Made `is_recent` in `merge.py` handle multiple date formats (`2026-06-20`, `2026/06/20`, `2026年6月20日`, etc.) instead of crashing; invalid dates now return `False` so stale entries get cleaned.
- Switched Queue API from single-threaded `HTTPServer` to `ThreadingHTTPServer` with a lock on `_speed_cache` to prevent download management page from blocking.
- Tightened `has_active_qb_task` matching to use delimiter boundaries instead of substring containment, preventing false matches like `ABF-361` matching `ABF-3612`.
- Optimized weekly page loading: replaced per-item disk stat with a cached media index (30s TTL), reducing cold-cache load from minutes to ~4s.
- Fixed weekly page re-fetching on tab switch: `activated()` now only loads data on first entry, tab switches use cached items.
- Fixed watched list ordering: server now returns watched IDs sorted by `watched_at` descending; frontend preserves this order instead of falling back to alphabetical sort.
