# 14_Google-Photos-Takeout-Organizer Agent 開發規範

本專案遵循目前有效之全域開發憲法；本檔僅定義專案專屬規則與例外。

## 1. 技術棧與執行邊界
- **主力架構**：Python 3.13 + PySide6 (Qt GUI) + Pillow / `pillow-heif`；採本機 `.venv` 與薄啟動器 `RUN.bat` ➜ `scripts/start_gui.ps1`。
- **輸出結構參考**：輸出資料夾規格見 `docs/匯出資料夾邏輯.txt`；來源與輸出目錄絕不可重疊。

## 2. 原始資產安全與資料完整性邊界
- **來源唯讀與只複製原則**：Google Takeout 壓縮檔與來源資料夾一律為唯讀輸入；匯出僅允許 **Copy-only + Manifest 驅動**，嚴禁就地修改、搬移、刪除、重新壓縮原始影像或重寫 EXIF。
- **日期信心與人工確認區**：時間推斷優先序為 EXIF ➜ Google JSON 拍攝時間 ➜ JSON `creationTime` ➜ 檔名 ➜ 資料夾 ➜ 檔案系統 `mtime`；僅靠 `creationTime` 或 `mtime` 判斷者須置於 `Review/Low-Confidence-Date`，無效時間保留於 `Unknown-Date`，**不得憑空臆測拍攝日期**。
- **成對檔案與防禦**：維持 iPhone Live Photo（`.HEIC` + `.MOV`）與 RAW+JPEG 成對綁定、多卷跨檔 Sidecar 配對、SHA-256 去重與輸出驗證（`verification.json`），以及 ZIP Bomb 壓縮比上限、Symlink 過濾與舊版 CP437/Big5 中文檔名還原。

## 3. 核心驗證方式
- 修改掃描、配對、匯出或介面邏輯後，必須以專案虛擬環境執行測試：
  ```powershell
  .venv\Scripts\python.exe -m pytest tests/ -q
  ```
