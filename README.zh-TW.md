# Google 相簿 Takeout 整理工具 v1.4.0

**繁體中文** | [English](README.md)

安全、完全在本機執行、只複製不改寫的 Google Photos／Google Takeout 整理工具。它會先建立清冊與人工確認報告，再匯出與驗證整理結果。

`Takeout → 分析 → 人工確認 → 整理 → 驗證`

輸出資料夾規格：[docs/匯出資料夾邏輯.txt](docs/匯出資料夾邏輯.txt)｜雲端版工作台：[colab/README.md](colab/README.md)。

## 專案概念與開發原因

本工具把 Google Takeout 多分卷中的媒體及 Sidecar 轉成可核對的清冊與分類輸出。開發動機是下載後的檔案時間不一定等於拍攝時間，分卷又可能把媒體和中繼資料拆開，直接按檔案時間歸檔容易分類錯誤。

設計採「分析 → 人工確認 → 複製 → 雜湊驗證」，來源不改寫，輸出不重新壓縮影像或重寫 EXIF。它聚焦 Takeout 的安全歸檔；日期不明確就保留在人工確認區，而非猜一個日期。

**典型流程**：加入同批全部分卷 → 檢查來源與容量 → 整理 → 查看 Review／Unknown-Date → 核對 verification.json。

```mermaid
flowchart TD
    A["加入 Google Takeout ZIP / 資料夾\n(來源唯讀，絕不修改原檔)"] --> B["analyze：ZIP 安全解壓與跨卷掃描\n(Zip Bomb 攔截、CP437/Big5 修復、Phase-by-Phase JSON 配對)"]
    B --> C["date_resolver：日期仲裁"]

    C --> D{"日期來源判別"}
    D -->|"JSON 與 EXIF 矛盾"| E["Review/Date-Conflict/"]
    D -->|"Sidecar 不明確 / 無效 JSON"| F["Review/Ambiguous-Sidecar/\n或 Review/Invalid-JSON/"]
    D -->|"僅有上傳時間或 mtime"| G["Review/Low-Confidence-Date/"]
    D -->|"無法判定日期"| H["Unknown-Date/"]
    D -->|"EXIF / JSON / 檔名 / 相簿明確日期"| I["SHA-256 重複檢測 +\nLive Photo / RAW 成對綁定"]

    I --> J{"是否為重複副本?"}
    J -->|"主檔案"| K["Photos_Archive/年/月/"]
    J -->|"SHA-256 相同副本"| L["Duplicates/年/月/"]

    E & F & G & H & K & L --> M["exporter：Copy-only 原子複製\n寫入 .gpto-part 暫存 → 成功才改名\n(同名不同內容自動遞增 __2，絕不覆寫)"]
    M --> N["產出 manifest.json、verification.json\n與繁中互動式 HTML5 報告"]
```

## 功能

- **Copy-only 安全性**：不移動、不修改、不刪除、不覆寫原始 Takeout ZIP 或資料夾；匯出寫入採 `.gpto-part` 暫存檔原子改名，中斷或磁碟滿時自動清除殘缺檔，同名不同內容自動遞增 `__2` 避讓。
- **Live Photo 與 RAW 成對綁定**：自動將 iPhone Live Photo（`.HEIC` 照片 ＋ `.MOV` 動態短影片）與單眼相機 RAW+JPEG 視為同一組資產；短影片與 RAW 繼承拍攝日期並歸檔於同一年月資料夾，遇同名衝撞時同步更名，保持動態照片播放相容性。
- **全域階段式 (Phase-by-Phase) 配對**：同目錄精確 ➜ 跨卷同路徑 ➜ 跨卷根目錄 ➜ 字首匹配嚴格階段式推進，杜絕跨多卷 ZIP 時低階候補搶佔高階 Sidecar JSON。
- **日期仲裁與低信心分流**：仲裁順序為「EXIF 拍攝時間 ➜ Google JSON 拍攝時間 ➜ JSON 上傳時間 ➜ 檔名日期 ➜ 相簿目錄 ➜ 檔案修改時間 (mtime)」。只靠上傳時間或 mtime 的檔案不是拍攝日期，會放進 `Review/Low-Confidence-Date` 交人工確認。
- **ZIP 安全防護與老舊 CP437/Big5 轉碼**：內建 1000:1 Zip Bomb 膨脹率攔截防護與符號連結過濾；自動修復早期 Windows 壓縮未標記 UTF-8 的繁體中文檔名。
- **繁體中文互動式 HTML5 報告**：匯出後產出直覺報告，支援即時關鍵字搜尋、7 大分類篩選按鈕（含 Live Photo 成對、重複副本、待人工確認）與狀態徽章。
- **重複檔隔離與完整性驗證**：以 SHA-256 分組完全相同的檔案並自動隔離副本；整理後逐檔比對大小與 SHA-256 雜湊，確保資料零失真。
- **Google Colab 雲端工作台（v1.4.0 新增）**：`colab/` 提供增量整理（支援本地 SSD 暫存防 FUSE Errno 107 斷線）、AI 人臉與 CLIP 搜圖、老照片修復筆記本；詳見 [colab/README.md](colab/README.md)。

## 系統需求

- Windows 10／11
- Python 3.13 以上（64 位元）
- 首次啟動需網路連線，以安裝 `Pillow`、`pillow-heif` 與 `PySide6`

## 啟動方式

在專案資料夾雙擊 **`RUN.bat`**。

- **不打包 EXE**：直接以 Python／`.venv` 執行，降低辦公室防毒軟體誤判的機率。
- **首次自動設定**：啟動器會偵測 Python 3.13+、建立 `.venv`，並安裝 `requirements.txt`。
- **後續靜默啟動**：環境就緒後會使用 `pythonw.exe`，不保留黑色命令列視窗。
- **命令列**：依下方 CLI 段完成專案模組安裝後，可執行 `.venv\Scripts\python.exe -B -s -m google_photos_takeout_organizer.gui`，避免套用全域 Python；RUN.bat 則由啟動器直接載入 src，不要求 editable 安裝。

## GUI 操作流程

1. 加入一個或多個 Google Takeout ZIP。多分卷建議一次加入，以完整配對中繼資料。
2. 選擇整理輸出資料夾。
3. 點擊開始整理，工具依序執行「分析 → Copy-only 整理 → SHA-256 驗證」。
4. 完成後可開啟整理結果、人工確認資料夾與詳細報告。

## 大容量 Takeout

- **安全續作**：取消或非正常中斷後，會保留 `.gpto_work/session.json` 與已安全複製的檔案。續作前會核對來源 ZIP 路徑、大小與修改時間；既有檔案只有在大小與 SHA-256 都一致時才會略過。
- **磁碟空間預檢**：開始前以 ZIP 總大小的 2.5 倍估算需求；不足時不會開始整理。
- **拖曳 ZIP**：可直接將一或多個 `.zip` 從檔案總管拖入視窗；重複項目會略過。
- **背景整理**：按「—」縮小到 Windows 右下系統列，整理會持續執行；按「×」則會要求確認並安全停止。
- **清除暫存資料**：僅在驗證成功後顯示，且只會刪除 `.gpto_work`，不會刪除正式輸出、清冊或報告。

## 輸出結構

```text
<output>/
├── Photos_Archive/    # 主要照片與影片歸檔
├── Duplicates/        # 完全相同的重複檔案
├── Review/            # 需人工確認項目
│   ├── Date-Conflict/         # JSON 與 EXIF 日期衝突
│   ├── Ambiguous-Sidecar/     # Sidecar 對應不明確
│   ├── Invalid-JSON/          # JSON 格式損毀或無效
│   └── Low-Confidence-Date/   # 僅有上傳時間或 mtime 的保底日期
├── Unknown-Date/      # 無法可靠判定日期的媒體
├── manifest.json      # 來源、雜湊與輸出路徑清冊
└── verification.json  # SHA-256 完整性驗證報告
```

原始 Takeout 永遠不會被改寫、重新壓縮、移動或刪除；照片與影片的 EXIF 也不會被重寫。

## CLI

以下指令在專案根目錄執行。先用 `pwsh -NoProfile -File scripts/start_gui.ps1 -NoLaunch` 準備環境，再以 `.venv\Scripts\python.exe -s -m pip install --no-deps -e .` 安裝專案模組。這是安裝流程，可能建立環境與下載缺少套件，不是唯讀檢查；本輪文件更新未執行安裝。

inputs／work／output 是範例名稱，請換成實際來源與獨立輸出位置。

```powershell
.venv\Scripts\python.exe -B -s -m google_photos_takeout_organizer.cli analyze .\inputs\Takeout-001.zip --work .\work
.venv\Scripts\python.exe -B -s -m google_photos_takeout_organizer.cli export --manifest .\work\manifest.json --output .\output\GooglePhotos_Archive
.venv\Scripts\python.exe -B -s -m google_photos_takeout_organizer.cli verify --manifest .\output\GooglePhotos_Archive\manifest.json --output .\output\GooglePhotos_Archive
```

## 已知 Bug、限制與疑難排解

以下區分已確認問題、功能限制及待驗證項目；歷史修正不代表舊發行包已自動更新，也不代表本次文件更新重新完成所有功能測試。

| 狀態 | 情境 | 處理方式 |
|---|---|---|
| 資料限制 | Sidecar 缺失、跨分卷未完整加入或日期來源互相矛盾。 | 加入同批全部分卷，檢查 Review／Unknown-Date；雜湊一致只證明內容完整，不證明日期判讀正確。 |
| 容量限制 | ZIP 大小的 2.5 倍只是容量預估。 | 處理中持續確認可用空間；高壓縮率、大量重複輸出與其他程式寫入會影響實際需求。 |
| 續作限制 | 續作要求來源路徑、大小與修改時間符合先前工作階段。 | 保留原來源和工作資料，不任意搬動 .gpto_work；先查清差異再續作。 |

日期來源優先序、UTC+8 日期衝突與 GUI／啟動相容性的歷史修正見 [CHANGELOG.md](CHANGELOG.md)。目前工作區以 Python 3.13 專案環境驗證；規格允許較新版本，不代表每個版本與乾淨電腦已實測。

### 問題回報

請提供使用版本／啟動方式、作業系統與相關環境、重現步驟、預期及實際結果，以及去識別的錯誤訊息或最小樣本。先保留現場與來源資料；不要附真實案件、完整帳號、密碼、Token 或 API Key。版本修正以對應原始碼與發行包為準。


### Windows 首次安裝路徑限制

首次安裝 PySide6 時，套件內部檔名可能使完整路徑超過未啟用長路徑支援的 Windows 限制。若安裝訊息出現 Long Path 或深層檔案找不到，請將整個專案複製到較短的資料夾後再執行 RUN.bat；中文與空白本身可用。不需要變更系統設定，既有來源 ZIP 也不需搬移。首次安裝仍需要網路。
