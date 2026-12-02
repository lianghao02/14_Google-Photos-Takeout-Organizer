"""測試影片人物辨識與規格化命名核心邏輯（TOOL 04）。"""
from __future__ import annotations

import json
from pathlib import Path

from google_photos_takeout_organizer.video_naming import (
    apply_csv_overrides,
    build_standardized_video_name,
    execute_rename_plan,
    export_rename_plan_csv,
    is_live_photo_companion,
    match_face_embeddings_to_people,
    plan_video_renames,
    resolve_video_date_day,
    undo_rename_log,
)


def test_resolve_video_date_priority_and_no_guessing(tmp_path: Path) -> None:
    # 1. Sidecar JSON photoTakenTime 優先（2023-12-16 00:47:58 UTC -> 台灣時間同日 08:47）
    vid1 = tmp_path / "IMG_7521.MOV"
    vid1.write_bytes(b"fake-mov")
    sc1 = tmp_path / "IMG_7521.MOV.supplemental-metadata.json"
    sc1.write_text(
        json.dumps({"photoTakenTime": {"timestamp": "1702687678"}}),
        encoding="utf-8",
    )
    res1 = resolve_video_date_day(vid1, ffprobe_raw_time="2020-01-01T00:00:00Z")
    assert res1.date_day == "2023-12-16"
    assert res1.source == "SIDECAR_JSON"

    # 2. 無 Sidecar photoTakenTime 時吃 ffprobe 拍攝時間（含 UTC 跨日轉 UTC+8）
    vid2 = tmp_path / "MVI_1909.MOV"
    vid2.write_bytes(b"fake-mov")
    res2 = resolve_video_date_day(vid2, ffprobe_raw_time="2024-05-05T18:30:00Z")
    assert res2.date_day == "2024-05-06"
    assert res2.source == "FFPROBE"

    # 3. 退回檔名內建日期（VID20231216084758.mp4）
    vid3 = tmp_path / "VID20231216084758.mp4"
    vid3.write_bytes(b"fake-mp4")
    res3 = resolve_video_date_day(vid3)
    assert res3.date_day == "2023-12-16"
    assert res3.source == "FILENAME"

    # 4. 僅有 creationTime（上傳日）且檔名無日期時，絕不臆測
    vid4 = tmp_path / "PC030243.MOV"
    vid4.write_bytes(b"fake-mov")
    sc4 = tmp_path / "PC030243.MOV.json"
    sc4.write_text(
        json.dumps({"creationTime": {"timestamp": "1702687678"}}),
        encoding="utf-8",
    )
    res4 = resolve_video_date_day(vid4)
    assert res4.date_day is None
    assert res4.source == "NONE"


def test_standardized_name_idempotent_a_to_b_upgrade() -> None:
    # 模式 A：只留日期到天
    name_a = build_standardized_video_name("IMG_7521.MOV", "2023-12-16", [])
    assert name_a == "2023-12-16_IMG_7521.MOV"

    # 從模式 A 結果再升級模式 B（補上人物，絕不疊加兩次日期）
    name_b = build_standardized_video_name(
        name_a,
        "2023-12-16",
        ["小明", "媽媽", "小明", "爸爸", "阿公"],
        known_names=["小明", "媽媽", "爸爸", "阿公"],
        max_people=3,
    )
    assert name_b == "2023-12-16_小明_媽媽_爸爸_IMG_7521.MOV"

    # 再次重新辨識（人名修正），依然冪等且只保留一份日期與新人物
    name_b2 = build_standardized_video_name(
        name_b,
        "2023-12-16",
        ["媽媽"],
        known_names=["小明", "媽媽", "爸爸", "阿公"],
    )
    assert name_b2 == "2023-12-16_媽媽_IMG_7521.MOV"


def test_live_photo_protection_sidecar_sync_collision_and_undo(tmp_path: Path) -> None:
    # Live Photo 配對（應略過不拆散）
    live_heic = tmp_path / "IMG_1001.HEIC"
    live_mov = tmp_path / "IMG_1001.MOV"
    live_heic.write_bytes(b"heic")
    live_mov.write_bytes(b"mov")
    assert is_live_photo_companion(live_mov) is True

    # 正常獨立影片 + Sidecar JSON
    vid = tmp_path / "IMG_7521.MOV"
    vid.write_bytes(b"video-content")
    sc = tmp_path / "IMG_7521.MOV.supplemental-metadata.json"
    sc.write_text('{"title": "IMG_7521.MOV"}', encoding="utf-8")

    # 故意先放一個同名目標檔測試撞名避讓
    preexisting = tmp_path / "2023-12-16_小明_IMG_7521.MOV"
    preexisting.write_bytes(b"existing-file")

    plan = plan_video_renames(
        [
            {"path": live_mov, "date_day": "2023-12-16", "date_source": "FILENAME", "people": ["小明"]},
            {"path": vid, "date_day": "2023-12-16", "date_source": "SIDECAR_JSON", "people": ["小明"]},
        ],
        known_names=["小明"],
    )
    assert plan[0].status == "SKIP_LIVE_PHOTO"
    assert plan[1].status == "READY"
    assert plan[1].new_name == "2023-12-16_小明_IMG_7521__2.MOV"
    assert len(plan[1].sidecar_pairs) == 1
    assert Path(plan[1].sidecar_pairs[0][1]).name == "2023-12-16_小明_IMG_7521__2.MOV.supplemental-metadata.json"

    # CSV 匯出 + 人工微調覆寫
    csv_path = tmp_path / "plan.csv"
    export_rename_plan_csv(plan, csv_path)
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    csv_text = csv_text.replace("2023-12-16_小明_IMG_7521__2.MOV", "2023-12-16_小明_慶生_IMG_7521.MOV")
    csv_path.write_text(csv_text, encoding="utf-8-sig")
    plan = apply_csv_overrides(plan, csv_path)
    assert plan[1].new_name == "2023-12-16_小明_慶生_IMG_7521.MOV"

    # Dry-run 不得改動檔案
    undo_log = tmp_path / "undo.json"
    dry_res = execute_rename_plan(plan, undo_log, dry_run=True)
    assert dry_res["ready_count"] == 1
    assert vid.exists()
    assert not undo_log.exists()

    # 正式執行改名
    real_res = execute_rename_plan(plan, undo_log, dry_run=False)
    assert real_res["renamed_videos"] == 1
    assert real_res["renamed_sidecars"] == 1
    assert not vid.exists()
    assert not sc.exists()
    assert (tmp_path / "2023-12-16_小明_慶生_IMG_7521.MOV").read_bytes() == b"video-content"
    assert (tmp_path / "2023-12-16_小明_慶生_IMG_7521.MOV.supplemental-metadata.json").exists()
    assert live_mov.exists()
    assert preexisting.read_bytes() == b"existing-file"

    # 一鍵還原
    undo_res = undo_rename_log(undo_log)
    assert undo_res["restored_videos"] == 1
    assert undo_res["restored_sidecars"] == 1
    assert vid.read_bytes() == b"video-content"
    assert sc.exists()


def test_match_face_embeddings_filters_single_frame_noise() -> None:
    prototypes = {
        "小明": [[1.0, 0.0, 0.0], [0.95, 0.05, 0.0]],
        "媽媽": [[0.0, 1.0, 0.0]],
        "路人甲": [[0.0, 0.0, 1.0]],
    }
    # 模擬長片抽 10 幀：小明 3 幀、媽媽 2 幀、路人甲只閃過 1 幀（應濾除）
    frames = [
        [0.98, 0.02, 0.0],
        [0.92, 0.08, 0.0],
        [0.99, 0.01, 0.0],
        [0.05, 0.99, 0.0],
        [0.02, 0.97, 0.0],
        [0.0, 0.0, 0.99],
    ]
    matched = match_face_embeddings_to_people(
        frames,
        prototypes,
        similarity_threshold=0.5,
        min_hits=2,
        total_sampled_frames=10,
    )
    assert [m["name"] for m in matched] == ["小明", "媽媽"]
    assert matched[0]["hits"] == 3
    assert matched[1]["hits"] == 2


def test_colab_notebooks_02_and_04_valid_json_and_python_syntax() -> None:
    import ast
    import warnings

    repo_root = Path(__file__).resolve().parent.parent
    for nb_name in ("02_AI人臉與搜圖工作台.ipynb", "04_影片人物辨識與規格化命名.ipynb"):
        nb_path = repo_root / "colab" / nb_name
        assert nb_path.exists(), f"缺少筆記本：{nb_path}"
        nb = json.loads(nb_path.read_text(encoding="utf-8"))
        assert isinstance(nb.get("cells"), list) and len(nb["cells"]) > 0
        for idx, cell in enumerate(nb["cells"]):
            if cell.get("cell_type") != "code":
                continue
            lines = [
                ("# " + line) if line.lstrip().startswith(("!", "%")) else line
                for line in cell.get("source", [])
            ]
            with warnings.catch_warnings():
                warnings.simplefilter("error", SyntaxWarning)
                ast.parse("".join(lines), filename=f"{nb_name}#cell{idx}")

