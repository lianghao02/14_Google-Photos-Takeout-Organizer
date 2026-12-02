"""影片人物辨識與規格化命名核心模組（供 Colab TOOL 04 與本機腳本共用）。

設計原則：
1. 日期只保留到天（YYYY-MM-DD），依「Sidecar JSON 拍攝時間 -> ffprobe 內嵌拍攝時間 -> 檔名日期」
   依序提取；完全無有效日期線索時不臆測日期。
2. 自動偵測並保護 iPhone Live Photo（同目錄存在同名靜態圖片的短片），避免拆散配對。
3. 冪等設計：支援先跑模式 A（純日期）再升級模式 B（日期+人物），絕不重複疊加日期或人名前綴。
4. 安全防呆：Sidecar .json 同步改名、目標撞名自動避讓不覆蓋、完整 Undo 還原日誌。
"""
from __future__ import annotations

import csv
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts", ".webm"}
)
LIVE_PHOTO_STILL_EXTENSIONS: frozenset[str] = frozenset(
    {".heic", ".heif", ".jpg", ".jpeg", ".png", ".dng", ".webp"}
)

_INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_NORMALIZED_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(.+)$")

# 常見手機與相機檔名內嵌日期規則
_FILENAME_DATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 2023-12-16 或 2023_12_16 或 2023.12.16
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})[-_.](\d{2})[-_.](\d{2})(?!\d)"),
    # VID20231216084758 / PXL_20231216_... / IMG_20231216_... / 20231216_084758
    re.compile(r"(?<!\d)(19\d{2}|20\d{2})(\d{2})(\d{2})(?:[_-]?\d{6}|(?=\D|$))"),
)


@dataclass(frozen=True)
class DateResolution:
    """影片拍攝日期解析結果（僅保留到天 YYYY-MM-DD）。"""

    date_day: str | None
    source: str  # SIDECAR_JSON / FFPROBE / FILENAME / NONE
    confidence: str  # HIGH / MEDIUM / LOW / NONE


@dataclass
class RenamePlanItem:
    """單支影片（含配對 Sidecar）的改名計畫項目。"""

    video_path: str
    old_name: str
    new_name: str
    date_day: str
    date_source: str
    people: list[str] = field(default_factory=list)
    sidecar_pairs: list[tuple[str, str]] = field(default_factory=list)
    status: str = "READY"  # READY / UNCHANGED / SKIP_NO_DATE / SKIP_LIVE_PHOTO
    reason: str = ""


def sanitize_filename_token(text: str) -> str:
    """清理人名或檔名片段中的非法字元與多餘底線。"""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("", str(text)).strip()
    cleaned = re.sub(r"\s+", "", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._")
    return cleaned


def is_valid_calendar_date(year: int, month: int, day: int) -> bool:
    if not (1970 <= year <= 2099):
        return False
    try:
        datetime(year, month, day)
        return True
    except ValueError:
        return False


def format_timestamp_to_day(ts: int | float, tz_offset_hours: float = 8.0) -> str | None:
    """將 Unix epoch 秒數轉為指定時區的 YYYY-MM-DD。"""
    try:
        tz = timezone(timedelta(hours=tz_offset_hours))
        dt = datetime.fromtimestamp(float(ts), tz=tz)
        if not (1970 <= dt.year <= 2099):
            return None
        return dt.strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return None


def parse_iso_datetime_to_day(raw: str | None, tz_offset_hours: float = 8.0) -> str | None:
    """解析 ffprobe / QuickTime / ISO-8601 時間字串並轉為本地 YYYY-MM-DD。"""
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    # 處理 2023-12-16T00:47:58.000000Z 或 2023-12-16 08:47:58+0800
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # 補齊 +0800 -> +08:00 以相容各種 Python ISO 解析
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        m = re.match(r"^(19\d{2}|20\d{2})[-:/](\d{2})[-:/](\d{2})", text)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if is_valid_calendar_date(y, mo, d):
                return f"{y:04d}-{mo:02d}-{d:02d}"
        return None

    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone(timedelta(hours=tz_offset_hours)))
    if not (1970 <= dt.year <= 2099):
        return None
    return dt.strftime("%Y-%m-%d")


def parse_date_from_filename(filename: str) -> str | None:
    """從原始檔名解析 YYYY-MM-DD（排除無效曆法數字）。"""
    stem = Path(filename).stem
    for pattern in _FILENAME_DATE_PATTERNS:
        for match in pattern.finditer(stem):
            y, mo, d = int(match.group(1)), int(match.group(2)), int(match.group(3))
            if is_valid_calendar_date(y, mo, d):
                return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def find_matching_sidecars(video_path: Path) -> list[Path]:
    """找出與影片同目錄且成對的 Takeout JSON Sidecar 檔案。

    支援：
    - IMG_7521.MOV.json
    - IMG_7521.MOV.supplemental-metadata.json（及 Google 截斷變體 .suppl*.json）
    - 若無完整檔名前綴，且同目錄沒有同名靜態圖片時，才相容 IMG_7521.json
    """
    parent = video_path.parent
    if not parent.exists():
        return []

    full_prefix = video_path.name.lower() + "."
    stem_lower = video_path.stem.lower()
    has_still_sibling = is_live_photo_companion(video_path)

    matched: list[Path] = []
    for candidate in sorted(parent.iterdir()):
        if not candidate.is_file() or candidate.suffix.lower() != ".json":
            continue
        cname_lower = candidate.name.lower()
        if cname_lower.startswith(full_prefix):
            matched.append(candidate)
        elif not has_still_sibling and cname_lower == f"{stem_lower}.json":
            matched.append(candidate)
    return matched


def read_sidecar_photo_taken_day(
    video_path: Path, tz_offset_hours: float = 8.0
) -> str | None:
    """從配對 Takeout JSON 讀取 photoTakenTime（忽略僅有上傳時間 creationTime）。"""
    for sidecar in find_matching_sidecars(video_path):
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except Exception:
            continue
        taken = data.get("photoTakenTime")
        if isinstance(taken, dict) and taken.get("timestamp"):
            day = format_timestamp_to_day(taken["timestamp"], tz_offset_hours=tz_offset_hours)
            if day:
                return day
    return None


def probe_video_creation_time(video_path: Path, timeout_sec: int = 20) -> str | None:
    """呼叫 ffprobe 讀取影片內嵌的拍攝時間（QuickTime / MP4 tags）。"""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None

    # 優先順序：Apple QuickTime 含時區拍攝時間 -> format creation_time -> stream creation_time
    tag_sources: list[dict] = []
    fmt = info.get("format")
    if isinstance(fmt, dict) and isinstance(fmt.get("tags"), dict):
        tag_sources.append(fmt["tags"])
    for stream in info.get("streams") or []:
        if isinstance(stream, dict) and isinstance(stream.get("tags"), dict):
            tag_sources.append(stream["tags"])

    preferred_keys = (
        "com.apple.quicktime.creationdate",
        "creation_time",
        "date",
    )
    for key in preferred_keys:
        for tags in tag_sources:
            for k, v in tags.items():
                if k.lower() == key and v:
                    return str(v)
    return None


def resolve_video_date_day(
    video_path: Path,
    *,
    ffprobe_raw_time: str | None = None,
    use_ffprobe: bool = False,
    tz_offset_hours: float = 8.0,
) -> DateResolution:
    """依嚴謹優先序提取影片真實拍攝日（YYYY-MM-DD），絕不以檔案 mtime 臆測。"""
    # 1. Takeout Sidecar JSON photoTakenTime
    sidecar_day = read_sidecar_photo_taken_day(video_path, tz_offset_hours=tz_offset_hours)
    if sidecar_day:
        return DateResolution(date_day=sidecar_day, source="SIDECAR_JSON", confidence="HIGH")

    # 2. 影片內嵌拍攝中繼資料（ffprobe）
    raw_meta = ffprobe_raw_time
    if raw_meta is None and use_ffprobe:
        raw_meta = probe_video_creation_time(video_path)
    meta_day = parse_iso_datetime_to_day(raw_meta, tz_offset_hours=tz_offset_hours)
    if meta_day:
        return DateResolution(date_day=meta_day, source="FFPROBE", confidence="HIGH")

    # 3. 檔名內建日期
    name_day = parse_date_from_filename(video_path.name)
    if name_day:
        return DateResolution(date_day=name_day, source="FILENAME", confidence="MEDIUM")

    return DateResolution(date_day=None, source="NONE", confidence="NONE")


def is_live_photo_companion(video_path: Path) -> bool:
    """判斷影片是否為 iPhone Live Photo 配對短片（同目錄存在同名靜態圖檔）。"""
    parent = video_path.parent
    if not parent.exists():
        return False
    target_stem = video_path.stem.lower()
    for sibling in parent.iterdir():
        if not sibling.is_file():
            continue
        if sibling.suffix.lower() in LIVE_PHOTO_STILL_EXTENSIONS and sibling.stem.lower() == target_stem:
            return True
    return False


def extract_original_stem(stem: str, known_names: Iterable[str] = ()) -> str:
    """剝離本工具先前套用的「YYYY-MM-DD_」與已知人名前綴，確保 A->B 升級冪等不疊字。"""
    current = stem
    known_clean = {
        sanitize_filename_token(n)
        for n in known_names
        if sanitize_filename_token(n)
    }

    # 先剝離一個或多個開頭 YYYY-MM-DD_ 前綴
    while True:
        match = _NORMALIZED_DATE_PREFIX_RE.match(current)
        if not match:
            break
        remainder = match.group(2)
        if not remainder:
            break
        current = remainder

    # 若剝完日期後開頭有先前本工具插入的已知人名片段（以底線分隔），一併剝離，但至少保留最後一段原尾碼
    if known_clean and "_" in current:
        parts = current.split("_")
        idx = 0
        while idx < len(parts) - 1 and parts[idx] in known_clean:
            idx += 1
        if idx > 0:
            current = "_".join(parts[idx:])

    return current or stem


def build_standardized_video_name(
    original_filename: str,
    date_day: str,
    people: Sequence[str] = (),
    *,
    known_names: Iterable[str] = (),
    max_people: int = 3,
    max_stem_length: int = 120,
) -> str:
    """依使用者規格產生標準影片檔名（日期保留到天 YYYY-MM-DD）。

    格式：
    - 有辨識到人物：YYYY-MM-DD_人名1_人名2_原檔名尾碼.副檔名
    - 未辨識到人物：YYYY-MM-DD_原檔名尾碼.副檔名
    """
    path_obj = Path(original_filename)
    ext = path_obj.suffix

    # 去重並清理人名（維持原順序，上限 max_people）
    clean_people: list[str] = []
    seen: set[str] = set()
    for person in people:
        token = sanitize_filename_token(person)
        if token and token not in seen:
            seen.add(token)
            clean_people.append(token)
        if len(clean_people) >= max(0, max_people):
            break

    all_known = set(known_names) | set(clean_people)
    orig_stem = sanitize_filename_token(extract_original_stem(path_obj.stem, known_names=all_known))
    if not orig_stem:
        orig_stem = "VIDEO"

    tokens = [date_day, *clean_people, orig_stem]
    combined = "_".join(tokens)
    if len(combined) > max_stem_length:
        # 優先保留日期與人名，截短過長原檔名尾碼
        prefix = "_".join([date_day, *clean_people])
        remain = max(8, max_stem_length - len(prefix) - 1)
        combined = f"{prefix}_{orig_stem[-remain:]}"

    return f"{combined}{ext}"


def build_sidecar_target_name(
    old_video_name: str, new_video_name: str, sidecar_name: str
) -> str:
    """將配對 JSON Sidecar 檔名前綴同步替換成新影片檔名。"""
    if sidecar_name.lower().startswith(old_video_name.lower() + "."):
        suffix = sidecar_name[len(old_video_name) :]
        return f"{new_video_name}{suffix}"
    old_stem = Path(old_video_name).stem
    new_stem = Path(new_video_name).stem
    if sidecar_name.lower() == f"{old_stem.lower()}.json":
        return f"{new_stem}.json"
    return sidecar_name


def plan_video_renames(
    video_entries: Sequence[dict],
    *,
    known_names: Iterable[str] = (),
    max_people: int = 3,
    skip_live_photos: bool = True,
    sync_sidecar_json: bool = True,
) -> list[RenamePlanItem]:
    """根據掃描結果產生防撞名、冪等、含 Sidecar 配對的改名計畫表。

    每筆 video_entries 需包含：
    - path: str | Path
    - date_day: str | None
    - date_source: str
    - people: list[str]
    """
    plan: list[RenamePlanItem] = []
    # 追蹤各目錄下已預訂的目標檔名（小寫比對，相容 Windows 與 Drive）
    reserved_by_dir: dict[Path, set[str]] = {}

    for entry in video_entries:
        video_path = Path(entry["path"])
        parent = video_path.parent
        if parent not in reserved_by_dir:
            existing = {p.name.lower() for p in parent.iterdir()} if parent.exists() else set()
            reserved_by_dir[parent] = existing

        people = list(entry.get("people") or [])
        date_day = entry.get("date_day")
        date_source = str(entry.get("date_source") or "NONE")

        if skip_live_photos and is_live_photo_companion(video_path):
            plan.append(
                RenamePlanItem(
                    video_path=str(video_path),
                    old_name=video_path.name,
                    new_name=video_path.name,
                    date_day=date_day or "",
                    date_source=date_source,
                    people=people,
                    status="SKIP_LIVE_PHOTO",
                    reason="偵測到同目錄存在同名靜態圖片，保護 Live Photo 不拆散",
                )
            )
            continue

        if not date_day:
            plan.append(
                RenamePlanItem(
                    video_path=str(video_path),
                    old_name=video_path.name,
                    new_name=video_path.name,
                    date_day="",
                    date_source=date_source,
                    people=people,
                    status="SKIP_NO_DATE",
                    reason="無可靠拍攝日期（不臆測日期，略過改名）",
                )
            )
            continue

        proposed = build_standardized_video_name(
            video_path.name,
            date_day,
            people,
            known_names=known_names,
            max_people=max_people,
        )

        if proposed == video_path.name:
            plan.append(
                RenamePlanItem(
                    video_path=str(video_path),
                    old_name=video_path.name,
                    new_name=video_path.name,
                    date_day=date_day,
                    date_source=date_source,
                    people=people,
                    status="UNCHANGED",
                    reason="檔名已符合規格",
                )
            )
            continue

        # 衝突避讓：若目標檔名已被其他檔案占用，自動補 __2, __3...
        reserved = reserved_by_dir[parent]
        final_name = proposed
        if final_name.lower() != video_path.name.lower() and final_name.lower() in reserved:
            stem = Path(proposed).stem
            ext = Path(proposed).suffix
            counter = 2
            while f"{stem}__{counter}{ext}".lower() in reserved:
                counter += 1
            final_name = f"{stem}__{counter}{ext}"

        reserved.discard(video_path.name.lower())
        reserved.add(final_name.lower())

        sidecar_pairs: list[tuple[str, str]] = []
        if sync_sidecar_json:
            for sc in find_matching_sidecars(video_path):
                new_sc_name = build_sidecar_target_name(video_path.name, final_name, sc.name)
                if new_sc_name != sc.name:
                    new_sc_path = sc.parent / new_sc_name
                    if new_sc_name.lower() not in reserved:
                        reserved.discard(sc.name.lower())
                        reserved.add(new_sc_name.lower())
                        sidecar_pairs.append((str(sc), str(new_sc_path)))

        plan.append(
            RenamePlanItem(
                video_path=str(video_path),
                old_name=video_path.name,
                new_name=final_name,
                date_day=date_day,
                date_source=date_source,
                people=people,
                sidecar_pairs=sidecar_pairs,
                status="READY",
                reason="",
            )
        )

    return plan


def export_rename_plan_csv(plan: Sequence[RenamePlanItem], csv_path: Path) -> None:
    """輸出含 UTF-8 BOM 的 CSV 計畫表（Excel 直接開不亂碼），供人工審核或微調。"""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "status",
                "date_day",
                "date_source",
                "people",
                "old_name",
                "new_name",
                "sidecar_count",
                "video_path",
                "reason",
            ]
        )
        for item in plan:
            writer.writerow(
                [
                    item.status,
                    item.date_day,
                    item.date_source,
                    ",".join(item.people),
                    item.old_name,
                    item.new_name,
                    len(item.sidecar_pairs),
                    item.video_path,
                    item.reason,
                ]
            )


def apply_csv_overrides(plan: Sequence[RenamePlanItem], csv_path: Path) -> list[RenamePlanItem]:
    """讀取使用者在 CSV 計畫表手動微調過的 new_name / status，套用回改名計畫。"""
    if not csv_path.exists():
        return list(plan)

    overrides: dict[str, tuple[str, str]] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            vpath = (row.get("video_path") or "").strip()
            if not vpath:
                continue
            overrides[vpath] = (
                (row.get("status") or "").strip(),
                (row.get("new_name") or "").strip(),
            )

    updated: list[RenamePlanItem] = []
    for item in plan:
        if item.video_path in overrides:
            ov_status, ov_new_name = overrides[item.video_path]
            if ov_status and ov_status != item.status:
                item.status = ov_status
            if ov_new_name and ov_new_name != item.new_name:
                # 清理使用者可能誤輸入的非法字元，確保副檔名一致
                old_ext = Path(item.old_name).suffix
                cand_stem = sanitize_filename_token(Path(ov_new_name).stem)
                if cand_stem:
                    final_new_name = f"{cand_stem}{old_ext}"
                    item.new_name = final_new_name
                    item.sidecar_pairs = [
                        (
                            old_sc,
                            str(
                                Path(old_sc).parent
                                / build_sidecar_target_name(
                                    item.old_name, final_new_name, Path(old_sc).name
                                )
                            ),
                        )
                        for old_sc, _ in item.sidecar_pairs
                    ]
                    if final_new_name == item.old_name:
                        item.status = "UNCHANGED"
        updated.append(item)
    return updated


def execute_rename_plan(
    plan: Sequence[RenamePlanItem],
    undo_log_path: Path,
    *,
    dry_run: bool = True,
) -> dict:
    """執行改名計畫並寫入可一鍵還原的 JSON 日誌（預設 dry_run=True）。"""
    ready_items = [item for item in plan if item.status == "READY" and item.old_name != item.new_name]
    summary = {
        "dry_run": dry_run,
        "ready_count": len(ready_items),
        "renamed_videos": 0,
        "renamed_sidecars": 0,
        "skipped_existing": 0,
        "errors": [],
    }
    if dry_run or not ready_items:
        return summary

    batch_records: list[dict] = []
    for item in ready_items:
        src = Path(item.video_path)
        dst = src.parent / item.new_name
        if not src.exists():
            summary["errors"].append(f"來源不存在：{src}")
            continue
        if dst.exists() and src.resolve() != dst.resolve():
            summary["skipped_existing"] += 1
            summary["errors"].append(f"目標已存在略過：{dst}")
            continue

        try:
            src.rename(dst)
            summary["renamed_videos"] += 1
        except OSError as exc:
            summary["errors"].append(f"影片改名失敗 {src.name}: {exc}")
            continue

        renamed_scs: list[dict[str, str]] = []
        for old_sc_str, new_sc_str in item.sidecar_pairs:
            old_sc = Path(old_sc_str)
            new_sc = Path(new_sc_str)
            if not old_sc.exists() or new_sc.exists():
                continue
            try:
                old_sc.rename(new_sc)
                renamed_scs.append({"old_path": str(old_sc), "new_path": str(new_sc)})
                summary["renamed_sidecars"] += 1
            except OSError as exc:
                summary["errors"].append(f"Sidecar 改名失敗 {old_sc.name}: {exc}")

        batch_records.append(
            {
                "old_path": str(src),
                "new_path": str(dst),
                "sidecars": renamed_scs,
            }
        )

    if batch_records:
        undo_log_path.parent.mkdir(parents=True, exist_ok=True)
        history: list[dict] = []
        if undo_log_path.exists():
            try:
                loaded = json.loads(undo_log_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    history = loaded
            except Exception:
                history = []
        history.append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "records": batch_records,
            }
        )
        tmp_log = undo_log_path.with_suffix(".tmp.json")
        tmp_log.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_log.replace(undo_log_path)

    return summary


def undo_rename_log(undo_log_path: Path, *, all_batches: bool = False) -> dict:
    """依 Undo 日誌安全還原最近一批（或全部）已改名的影片與 Sidecar JSON。"""
    result = {
        "restored_videos": 0,
        "restored_sidecars": 0,
        "batches_reverted": 0,
        "errors": [],
    }
    if not undo_log_path.exists():
        result["errors"].append(f"找不到還原日誌：{undo_log_path}")
        return result

    history = json.loads(undo_log_path.read_text(encoding="utf-8"))
    if not isinstance(history, list) or not history:
        return result

    batches_to_revert = list(reversed(history)) if all_batches else [history[-1]]
    remaining_history = [] if all_batches else history[:-1]

    for batch in batches_to_revert:
        records = batch.get("records") or []
        for rec in reversed(records):
            new_p = Path(rec["new_path"])
            old_p = Path(rec["old_path"])
            if new_p.exists():
                if old_p.exists():
                    result["errors"].append(f"原路徑已存在，略過覆蓋：{old_p}")
                else:
                    try:
                        new_p.rename(old_p)
                        result["restored_videos"] += 1
                    except OSError as exc:
                        result["errors"].append(f"還原影片失敗 {new_p.name}: {exc}")

            for sc in reversed(rec.get("sidecars") or []):
                sc_new = Path(sc["new_path"])
                sc_old = Path(sc["old_path"])
                if sc_new.exists() and not sc_old.exists():
                    try:
                        sc_new.rename(sc_old)
                        result["restored_sidecars"] += 1
                    except OSError as exc:
                        result["errors"].append(f"還原 Sidecar 失敗 {sc_new.name}: {exc}")
        result["batches_reverted"] += 1

    tmp_log = undo_log_path.with_suffix(".tmp.json")
    tmp_log.write_text(json.dumps(remaining_history, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_log.replace(undo_log_path)
    return result


def match_face_embeddings_to_people(
    frame_face_embeddings: Sequence[Sequence[float]],
    person_prototypes: dict[str, Sequence[Sequence[float]]],
    *,
    similarity_threshold: float = 0.45,
    min_hits: int = 2,
    total_sampled_frames: int = 10,
    max_people: int = 3,
) -> list[dict]:
    """將一支影片抽幀出的所有人臉向量，與 A+B 雙軌人臉原型庫比對並排序。

    - 所有輸入向量會自動 L2 正規化，確保餘弦相似度準確。
    - 單一影片中，若總抽幀數 <= 3（極短片），門檻自動放寬為 min(min_hits, 1)。
    - 回傳依命中次數（再依最高相似度）排序的人物清單：
      [{"name": "小明", "hits": 5, "max_similarity": 0.72}, ...]
    """
    import math

    def _normalize(vec: Sequence[float]) -> list[float] | None:
        norm = math.sqrt(sum(float(x) * float(x) for x in vec))
        if norm <= 1e-12:
            return None
        return [float(x) / norm for x in vec]

    def _dot(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))

    if not frame_face_embeddings or not person_prototypes:
        return []

    norm_prototypes: dict[str, list[list[float]]] = {}
    for name, proto_list in person_prototypes.items():
        clean_name = sanitize_filename_token(name)
        if not clean_name:
            continue
        cleaned_vecs = [v for raw in proto_list if (v := _normalize(raw)) is not None]
        if cleaned_vecs:
            norm_prototypes[clean_name] = cleaned_vecs

    if not norm_prototypes:
        return []

    hits_count: dict[str, int] = {}
    best_sim: dict[str, float] = {}

    for raw_face in frame_face_embeddings:
        face_vec = _normalize(raw_face)
        if face_vec is None:
            continue
        best_person = None
        best_score = -1.0
        for name, protos in norm_prototypes.items():
            score = max(_dot(face_vec, p) for p in protos)
            if score > best_score:
                best_score = score
                best_person = name
        if best_person is not None and best_score >= similarity_threshold:
            hits_count[best_person] = hits_count.get(best_person, 0) + 1
            best_sim[best_person] = max(best_sim.get(best_person, 0.0), best_score)

    effective_min_hits = 1 if total_sampled_frames <= 3 else max(1, min_hits)
    qualified = [
        {
            "name": name,
            "hits": count,
            "max_similarity": round(best_sim[name], 4),
        }
        for name, count in hits_count.items()
        if count >= effective_min_hits
    ]
    qualified.sort(key=lambda item: (-item["hits"], -item["max_similarity"], item["name"]))
    return qualified[: max(0, max_people)]
