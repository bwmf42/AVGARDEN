#!/usr/bin/env python3
"""扫描本地库，用中文字幕论坛补中文版磁链并替换。

模式：
- 日常（默认）：论坛最新 CHINESE_FORUM_DAILY_PAGES 页（默认 2），命中缺中文则进帖拿链
- 一次性回补 CHINESE_FORUM_BACKFILL=1：按 BACKFILL_SINCE（或库 NFO 最早作品日）停列表，再定向进帖
不再使用 sukebei 搜中文字幕。
"""
import json, os, re, time, random, shutil, subprocess, sys, urllib.parse, urllib.request
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from src.log_writer import write as log_write
from src.media_dates import preserve_directory, preserve_library_dates
from main_video import (
    collect_main_video_candidates,
    find_main_video,
)
from qb_file_selection import magnet_info_hash, select_strict_largest_video, strict_priority_plan
from qb_task_guard import DONE_QB_STATES, matching_qb_tasks
from queue_store import apply_guard_mode, guard_group_read
from video_id import normalize_local_video_id, normalize_video_id
from weekly_watched_store import load_records as load_watched_records
from weekly_store import atomic_write_json as atomic_write_weekly_json
from weekly_store import update_json as update_weekly_json
from weekly_store import json_update_lock, weekly_update_lock

SAVE_PATH = os.environ.get("SAVE_PATH", "/data")
PROXY = os.environ.get("PROXY", "") or None
MAX_AGE = int(os.environ.get("REPLACE_MAX_AGE", "30"))  # 保留兼容，主路径不再用 mtime 截断
QB_URL = os.environ.get("QBITTORRENT_URL", "http://127.0.0.1:8080")
QB_USER = os.environ.get("QBITTORRENT_USERNAME", "admin")
QB_PASS = os.environ.get("QBITTORRENT_PASSWORD", "")
PENDING_FILE = os.environ.get("CHINESE_PENDING_FILE", "/db/chinese_pending.json")
QUEUE_FILE = "/db/queue_state.json"
WEEKLY_WATCHED_FILE = os.environ.get("WEEKLY_WATCHED_FILE", "/db/weekly_watched.json")
MEDIA_PROVENANCE_FILE = ".av_garden_media.json"
BACKFILL = os.environ.get("CHINESE_FORUM_BACKFILL", "").strip().lower() in ("1", "true", "yes", "on")
DAILY_PAGES = int(os.environ.get("CHINESE_FORUM_DAILY_PAGES", "2"))
BACKFILL_MAX_PAGES = int(os.environ.get("CHINESE_FORUM_MAX_PAGES", "0"))  # 0=只靠日期
DRY_RUN = os.environ.get("CHINESE_FORUM_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")
SKIP_WEEKLY_REFILL = os.environ.get("REPLACE_SKIP_WEEKLY_REFILL", "").strip().lower() in ("1", "true", "yes", "on")

CN_MARKER_PATTERNS = [
    re.compile(r"中文字幕", re.I),
    re.compile(r"中文", re.I),
    re.compile(r"CHINESE", re.I),
    re.compile(r"(?<![A-Z0-9])-C(?![A-Z0-9])", re.I),
    re.compile(r"(?<![A-Z0-9])-CH(?![A-Z0-9])", re.I),
    re.compile(r"(?<![A-Z0-9])_CH(?![A-Z0-9])", re.I),
    re.compile(r"(?<![A-Z0-9])FHD_CH(?![A-Z0-9])", re.I),
    re.compile(r"(?<![A-Z0-9])CH(?![A-Z0-9])", re.I),
]


def has_cn_marker(text):
    text = text or ""
    return any(pattern.search(text) for pattern in CN_MARKER_PATTERNS)


def has_cn_marker_for_avid(text, avid):
    if has_cn_marker(text):
        return True
    upper = (text or "").upper()
    stem = re.sub(r"\.(MP4|MKV|AVI|MOV|M4V)\b", "", upper)
    compact = re.sub(r"[^A-Z0-9]", "", stem)
    for variant in code_variants(avid):
        code = variant.replace("-", "")
        if code and re.search(rf"{re.escape(code)}(?:C|CH|UC)(?![A-Z0-9])", compact):
            return True
        if variant and re.search(rf"{re.escape(variant)}[\s._-]*(?:C|CH|UC)(?=$|[^A-Z0-9])", stem):
            return True
    return False


def code_variants(avid):
    up = (avid or "").upper()
    return {up, up.replace("-", "")}


def text_has_avid(text, avid):
    up = (text or "").upper()
    compact = re.sub(r"[^A-Z0-9]", "", up)
    variants = code_variants(avid)
    return any(v and (v in up or v.replace("-", "") in compact) for v in variants)


def clean_avid(name):
    """Extract the searchable code from folder/torrent names like 857OMG-032."""
    return normalize_local_video_id(name, include_uc=True) or (name or "").strip().upper()


def format_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024


def select_qb_main_file(files):
    """Compatibility wrapper for the shared strict torrent selector."""
    return select_strict_largest_video(files)


def qb_torrent_files(opener, torrent_hash):
    import urllib.request

    endpoint = f"{QB_URL}/api/v2/torrents/files?hash={urllib.parse.quote(torrent_hash)}"
    response = opener.open(urllib.request.Request(endpoint), timeout=10)
    return json.loads(response.read().decode())


def qb_post(opener, endpoint, values):
    import urllib.request

    data = urllib.parse.urlencode(values).encode()
    response = opener.open(
        urllib.request.Request(f"{QB_URL}{endpoint}", data=data),
        timeout=10,
    )
    body = response.read().decode().strip()
    if body == "Fails.":
        raise RuntimeError(f"qB request failed: {endpoint}")
    return body


def qb_set_running(opener, torrent_hashes, running):
    """Support qB v5 start/stop and older resume/pause endpoints."""
    endpoints = ("start", "resume") if running else ("stop", "pause")
    last_error = None
    for action in endpoints:
        try:
            qb_post(opener, f"/api/v2/torrents/{action}", {"hashes": torrent_hashes})
            return
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"qB could not {'start' if running else 'stop'} torrent(s): {last_error}")


def apply_strict_file_selection(opener, avid, torrent_hash):
    """Strictly enable only the largest MP4 in a torrent."""
    files = qb_torrent_files(opener, torrent_hash)
    plan = strict_priority_plan(files)
    if not plan:
        return None

    selected = plan["selected"]
    disabled = plan["disabled"]
    qb_set_running(opener, torrent_hash, False)
    try:
        if disabled:
            qb_post(opener, "/api/v2/torrents/filePrio", {
                "hash": torrent_hash,
                "id": "|".join(str(index) for index in disabled),
                "priority": "0",
            })
        qb_post(opener, "/api/v2/torrents/filePrio", {
            "hash": torrent_hash,
            "id": str(selected["index"]),
            "priority": "1",
        })
    finally:
        qb_set_running(opener, torrent_hash, True)
    log(
        f"  {avid}: strict file selection {selected['name']} "
        f"({format_size(selected['size'])}), disabled={len(disabled)}"
    )
    return selected


def remove_qb_torrent_record(opener, torrent_hash):
    """Remove qB state without allowing qB to recursively delete a media directory."""
    import urllib.request

    data = urllib.parse.urlencode({
        "hashes": torrent_hash,
        "deleteFiles": "false",
    }).encode()
    opener.open(
        urllib.request.Request(f"{QB_URL}/api/v2/torrents/delete", data=data),
        timeout=10,
    ).read()


def delete_exact_torrent_files(torrent, files, keep_paths=None, save_path=None):
    """Delete only paths explicitly listed by qB, never a whole media directory."""
    root = os.path.realpath(save_path or SAVE_PATH)
    keep = {os.path.realpath(path) for path in (keep_paths or ()) if path}
    deleted = []
    failed = []
    parents = set()
    for item in files if isinstance(files, list) else []:
        path = resolve_qb_file_path(torrent, item)
        if not path:
            continue
        real = os.path.realpath(path)
        try:
            if os.path.commonpath((root, real)) != root or real in keep or os.path.islink(path):
                continue
        except ValueError:
            continue
        try:
            os.remove(path)
            deleted.append(os.path.relpath(real, root))
            parents.add(os.path.dirname(real))
        except OSError as exc:
            failed.append(f"{os.path.relpath(real, root)}: {exc}")

    for parent in sorted(parents, key=lambda value: len(value.split(os.sep)), reverse=True):
        current = parent
        while current != root:
            try:
                os.rmdir(current)
            except OSError:
                break
            current = os.path.dirname(current)
    return deleted, failed


def remove_unprotected_torrent_directory(
    content_path,
    target_dir,
    protected_dirs=None,
    save_path=None,
):
    """Remove only an explicit torrent directory strictly below the media root."""
    configured_root = os.path.abspath(save_path or SAVE_PATH)
    root = os.path.realpath(configured_root)
    lexical_candidate = os.path.abspath(str(content_path or ""))
    candidate = os.path.realpath(lexical_candidate)
    target = os.path.realpath(target_dir)
    protected = {os.path.realpath(path) for path in (protected_dirs or ())}
    try:
        lexical_relative = os.path.relpath(lexical_candidate, configured_root)
    except ValueError:
        return False
    expected_candidate = os.path.normpath(os.path.join(root, lexical_relative))
    if not candidate or expected_candidate != candidate or os.path.islink(content_path) or not os.path.isdir(candidate):
        return False
    if candidate == root:
        return False
    try:
        if os.path.commonpath((root, candidate)) != root:
            return False
        if os.path.commonpath((target, candidate)) in (target, candidate):
            return False
        for protected_dir in protected:
            if os.path.commonpath((protected_dir, candidate)) in (protected_dir, candidate):
                return False
    except ValueError:
        return False
    shutil.rmtree(candidate)
    return True


def resolve_qb_file_path(torrent, selected_file):
    """Resolve a qB file-list entry without guessing from file timestamps."""
    save_path = os.path.realpath(str(torrent.get("save_path") or SAVE_PATH))
    relative = str(selected_file.get("name") or "").lstrip("/\\")
    if os.path.normpath(relative) == os.pardir or os.path.normpath(relative).startswith(os.pardir + os.sep):
        return None
    candidate = os.path.realpath(os.path.join(save_path, relative))
    try:
        if os.path.commonpath((save_path, candidate)) == save_path and os.path.isfile(candidate):
            return candidate
    except ValueError:
        return None

    content_path = os.path.realpath(str(torrent.get("content_path") or ""))
    if os.path.isfile(content_path):
        return content_path if os.path.basename(content_path) == os.path.basename(relative) else None
    fallback = os.path.realpath(os.path.join(content_path, os.path.basename(relative)))
    try:
        if content_path and os.path.commonpath((content_path, fallback)) == content_path and os.path.isfile(fallback):
            return fallback
    except ValueError:
        pass
    return None


def validate_video_file(path):
    if find_main_video(path) != path:
        return False
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        log("  ffprobe unavailable; refusing destructive Chinese merge cleanup")
        return False
    result = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_type",
            "-of", "default=nw=1:nk=1",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.returncode == 0 and "video" in (result.stdout or "").lower()


def _atomic_write_json(path, payload, *, group_read=False):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    temp_path = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            apply_guard_mode(handle.fileno(), group_read)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def write_media_provenance(target_dir, avid, torrent_hash, selected_file, destination):
    relative = os.path.relpath(destination, target_dir)
    payload = {
        "version": 1,
        "updatedAt": datetime.now().astimezone().isoformat(),
        "chineseMain": {
            "videoId": avid,
            "path": relative,
            "size": os.path.getsize(destination),
            "source": "forum-103",
            "torrentHash": torrent_hash,
        },
    }
    if "index" in selected_file:
        payload["chineseMain"].update(torrentFileIndex=selected_file["index"], torrentFilePath=selected_file["name"])
    else:
        payload["chineseMain"].update(transport="115", cloudFileId=selected_file["file_id"],
                                      cloudFilePath=selected_file["name"], cloudTaskId=selected_file["task_id"])
    _atomic_write_json(os.path.join(target_dir, MEDIA_PROVENANCE_FILE), payload)


def recorded_chinese_main(dpath):
    path = os.path.join(dpath, MEDIA_PROVENANCE_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        relative = str(payload.get("chineseMain", {}).get("path") or "")
        if not relative or os.path.isabs(relative):
            return None
        target = os.path.realpath(os.path.join(dpath, relative))
        if os.path.commonpath((os.path.realpath(dpath), target)) != os.path.realpath(dpath):
            return None
        return target if find_main_video(target) == target else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def qb_protected_media_dirs(torrents, save_path=None, exclude_hashes=None):
    """Return media directories currently owned by any healthy qB task."""
    save_path = os.path.realpath(save_path or SAVE_PATH)
    excluded = {str(value) for value in (exclude_hashes or ())}
    protected = set()
    for torrent in torrents if isinstance(torrents, list) else []:
        if str(torrent.get("hash") or "") in excluded:
            continue
        if str(torrent.get("state") or "") in ("missingFiles", "error", "unknown"):
            continue
        content_path = str(torrent.get("content_path") or "")
        if not content_path:
            content_path = os.path.join(str(torrent.get("save_path") or save_path), str(torrent.get("name") or ""))
        real = os.path.realpath(content_path)
        try:
            relative = os.path.relpath(real, save_path)
        except ValueError:
            continue
        if relative == os.pardir or relative.startswith(os.pardir + os.sep):
            continue
        first = relative.split(os.sep, 1)[0]
        if first and first not in (".", "__weekly__", "__online__", "thumb"):
            protected.add(os.path.realpath(os.path.join(save_path, first)))
    return protected

def qb_login():
    import urllib.request, http.cookiejar
    if not QB_PASS:
        raise RuntimeError("QBITTORRENT_PASSWORD is required")
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    login_data = f"username={urllib.parse.quote(QB_USER)}&password={urllib.parse.quote(QB_PASS)}".encode()
    opener.open(urllib.request.Request(f"{QB_URL}/api/v2/auth/login", data=login_data), timeout=5)
    return opener

def load_pending():
    try:
        if os.path.exists(PENDING_FILE):
            with open(PENDING_FILE) as f:
                return json.load(f)
    except:
        pass
    return {}

def save_pending(pending):

    _atomic_write_json(PENDING_FILE, pending, group_read=guard_group_read())

def update_weekly_magnet(avid, magnet):
    """更新 weekly.json 里该番号的 magnet 字段"""
    weekly_path = os.path.join(SAVE_PATH, "__weekly__", "weekly.json")
    try:
        if not os.path.exists(weekly_path):
            return
        def update(items):
            for item in items if isinstance(items, list) else []:
                if item.get("id", "").upper() == avid.upper():
                    item["magnet"] = magnet
                    break
            return items

        update_weekly_json(weekly_path, [], update)
        log(f"  Updated weekly.json magnet for {avid}")
    except Exception as e:
        log(f"  Update weekly magnet error: {e}")

def torrent_is_known_chinese(torrent, pending=None, avid=""):
    torrent_hash = str(torrent.get("hash") or "")
    info = (pending or {}).get(torrent_hash)
    if isinstance(info, dict) and info.get("source") == "forum-103":
        return True
    tags = {tag.strip().lower() for tag in str(torrent.get("tags") or "").split(",")}
    if "plwt_chinese" in tags:
        return True
    probe = " ".join(str(torrent.get(field) or "") for field in ("name", "save_path", "content_path"))
    avid = avid or clean_avid(probe)
    return bool(avid and has_cn_marker_for_avid(probe, avid))


def qb_has_cn_avid(avid):
    """检查 qB 里是否已有该番号的种子（只跳过已有中文字幕版的）"""
    try:
        opener = qb_login()
        resp = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
        torrents = json.loads(resp.read().decode())
        pending = load_pending()
        for torrent in matching_qb_tasks(torrents, avid, include_broken=True):
            if torrent_is_known_chinese(torrent, pending, avid):
                return True
        return False
    except Exception as exc:
        log(f"  qB lookup failed for {avid}: {exc}")
        return False


def avid_exists_in_system(avid, target_dir=None):
    """库内替换查重：活动队列、中文任务或未完成原版会阻止新增。

    返回: (exists: bool, location: str|None, reason: str)
    """
    avid_upper = avid.upper()

    # 1. 检查队列
    queue_path = QUEUE_FILE
    try:
        if os.path.exists(queue_path):
            with open(queue_path) as f:
                queue = json.load(f)
                for item in queue:
                    item_code = (item.get("code") or "").upper()
                    if item_code == avid_upper and item.get("status") in ("queued", "pending", "processing", "downloading"):
                        status = item.get("status", "unknown")
                        return True, "queue", f"status={status}"
    except Exception as exc:
        raise RuntimeError(f"Could not check replacement queue for {avid}") from exc

    # 2. 只放行非中文完成态，且本地仍有有效主视频；校验态一律阻止。
    try:
        opener = qb_login()
        resp = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
        torrents = json.loads(resp.read().decode())
        pending = load_pending()
        for torrent in matching_qb_tasks(torrents, avid, include_broken=True):
            if (not torrent_is_known_chinese(torrent, pending, avid)
                    and torrent.get("state") in DONE_QB_STATES
                    and any(collect_main_video_candidates(path) for path in (
                        str(torrent.get("content_path") or ""),
                        os.path.join(SAVE_PATH, target_dir or avid),
                    ) if path)):
                continue
            torrent_hash = torrent.get("hash", "")[:12]
            state = torrent.get("state", "unknown")
            return True, "qbittorrent", f"hash={torrent_hash} state={state}"
    except Exception as exc:
        raise RuntimeError(f"Could not check replacement qB tasks for {avid}") from exc

    return False, None, ""


def cloud_target_idle(avid, folder, *, strict=False):
    """Cloud replacement never stops, removes or writes through a qB-owned original."""
    from src.replace_cn_cloud import require
    from pathlib import Path

    def read_if_present(filename, default):
        try:
            with open(filename) as handle:
                return json.load(handle)
        except FileNotFoundError:
            require(not strict, "queue visibility incomplete")
            return default

    state_path = Path(os.environ.get("STATE_PATH", QUEUE_FILE))
    for setting, filename in (("QUEUE_PATH", "download_queue.txt"), ("CURRENT_PATH", "current_download.txt")):
        path = Path(os.environ.get(setting, str(state_path.with_name(filename))))
        try:
            codes = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            require(not strict, "queue visibility incomplete")
            codes = []
        require(all(normalize_video_id(code) != avid for code in codes), "local worker owns this work")
    queue = read_if_present(state_path, [])
    require(isinstance(queue, list), "unreadable local queue")
    active = {"pending", "processing", "queued", "downloading"}
    require(not any(normalize_video_id(item.get("code")) == avid and item.get("status") in active
                    for item in queue), "local queue owns this work")
    pending = read_if_present(PENDING_FILE, {})
    for item in pending.values():
        code = item.get("avid") if isinstance(item, dict) else item
        require(isinstance(code, str) and code.upper() != avid, "existing qB replacement")
        if isinstance(item, dict):
            require(item.get("target_dir") != folder, "existing qB replacement directory")
    qb_target_idle(avid, folder)


def qb_target_idle(avid, folder, *, companions=()):
    from pathlib import Path
    from src.replace_cn_cloud import require

    response = qb_login().open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
    torrents = json.loads(response.read().decode())
    require(isinstance(torrents, list), "unreadable qB state")
    require(not matching_qb_tasks(torrents, avid, include_broken=True), "qB owns this work")
    targets = [(Path(SAVE_PATH) / name).resolve() for name in (folder, *companions)]
    for torrent in torrents:
        content = torrent.get("content_path")
        if not content and torrent.get("save_path") and torrent.get("name"):
            content = os.path.join(torrent["save_path"], torrent["name"])
        require(content and os.path.isabs(content), "unresolved qB path")
        owned = Path(content).resolve()
        require(all(target != owned and target not in owned.parents and owned not in target.parents
                    for target in targets),
                "qB owns this directory")


def cloud_replacements(provider=None, workspace=None):
    from src.replace_cn_cloud import CloudReplacements
    journal = os.path.join(os.path.dirname(PENDING_FILE), "chinese_115_jobs.json")
    return CloudReplacements(SAVE_PATH, journal, cloud_target_idle, validate_video_file,
                             is_promo=is_promo_video, provider=provider, workspace=workspace)


def peach_cloud_replacements(peach_service, workspace):
    """Bind an explicitly provided private Peach service to the daily replacement scheduler."""
    from src.replace_cn_cloud import PeachReplacementProvider
    return cloud_replacements(PeachReplacementProvider(peach_service), workspace)


def update_weekly_magnet_if_unwatched(avid, magnet):
    """如果番号在 Weekly 未看列表中，更新磁链为中文版（不添加下载）。

    返回: (updated: bool, reason: str)
    """
    weekly_path = os.path.join(SAVE_PATH, "__weekly__", "weekly.json")
    if not os.path.exists(weekly_path):
        return False, "weekly.json not found"

    try:
        watched_ids = set(load_watched_records(WEEKLY_WATCHED_FILE))
    except Exception as exc:
        log(f"  Warning: could not load watched state: {exc}")
        return False, f"watched state unavailable: {exc}"

    avid_upper = avid.upper()

    try:
        with weekly_update_lock(weekly_path):
            with open(weekly_path, encoding="utf-8") as handle:
                weekly = json.load(handle)
            for item in weekly if isinstance(weekly, list) else []:
                item_id = (item.get("id") or "").upper()
                if item_id != avid_upper:
                    continue
                if item_id in watched_ids:
                    return False, "already watched"
                if item.get("magnet", "") == magnet:
                    return False, "magnet unchanged"
                item["magnet"] = magnet
                item["isChinese"] = True
                item["chineseUpdatedAt"] = datetime.now().astimezone().isoformat()
                atomic_write_weekly_json(weekly_path, weekly)
                log(f"  Updated weekly magnet for {avid} (unwatched)")
                return True, "updated"
        return False, "not in weekly"

    except Exception as exc:
        log(f"  Warning: could not update weekly for {avid}: {exc}")
        return False, f"error: {exc}"

def qb_add_magnet(avid, magnet, metadata_timeout=120):
    """Add a Chinese magnet and apply strict selection as soon as metadata arrives."""
    import urllib.request, http.cookiejar
    try:
        opener = qb_login()
        # 记录当前 hash 集合
        before = set()
        try:
            resp0 = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
            before = {t["hash"] for t in json.loads(resp0.read().decode())}
        except:
            pass
        add_data = urllib.parse.urlencode({
            "urls": magnet,
            "category": "AV_GARDEN",
            "tags": f"{avid},plwt_chinese",
            "autoTMM": "false",
        }).encode()
        resp = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/add", data=add_data), timeout=10)
        if resp.read().decode().strip() != "Ok.":
            return None, None

        expected_hash = magnet_info_hash(magnet)
        deadline = time.time() + metadata_timeout
        torrent_hash = None
        while time.time() < deadline:
            resp2 = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
            torrents = json.loads(resp2.read().decode())
            for torrent in torrents:
                current_hash = str(torrent.get("hash") or "").lower()
                if (
                    (expected_hash and current_hash == expected_hash)
                    or torrent.get("magnet_uri") == magnet
                    or (
                        current_hash not in before
                        and matching_qb_tasks([torrent], avid, include_broken=True)
                    )
                ):
                    torrent_hash = torrent.get("hash")
                    break
            if torrent_hash:
                try:
                    selected = apply_strict_file_selection(opener, avid, torrent_hash)
                except Exception as exc:
                    log(f"  {avid}: strict selection retry: {exc}")
                    selected = None
                if selected:
                    return torrent_hash, selected
            time.sleep(2)
        return torrent_hash, None
    except Exception as e:
        log(f"  qB add error: {e}")
        return None, None


def pause_superseded_tasks(opener, torrents, avid, pending=None):
    """Pause lower-priority same-title tasks while a Chinese task is added."""
    paused = []
    for torrent in matching_qb_tasks(torrents, avid):
        if torrent_is_known_chinese(torrent, pending, avid):
            continue
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash:
            continue
        qb_set_running(opener, torrent_hash, False)
        paused.append(torrent_hash)
    return paused


def resume_qb_tasks(opener, hashes):
    if hashes:
        qb_set_running(opener, "|".join(hashes), True)


def remove_superseded_tasks(opener, torrents, avid, current_hash, pending, keep_paths=None):
    """Remove same-title qB tasks and their exact files after Chinese validation."""
    removed = []
    failures = []
    for torrent in matching_qb_tasks(torrents, avid, include_broken=True):
        torrent_hash = str(torrent.get("hash") or "")
        if not torrent_hash or torrent_hash == current_hash:
            continue
        try:
            files = qb_torrent_files(opener, torrent_hash)
            qb_set_running(opener, torrent_hash, False)
            deleted, delete_failures = delete_exact_torrent_files(
                torrent,
                files,
                keep_paths=keep_paths,
            )
            if delete_failures:
                failures.extend(f"{torrent_hash[:12]} {item}" for item in delete_failures)
                continue
            remove_qb_torrent_record(opener, torrent_hash)
            pending.pop(torrent_hash, None)
            removed.append(torrent_hash)
            log(
                f"  {avid}: removed superseded torrent {torrent_hash[:12]} "
                f"and {len(deleted)} exact file(s)"
            )
        except Exception as exc:
            failures.append(f"{torrent_hash[:12]}: {exc}")
    return removed, failures

def log(msg):
    print(f"[ReplaceCN] {msg}", flush=True)


def dir_has_cn_video(dpath, dirname, mp4_files, avid=None):
    avid = avid or clean_avid(dirname)
    if has_cn_marker_for_avid(dirname, avid):
        return True
    if recorded_chinese_main(dpath):
        return True
    for filename in mp4_files:
        if has_cn_marker_for_avid(filename, avid):
            return True
    # Legacy markers remain compatible only while a real main video exists.
    if os.path.exists(os.path.join(dpath, ".av_garden_chinese")) and collect_main_video_candidates(dpath):
        return True
    for filename in os.listdir(dpath):
        if filename.lower().endswith(".nfo"):
            try:
                with open(os.path.join(dpath, filename), encoding="utf-8", errors="ignore") as f:
                    if has_cn_marker_for_avid(f.read(), avid):
                        return True
            except:
                pass
    return False


# 只取作品发行日字段，不用 plot
_NFO_DATE = re.compile(
    r"<(premiered|releasedate)\b[^>]*>\s*(\d{4}-\d{2}-\d{2})",
    re.I,
)


def read_nfo_premiered(dpath):
    """读目录内 NFO 作品发行日 YYYY-MM-DD，没有则 None。"""
    try:
        names = os.listdir(dpath)
    except OSError:
        return None
    for filename in names:
        if not filename.lower().endswith(".nfo"):
            continue
        try:
            with open(os.path.join(dpath, filename), encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        m = _NFO_DATE.search(text)
        if m:
            return m.group(2)
    return None


def is_u_companion(name, code):
    return (name.upper().endswith("-U") and normalize_local_video_id(name) == code
            and normalize_local_video_id(name[:-2]) == code and not has_cn_marker_for_avid(name, code))


def is_bare_original(name, code):
    # Strict ID parsing excludes extra components. Local normalization also
    # folds V editions and recognized source prefixes, so check the final character.
    return (bool(code and normalize_video_id(name)) and name.strip().upper().endswith(code[-1])
            and normalize_local_video_id(name) == code)


def scan_library(save_path=None, cloud_records=None, *, capture_original=False):
    """扫描本地媒体库：earliest NFO 作品日、缺中文番号和歧义目录。"""
    from pathlib import Path
    from src.replace_cn_cloud import installed_main, signature

    save_path = save_path or SAVE_PATH
    earliest = None
    missing = {}  # avid -> {target_dir, premiered}
    ambiguous = {}
    groups = {}
    existing_cn = 0  # 按已有中文的番号计数，每个同号目录组只计一次。
    total_with_video = 0
    no_nfo_date = 0

    try:
        entries = sorted(os.listdir(save_path))
    except OSError as e:
        log(f"Cannot list SAVE_PATH {save_path}: {e}")
        return {"earliest": None, "missing": {}, "ambiguous": {},
                "existing_cn": 0, "total": 0, "no_nfo_date": 0}

    for d in entries:
        if d.startswith("_") or d.startswith(".") or d in ("thumb",):
            continue
        dpath = os.path.join(save_path, d)
        if capture_original and (d in ("艾薇", "incomplete") or os.path.islink(dpath)):
            continue
        if not os.path.isdir(dpath):
            continue
        candidates = collect_main_video_candidates(dpath)
        key = clean_avid(d)
        premiered = read_nfo_premiered(dpath) if candidates else None
        groups.setdefault(key, []).append((d, dpath, candidates, premiered))
        if not candidates:
            continue

        total_with_video += 1
        if premiered:
            try:
                pd = datetime.strptime(premiered, "%Y-%m-%d").date()
                if earliest is None or pd < earliest:
                    earliest = pd
            except ValueError:
                no_nfo_date += 1
        else:
            no_nfo_date += 1

    for key, group in groups.items():
        video_dirs = [entry for entry in group if entry[2]]
        if not video_dirs:
            continue
        record = (cloud_records or {}).get(key)
        if any(installed_main(record, save_path, candidates)
               or dir_has_cn_video(dpath, d, [os.path.relpath(item["path"], dpath) for item in candidates], key)
               for d, dpath, candidates, _ in video_dirs):
            existing_cn += 1
            continue

        target = video_dirs[0]
        companions = []
        if len(group) > 1:
            originals = [entry for entry in video_dirs if is_bare_original(entry[0], key)]
            if len(originals) == 1:
                target = originals[0]
                companions = [d for d, dpath, candidates, _ in group if d != target[0]
                              and is_u_companion(d, key) and not os.path.islink(dpath)
                              and (candidates or not dir_has_cn_video(dpath, d, [], key))]
            if len(companions) != len(group) - 1:
                ambiguous[key] = [d for d, _, _, _ in group]
                log(f"  Skip {key}: ambiguous library directories {ambiguous[key]}")
                continue

        d, _, candidates, premiered = target
        missing[key] = {"avid": key, "target_dir": d, "premiered": premiered or "", "companions": companions}
        if capture_original and len(candidates) == 1:
            path = Path(candidates[0]["path"])
            missing[key]["original"] = (str(path.resolve()), signature(path))

    return {
        "earliest": earliest,
        "missing": missing,
        "ambiguous": ambiguous,
        "existing_cn": existing_cn,
        "total": total_with_video,
        "no_nfo_date": no_nfo_date,
    }

@preserve_library_dates
def merge_completed_chinese(*, sweep=True):
    """检查已下载完成的中文字幕版，合并到原文件夹"""
    import urllib.request
    pending = load_pending()
    if not pending:
        return
    try:
        opener = qb_login()
        resp = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
        torrents = json.loads(resp.read().decode())
    except Exception as e:
        log(f"  Merge check qB error: {e}")
        return

    merged = 0
    for hash_str, pending_info in list(pending.items()):
        if hash_str not in pending:
            continue
        if isinstance(pending_info, dict):
            avid = pending_info.get("avid", "")
            target_dirname = pending_info.get("target_dir", avid)
        else:
            avid = pending_info
            target_dirname = pending_info
        # 找到对应的 qB 种子
        t_info = None
        for t in torrents:
            if t.get("hash", "") == hash_str:
                t_info = t
                break
        if not t_info:
            # 种子已被删除(已合并过)，清理 pending
            del pending[hash_str]
            save_pending(pending)
            continue
        if not torrent_is_known_chinese(t_info, pending, avid):
            log(f"  Skip unverified Chinese pending task for {avid}: {hash_str[:12]}")
            continue

        try:
            files = qb_torrent_files(opener, hash_str)
            selected = select_qb_main_file(files)
            if not selected:
                log(f"  No main MP4 in qB file list for {avid}; keep torrent and pending record")
                continue
            selection_applied = bool(
                isinstance(pending_info, dict) and pending_info.get("strictSelectionApplied")
            )
            if not selection_applied:
                selected = apply_strict_file_selection(opener, avid, hash_str) or selected
                if not isinstance(pending_info, dict):
                    pending_info = {"avid": avid, "target_dir": target_dirname}
                pending_info["strictSelectionApplied"] = True
                pending_info["strictSelectionAt"] = datetime.now().astimezone().isoformat()
                pending[hash_str] = pending_info
                save_pending(pending)

            state = t_info.get("state", "")
            if state not in ("uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "checkingUP"):
                continue

            log(f"  Merging {avid}: torrent={t_info.get('name','')}")
            if selected["progress"] < 0.999:
                log(f"  qB selected file is incomplete for {avid}: {selected['progress'] * 100:.1f}%")
                continue

            if not isinstance(pending_info, dict):
                pending_info = {"avid": avid, "target_dir": target_dirname}
            pending_info["selected_file"] = {
                "index": selected["index"],
                "name": selected["name"],
                "size": selected["size"],
            }
            pending[hash_str] = pending_info
            save_pending(pending)

            target_dir = os.path.join(SAVE_PATH, target_dirname)
            os.makedirs(target_dir, exist_ok=True)
            dst = os.path.join(target_dir, f"{avid}-C.mp4")
            src = resolve_qb_file_path(t_info, selected)
            if os.path.exists(dst) and validate_video_file(dst) and os.path.getsize(dst) == selected["size"]:
                pass
            elif not src or not validate_video_file(src):
                log(f"  qB reports complete but exact source file is missing/invalid for {avid}; no cleanup")
                continue
            elif os.path.exists(dst) and os.path.realpath(dst) != os.path.realpath(src):
                if not validate_video_file(dst) or os.path.getsize(dst) != selected["size"]:
                    log(f"  Refusing to overwrite existing {dst}; keep torrent for review")
                    continue
            elif os.path.realpath(src) != os.path.realpath(dst):
                shutil.move(src, dst)
                log(f"  Moved exact qB file {selected['name']} -> {dst}")

            if not validate_video_file(dst):
                log(f"  Validation failed after moving {avid}; keep torrent and skip cleanup")
                continue

            write_media_provenance(target_dir, avid, hash_str, selected, dst)
            marker_path = os.path.join(target_dir, ".av_garden_chinese")
            with open(marker_path, "w", encoding="utf-8") as handle:
                handle.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

            removed_hashes, removal_failures = remove_superseded_tasks(
                opener,
                torrents,
                avid,
                hash_str,
                pending,
                keep_paths=[dst],
            )
            if removal_failures:
                log(f"  {avid}: superseded cleanup pending: {'; '.join(removal_failures[:4])}")
                save_pending(pending)
                continue

            protected_dirs = qb_protected_media_dirs(
                torrents,
                exclude_hashes={hash_str, *removed_hashes},
            )
            cleanup_original(
                avid,
                target_dirname,
                keep_paths=[dst],
                force=True,
                protected_dirs=protected_dirs,
            )

            try:
                remove_qb_torrent_record(opener, hash_str)
                deleted, delete_failures = delete_exact_torrent_files(
                    t_info,
                    files,
                    keep_paths=[dst],
                )
                if delete_failures:
                    log(f"  {avid}: Chinese torrent junk cleanup incomplete: {'; '.join(delete_failures[:4])}")
                elif deleted:
                    log(f"  {avid}: removed {len(deleted)} unselected Chinese torrent file(s)")

                # 只删除 qB 明确报告的独立目录；单文件任务绝不删除其父目录。
                content_path = str(t_info.get("content_path") or "")
                if content_path:
                    try:
                        if remove_unprotected_torrent_directory(
                            content_path,
                            target_dir,
                            protected_dirs=protected_dirs,
                        ):
                            log(f"  {avid}: removed Chinese torrent directory {os.path.basename(content_path)}")
                    except Exception as exc:
                        log(f"  {avid}: failed to remove torrent directory {os.path.basename(content_path)}: {exc}")
            except Exception as e:
                log(f"  qB record removal failed for {avid}: {e}; provenance retained")
                continue

            del pending[hash_str]
            save_pending(pending)
            merged += 1
            log_write("ReplaceCN", f"{avid} 中文字幕版已合并")
        except Exception as e:
            log(f"  Merge {avid} error: {e}")

    if merged:
        log(f"  Merged {merged} Chinese torrent(s)")
    if not sweep:
        return
    # 历史目录只在 qB 状态可确认时清理；活跃/做种目录全部保护。
    try:
        response = opener.open(urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"), timeout=10)
        current_torrents = json.loads(response.read().decode())
        sweep_leftover_non_chinese(protected_dirs=qb_protected_media_dirs(current_torrents))
    except Exception as e:
        log(f"  Sweep skipped because qB protection could not be verified: {e}")

_VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".ts")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_KEEP_DOTFILES = {".av_garden_chinese", ".nassav_chinese", MEDIA_PROVENANCE_FILE}

# 允许保留的元数据图（Jellyfin / 本项目刮削命名）
_ALLOWED_IMAGE_NAME = re.compile(
    r"(?i)("
    r"poster|fanart|cover|landscape|thumb|folder|backdrop|banner|clearart|logo|disc"
    r"|-poster\b|-fanart(?:-\d+)?\b|-thumb\b|-landscape\b|-cover\b"
    r")"
)

# 种子里常见的广告/推广片（非正片），有中文正片后一律删
_PROMO_NAME_PATTERNS = [
    re.compile(r"游戏大全", re.I),
    re.compile(r"直播大秀", re.I),
    re.compile(r"强\s*力\s*推\s*荐", re.I),
    re.compile(r"苍\s*老\s*师", re.I),
    re.compile(r"社\s*區\s*最\s*新\s*情\s*報", re.I),
    re.compile(r"社\s*区\s*最\s*新\s*情\s*报", re.I),
    re.compile(r"台湾uu美少女", re.I),
    re.compile(r"免费18禁手游", re.I),
    re.compile(r"赌场", re.I),
    re.compile(r"推广", re.I),
    re.compile(r"广告", re.I),
    re.compile(r"(?<![a-z])preview(?![a-z])", re.I),
    re.compile(r"(?<![a-z])sample(?![a-z])", re.I),
    re.compile(r"(?<![a-z])trailer(?![a-z])", re.I),
]


def is_video_filename(name):
    n = (name or "").lower()
    return n.endswith(_VIDEO_EXTS) and not name.startswith("._")


def is_image_filename(name):
    n = (name or "").lower()
    return n.endswith(_IMAGE_EXTS) and not name.startswith("._")


def is_promo_video(name):
    text = name or ""
    return any(p.search(text) for p in _PROMO_NAME_PATTERNS)


def is_allowed_media_image(name):
    """封面 / 预览 fanart 等；广告图、随机截图不在此列。"""
    base = os.path.basename(name or "")
    if not is_image_filename(base):
        return False
    return bool(_ALLOWED_IMAGE_NAME.search(base))


def is_allowed_nfo(name):
    return (name or "").lower().endswith(".nfo") and not name.startswith("._")


def iter_all_files(dpath):
    """递归列出目录内所有文件 (abs_path, rel_path)。"""
    for root, dirs, files in os.walk(dpath):
        dirs[:] = [d for d in dirs if not d.startswith("._")]
        for f in files:
            abs_path = os.path.join(root, f)
            rel = os.path.relpath(abs_path, dpath)
            yield abs_path, rel


def iter_videos(dpath):
    """递归列出目录内视频文件 (abs_path, rel_path)。"""
    for abs_path, rel in iter_all_files(dpath):
        if is_video_filename(os.path.basename(abs_path)):
            yield abs_path, rel


def should_keep_file(abs_path, rel, avid, keep_video_paths, delete_untracked_videos=True):
    """合并后白名单：中文正片 + NFO + poster/fanart 封面预览 + 标记文件。"""
    name = os.path.basename(abs_path)
    # macOS 垃圾
    if name.startswith("._"):
        return False
    # 内部标记
    if name in _KEEP_DOTFILES or name == ".av_garden_chinese":
        return True
    if name.startswith("."):
        return False

    try:
        real = os.path.realpath(abs_path)
    except OSError:
        real = abs_path

    # 中文正片（刚迁入的 keep 路径，或文件名带中文标记）
    if is_video_filename(name):
        if is_promo_video(name) or is_promo_video(rel):
            return False
        if real in keep_video_paths:
            return True
        if has_cn_marker_for_avid(name, avid) or has_cn_marker_for_avid(rel, avid):
            return True
        return not delete_untracked_videos

    # NFO
    if is_allowed_nfo(name):
        return True

    # 封面 / 预览图
    if is_allowed_media_image(name):
        return True

    # 其它一律不要（.url .html .txt 种子说明、广告图、字幕包外的杂项等）
    return False


def cleanup_original(
    avid,
    target_dirname=None,
    keep_paths=None,
    force=False,
    protected_dirs=None,
    delete_untracked_videos=True,
):
    with preserve_directory(os.path.join(SAVE_PATH, target_dirname or avid)):
        return _cleanup_original(avid, target_dirname, keep_paths, force,
                                 protected_dirs, delete_untracked_videos)


def _cleanup_original(
    avid,
    target_dirname=None,
    keep_paths=None,
    force=False,
    protected_dirs=None,
    delete_untracked_videos=True,
):
    """合并后整理目录：只留中文视频、NFO、封面/预览图。

    keep_paths: 刚合并进来的中文正片绝对路径，即使文件名无 -C 也保留。
    force: 保留参数兼容旧调用；合并后始终按白名单清理。
    """
    target_dirname = target_dirname or avid
    dpath = os.path.join(SAVE_PATH, target_dirname)
    if not os.path.isdir(dpath):
        return []
    protected = {os.path.realpath(path) for path in (protected_dirs or ())}
    if os.path.realpath(dpath) in protected:
        log(f"  Skip cleanup for qB-owned directory: {target_dirname}")
        return []

    keep_videos = set()
    for p in (keep_paths or []):
        if p:
            try:
                keep_videos.add(os.path.realpath(p))
            except OSError:
                keep_videos.add(p)

    deleted = []
    for abs_path, rel in list(iter_all_files(dpath)):
        if should_keep_file(
            abs_path,
            rel,
            avid,
            keep_videos,
            delete_untracked_videos=delete_untracked_videos,
        ):
            continue
        try:
            os.remove(abs_path)
            deleted.append(rel)
        except Exception as e:
            log(f"  Delete {rel} error: {e}")

    if deleted:
        # 日志过长时截断
        preview = ", ".join(deleted[:12])
        if len(deleted) > 12:
            preview += f" ... (+{len(deleted) - 12})"
        log(f"  Cleaned {avid}: {preview}")

    # 删空子目录（广告解压目录等）
    for root, dirs, files in os.walk(dpath, topdown=False):
        if root == dpath:
            continue
        try:
            if not os.listdir(root):
                os.rmdir(root)
        except OSError:
            pass

    return deleted


def sweep_leftover_non_chinese(save_path=None, protected_dirs=None):
    """Clean verified Chinese media sets without inferring identity from mtime."""
    save_path = save_path or SAVE_PATH
    if protected_dirs is None:
        log("  Sweep skipped: qB protection was not supplied")
        return 0
    protected = {os.path.realpath(path) for path in (protected_dirs or ())}
    swept = 0
    deleted_total = 0
    try:
        entries = os.listdir(save_path)
    except OSError as e:
        log(f"Sweep list error: {e}")
        return 0

    for d in entries:
        if d.startswith("_") or d.startswith(".") or d == "thumb":
            continue
        dpath = os.path.join(save_path, d)
        if not os.path.isdir(dpath):
            continue
        if os.path.realpath(dpath) in protected:
            log(f"  Sweep skip qB-owned directory: {d}")
            continue
        avid = clean_avid(d)
        videos = list(iter_videos(dpath))
        has_marker_file = os.path.exists(os.path.join(dpath, ".av_garden_chinese"))
        recorded = recorded_chinese_main(dpath)
        cn_videos = []
        for abs_path, rel in videos:
            name = os.path.basename(abs_path)
            if is_promo_video(name) or is_promo_video(rel):
                continue
            if has_cn_marker_for_avid(name, avid) or has_cn_marker_for_avid(rel, avid):
                cn_videos.append(abs_path)

        candidates = collect_main_video_candidates(dpath)
        if not recorded and not cn_videos and not (has_marker_file and candidates):
            continue

        if recorded:
            keep = {os.path.realpath(recorded)}
            delete_untracked = True
        elif cn_videos:
            keep = {os.path.realpath(path) for path in cn_videos}
            delete_untracked = True
        else:
            # A legacy marker proves intent, not which file was Chinese. Keep all
            # valid main videos and only remove known promo/non-media junk.
            keep = {os.path.realpath(item["path"]) for item in candidates}
            delete_untracked = False
        deleted = cleanup_original(
            avid,
            d,
            keep_paths=keep,
            force=True,
            protected_dirs=protected,
            delete_untracked_videos=delete_untracked,
        )
        if deleted:
            swept += 1
            deleted_total += len(deleted)
            if not has_marker_file:
                try:
                    with open(os.path.join(dpath, ".av_garden_chinese"), "w") as f:
                        f.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                except OSError:
                    pass

    if swept:
        log(f"  Sweep media-set: {swept} dirs, {deleted_total} files removed")
    else:
        log("  Sweep media-set: nothing to clean")
    return deleted_total

def _refill_weekly_gaps():
    """可选：补 weekly 空字段（JavBus）。日常可关。"""
    if SKIP_WEEKLY_REFILL:
        log("Skip weekly fanart refill (REPLACE_SKIP_WEEKLY_REFILL)")
        return 0
    weekly_path = os.path.join(SAVE_PATH, "__weekly__", "weekly.json")
    if not os.path.exists(weekly_path):
        return 0
    from src.weekly import javbus as jb
    jb.set_proxy(PROXY)
    with open(weekly_path) as f:
        all_items = json.load(f)
    refilled = 0
    for item in all_items:
        avid = item.get("id", "")
        if not item.get("fanarts") and not item.get("actresses"):
            log(f"  Refilling {avid}...")
            html = jb.fetch_page(avid)
            info = jb.parse_page(html) if html else {}
            if info.get("fanarts") or info.get("actresses"):
                for k in ["fanarts", "actresses", "genres", "duration"]:
                    if info.get(k):
                        item[k] = info[k]
                if info.get("title") and item.get("title") == avid:
                    item["title"] = info["title"]
                refilled += 1
                log(f"  Refilled {avid}: fanarts={len(info.get('fanarts',[]))}, actresses={info.get('actresses',[])}")
            time.sleep(random.uniform(3, 6))
    if refilled:
        with open(weekly_path, "w") as f:
            json.dump(all_items, f, ensure_ascii=False, indent=2)
        log(f"  Refilled {refilled} videos")
    else:
        log("  No videos need refill")
    return refilled


def dedicated_owner():
    # The operator installs this marker under the existing admission lock at cutover.
    # An unreadable or malformed marker must still fence the legacy submitter.
    import stat
    from pathlib import Path
    path = Path(PENDING_FILE).with_name("replace-cn.owner")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or path.read_bytes() != b"standalone-v1\n":
        raise ValueError("invalid replacement ownership marker")
    return True


def main(*, daily=False):
    if direct_115_enabled():
        if not daily:
            return 0
        merge_completed_chinese(sweep=False)
        _refill_weekly_gaps()
        return _scan(daily=True, cloud=direct_115_jobs(), daily_pages=3, reconcile_cloud=False)
    if dedicated_owner():
        if daily:
            merge_completed_chinese(sweep=False)  # finish only existing qB work
        return 0
    return _scan(daily=daily)


def direct_115_enabled():
    return os.environ.get("REPLACE_CN_DIRECT_115") == "1"


def direct_115_jobs(*, for_rollback=False):
    import stat
    from pathlib import Path
    from src.replace_cn_cloud import require
    from src.replace_cn_clouddrive import DEFAULT_HEALTH_URL, CloudDriveClient, Direct115Provider
    from src.replace_cn_direct import DirectReplacements
    from src.replace_cn_handoff import env_positive, publish_json

    def guard(code, folder):
        require(not dedicated_owner(), "standalone replacement owner still active")
        cloud_target_idle(code, folder, strict=True)

    def mark(path, job):
        item = job["file"]
        write_media_provenance(path.parent, job["code"], job["info_hash"],
                               {"name": item["path"], "file_id": item["file_id"], "task_id": job["task_id"]}, path)
        publish_json(path.parent / ".av_garden_chinese", {"request_id": job["request_id"]}, 0o644)

    require(not dedicated_owner(), "standalone replacement owner still active")
    workspace = Path(os.environ.get("REPLACE_CN_DIRECT_WORKSPACE", ""))
    require(workspace.is_absolute() and workspace.resolve() == workspace and workspace.is_dir(),
            "configure a private direct 115 workspace")
    info = workspace.stat()
    require(info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077,
            "direct 115 workspace must be private")
    provider = None
    if not for_rollback:
        token_file = Path(os.environ.get("REPLACE_CN_DIRECT_CLOUDDRIVE_TOKEN_FILE", ""))
        require(token_file.is_absolute() and token_file.is_file(), "CloudDrive2 credential file is required")
        client = CloudDriveClient(os.environ.get("REPLACE_CN_DIRECT_CLOUDDRIVE_URL", ""),
                                  token_file.read_text(encoding="ascii").strip())
        provider = Direct115Provider(client, os.environ.get("REPLACE_CN_DIRECT_CLOUDDRIVE_FOLDER", ""), workspace,
                                     health_url=os.environ.get("REPLACE_CN_HEALTH_URL") or DEFAULT_HEALTH_URL,
                                     health_timeout=env_positive("REPLACE_CN_HEALTH_TIMEOUT", "10"))
    journal = Path(PENDING_FILE).with_name("chinese_115_jobs.json")
    return DirectReplacements(SAVE_PATH, journal, guard, validate_video_file, is_promo=is_promo_video,
                              workspace=workspace, provider=provider, mark_installed=mark)


def poll_direct_115():
    if direct_115_enabled():
        direct_115_jobs().reconcile(log)


def _scan(*, daily=False, cloud=None, daily_backfill_since="", daily_pages=None, reconcile_cloud=True):
    """Return nonzero on an incomplete scan so the daily watcher can retry."""
    backfill = bool(daily_backfill_since) if daily else BACKFILL
    dry_run = DRY_RUN and not daily
    since = daily_backfill_since if daily else os.environ.get("CHINESE_FORUM_BACKFILL_SINCE", "").strip()
    if since and not daily:
        if not backfill:
            raise ValueError("CHINESE_FORUM_BACKFILL_SINCE requires CHINESE_FORUM_BACKFILL=1")
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", since):
            raise ValueError("CHINESE_FORUM_BACKFILL_SINCE must be YYYY-MM-DD")
        try:
            datetime.strptime(since, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("Invalid CHINESE_FORUM_BACKFILL_SINCE date") from exc
    mode = "backfill" if backfill else "daily"
    stats = dict(list=0, hits=0, added=0, skip=0, weekly_updated=0, no_magnet=0, fail=0)
    result = 1
    try:
        result = _run_replacement(backfill, dry_run, since if backfill else "", stats, cloud,
                                  daily_pages=daily_pages, reconcile_cloud=reconcile_cloud)
        return result
    except Exception:
        stats["fail"] += 1
        raise
    finally:
        summary = f"mode={mode} dry_run={dry_run} result={result} " + " ".join(
            f"{key}={value}" for key, value in stats.items()
        )
        log(f"=== Done {summary} ===")
        if not dry_run:
            log_write("ReplaceCN", summary)


def _add_qb_replacement(avid, target_dirname, magnet):
    paused_hashes = []
    try:
        opener = qb_login()
        response = opener.open(
            urllib.request.Request(f"{QB_URL}/api/v2/torrents/info"),
            timeout=10,
        )
        torrents = json.loads(response.read().decode())
        paused_hashes = pause_superseded_tasks(opener, torrents, avid, load_pending())
    except Exception as exc:
        log(f"  {avid}: could not pause superseded task(s): {exc}")
        return False

    torrent_hash, selected = qb_add_magnet(avid, magnet)
    if torrent_hash:
        log(f"  {avid}: added Chinese magnet to qB ({torrent_hash[:12]})")
        update_weekly_magnet(avid, magnet)
        pending = load_pending()
        pending[torrent_hash] = {
            "avid": avid,
            "target_dir": target_dirname,
            "source": "forum-103",
            "added_at": datetime.now().astimezone().isoformat(),
            "superseded_hashes": paused_hashes,
            "strictSelectionApplied": bool(selected),
            "strictSelectionAt": datetime.now().astimezone().isoformat() if selected else "",
        }
        save_pending(pending)
        return True
    try:
        resume_qb_tasks(opener, paused_hashes)
    except Exception as exc:
        log(f"  {avid}: failed to resume original task(s): {exc}")
    log(f"  {avid}: failed to add to qB")
    return False


def _run_replacement(backfill, dry_run, since, stats, cloud=None, *, daily_pages=None, reconcile_cloud=True):
    from src.replace_cn_cloud import Refused
    from src.replace_cn_direct import DirectReplacements
    from src.weekly import chinese_forum  # lazy: merge/sweep 不依赖论坛模块

    mode = "backfill" if backfill else "daily"
    log(f"=== Start mode={mode} dry_run={dry_run} ===")
    log(f"SAVE_PATH={SAVE_PATH}")
    chinese_forum.set_proxy(PROXY)
    maintain_weekly = not dry_run and (cloud is None or isinstance(cloud, DirectReplacements))

    # 0. 先合并已完成的中文字幕版
    if not dry_run and cloud is None:
        merge_completed_chinese()

    cloud_failures = cloud.reconcile(log) if cloud is not None and not dry_run and reconcile_cloud else 0
    stats["fail"] += cloud_failures
    # An absent adapter may not convert an outstanding or rolled-back 115 job into a qB add.
    journal = cloud if cloud is not None else cloud_replacements()
    reserved = journal.records()

    # 1. 扫本地库
    lib = scan_library(SAVE_PATH, reserved, capture_original=cloud is not None)
    missing = {code: item for code, item in lib["missing"].items() if code not in reserved}
    stats["skip"] += len(lib["ambiguous"])
    if not getattr(cloud, "supports_companions", False):
        for code, item in list(missing.items()):
            if item.get("companions"):
                del missing[code]
                stats["skip"] += 1
                log(f"  Skip {code}: companion directories require daily handoff")
    existing_cn = lib["existing_cn"]
    earliest = lib["earliest"]
    log(
        f"Library: total_video_dirs={lib['total']} existing_cn={existing_cn} "
        f"missing_cn={len(lib['missing'])} reserved_115={len(reserved)} eligible={len(missing)} no_nfo_date={lib['no_nfo_date']} "
        f"earliest_premiered={earliest.isoformat() if earliest else None}"
    )

    if not missing:
        log("No eligible library replacements this pass")
        return int(bool(cloud_failures))

    # 2. 论坛列表
    stop_date = None
    max_pages = DAILY_PAGES if daily_pages is None else daily_pages
    if backfill:
        if not since and earliest is None:
            log("BACKFILL abort: no NFO premiered dates and no BACKFILL_SINCE")
            return 1
        stop_date = since or earliest.isoformat()
        max_pages = BACKFILL_MAX_PAGES  # 0 = only stop by date
        log(f"BACKFILL: list until postDate >= {stop_date}, max_pages={max_pages or 'unlimited'}")
    else:
        log(f"DAILY: list first {max_pages} page(s)")

    client = chinese_forum.ForumClient(fid="103", coordinated_requests=True)
    if not client.ensure_safe():
        log("Forum safe gate failed; abort")
        stats["fail"] += 1
        return 1

    list_items = chinese_forum.get_list_until(
        stop_date=stop_date,
        max_pages=max_pages,
        client=client,
    )
    stats["list"] = len(list_items)
    log(f"Forum list unique codes: {len(list_items)}")

    # 3. 列表 ∩ 缺中文
    missing_ids = set(missing.keys())
    hits = []
    for item in list_items:
        avid = (item.get("id") or "").upper()
        if avid in missing_ids:
            hits.append(item)
    # 去重保序
    seen = set()
    unique_hits = []
    for item in hits:
        avid = item["id"].upper()
        if avid in seen:
            continue
        seen.add(avid)
        unique_hits.append(item)
    stats["hits"] = len(unique_hits)
    log(f"Forum hits for missing_cn: {len(unique_hits)}")

    # 4. 定向进帖拿 magnet
    magnets = chinese_forum.fetch_magnets_for_targets(
        unique_hits,
        {i["id"].upper() for i in unique_hits},
        client=client,
    )
    log(f"Magnets fetched: {len(magnets)}")

    # 5. Submit the selected magnet through the active replacement transport.
    added = 0
    existing_qb = 0
    add_failed = 0
    no_magnet = 0
    weekly_updated = 0
    for item in unique_hits:
        avid = item["id"].upper()
        target_dirname = missing[avid]["target_dir"]
        info = magnets.get(avid)
        if not info or not info.get("magnet"):
            no_magnet += 1
            continue
        magnet = info["magnet"]
        if qb_has_cn_avid(avid):
            existing_qb += 1
            log(f"  Skip {avid}: already has Chinese version in qB")
            continue

        exists, location, reason = avid_exists_in_system(avid, target_dirname)
        if exists:
            log(f"  Skip {avid}: already in {location} ({reason})")
            # 尝试更新 Weekly 未看磁链（不添加下载）
            updated, _ = update_weekly_magnet_if_unwatched(avid, magnet) if maintain_weekly else (False, "")
            if updated:
                weekly_updated += 1
                log(f"    → Updated weekly magnet for {avid}")
            existing_qb += 1
            continue
        if dry_run:
            log(f"DRY_RUN would add {avid}: target={os.path.join(SAVE_PATH, target_dirname)} magnet={magnet[:70]}...")
            added += 1
            continue
        if cloud is not None:
            try:
                companions = missing[avid].get("companions") or ()
                options = {"companions": companions} if companions else {}
                if cloud.start(avid, target_dirname, magnet, missing[avid].get("original"), **options):
                    added += 1
                    if maintain_weekly:
                        update_weekly_magnet(avid, magnet)
                else:
                    existing_qb += 1
            except Exception as exc:
                reason = str(exc) if isinstance(exc, Refused) else type(exc).__name__
                if isinstance(exc, Refused) and reason in (
                    "ambiguous library directory", "ambiguous local video", "target already has Chinese video",
                ):
                    log(f"  Skip {avid}: 115 replacement refused ({reason})")
                    stats["skip"] += 1
                else:
                    log(f"  {avid}: 115 replacement deferred ({reason})")
                    add_failed += 1
            continue
        # Serialize the transport decision with 115 intent creation, including
        # concurrent manual and scheduled scans launched with different adapters.
        with json_update_lock(str(journal.journal)):
            if dedicated_owner() or avid in journal.records():
                existing_qb += 1
                continue
            if _add_qb_replacement(avid, target_dirname, magnet):
                added += 1
            else:
                add_failed += 1
        time.sleep(random.uniform(2, 5))

    stats.update(added=added, skip=stats["skip"] + existing_qb, weekly_updated=weekly_updated,
                 no_magnet=no_magnet, fail=add_failed + cloud_failures)
    # Weekly 元数据仍由原有每日路径补齐；回补/演练不写入。
    if cloud is None and not backfill and not dry_run:
        _refill_weekly_gaps()
    return 1 if stats["fail"] or getattr(client, "request_failed", False) else 0


def cli(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    restore = parser.add_mutually_exclusive_group()
    restore.add_argument("--rollback-115", metavar="REQUEST_ID", help="restore the recorded original")
    restore.add_argument("--rollback-direct-115", metavar="REQUEST_ID", help="restore an approved direct 115 original")
    args = parser.parse_args(argv)
    if args.rollback_direct_115:
        print(direct_115_jobs(for_rollback=True).rollback(args.rollback_direct_115))
        return 0
    if args.rollback_115:
        if dedicated_owner():
            raise ValueError("use the dedicated job for rollback")
        from src.replace_cn_direct import WORKFLOW
        jobs = cloud_replacements()
        if any(row.get("workflow") == WORKFLOW and row["request_id"] == args.rollback_115
               for row in jobs.records().values()):
            raise ValueError("direct 115 original backups require separately authorized restoration")
        jobs.rollback(args.rollback_115)
        return 0
    return main()


if __name__ == "__main__":
    sys.exit(cli())
