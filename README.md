# 🛡️ fnOS 4-3-2 企業級多雲端極速加密備份系統規劃書
> **Architecture & Operation Blueprint for Enterprise-Grade 4-3-2 Multi-Cloud Backup Solution**  
> *維護者：sam0324sam ｜ 核心引擎：Docker + Rclone + Python SRE 守衛 ｜ 版本：v4.3 (GD1 + GD3 + OD1 Multi-Cloud Edition)*

---

## 📑 目錄
1. [系統背景與設計原則](#一-系統背景與設計原則)
2. [系統拓撲與架構設計](#二-系統拓撲與架構設計)
3. [快速上手指南 (Quick Start)](#三-快速上手指南-quick-start)
4. [多階段備份流程與資料流向](#四-多階段備份流程與資料流向)
5. [儲存擴充與負載策略 (方案 A 循序填滿)](#五-儲存擴充與負載策略-方案-a-循序填滿)
6. [Docker 堆疊 GFS 階梯式生命週期規劃](#六-docker-堆疊-gfs-階梯式生命週期規劃)
7. [零信任安全與資安防禦體系](#七-零信任安全與資安防禦體系)
8. [SRE 監控、單集群熔斷隔離與 Telegram 維運戰報](#八-sre-監控單集群熔斷隔離與-telegram-維運戰報)
9. [災難復原手冊 (Disaster Recovery SOP)](#九-災難復原手冊-disaster-recovery-sop)
10. [日常維護與 CLI 指令手冊](#十-日常維護與-cli-指令手冊)

---

## 一、 系統背景與設計原則

本專案旨在為 fnOS NAS 打造一套**高可靠、防勒索病毒、跨雲商容災、多帳號異質、極速扇出、零運維**的 4-3-2 雲端自動化備份體系。

### 🌟 核心目標 (4-3-2 跨雲端雙巨頭容災鐵律)
* **4 份資料副本**：本地原始資料 + **GD1**（Google Drive 5TB 主儲存）+ **GD3**（Google Drive 5TB 獨立鏡像）+ **OD1**（Microsoft OneDrive 多帳號合流池）。
* **3 種不同介質/體系**：本地實體 NVMe/HDD 陣列 + Google Cloud 國際公有雲（雙獨立帳號 GD1/GD3）+ Microsoft 365 OneDrive 雲端儲存池（OD1）。
* **2 處以上實體異地隔離**：本地私有雲節點與兩大跨國公有雲生態系完全隔離，杜絕單一雲商帳號風控、配額限縮或區域故障。
* **動態自適應探索**：`scripts/sync_manager.py` 自動掃描 `config/rclone.conf` 中所有 `[*_union]` 區塊，增刪雲端集群完全無需改程式碼。

### 💎 設計原則
1. **零信任客戶端加密 (Client-side Zero-Trust)**：檔案離開 NAS 前於內存完成 XSalsa20 加密，雲端僅儲存 `.bin` 密文。全新部署建議一併啟用檔名/目錄加密與 `password2` 鹽值。
2. **只增不減 (Append-Only Copy)**：本地誤刪或遭受勒索病毒加密修改時，雲端歷史檔案**永不自動刪除**。
3. **冷熱資料分離 (Storage Tiering)**：守衛容器與高頻日誌置於高速 NVMe/SSD 池；主資料透過 `:ro,rslave` 唯讀掛載自大容量機械陣列。
4. **本地串流加密直灌 (Direct Local Multi-Cloud Streaming)**：以 `ThreadPoolExecutor` 並行推送至所有健康雲端，依據底層後端類型自動套用最佳化參數（僅對 Google Drive 啟用 `--drive-chunk-size=64M`）。
5. **單集群熔斷隔離 (Per-Cluster Circuit Breaker)**：單一雲端異常或空間耗盡時僅隔離該集群並發送告警，其餘健康集群持續完成備份，唯有全集群不可用時才中止任務。
6. **一致化 SQLite 快照與憑證脫敏打包**：Docker GFS 備份前先以 `sqlite3` 唯讀線上備份 API 產出一致化資料庫副本，並排除 `rclone.conf*`、`.env*` 等敏感憑證檔。

---

## 二、 系統拓撲與架構設計

```mermaid
graph TD
    subgraph Local_NAS ["🖥️ 本地 NAS (fnOS / Linux / Synology)"]
        SSD["高速應用池 (NVMe/SSD)<br>• backup-guard 守衛容器<br>• Docker 配置與 SQLite DB"]
        HDD["主資料儲存池 (RAID 陣列)<br>• 使用者目錄 (1000, 1001, 1002, 1003...)<br>• 共享目錄 (@team)"]
        Guard["backup-guard<br>(rclone-backup-guard Python 守衛)"]
        WebGUI["rclone-gui<br>(Port 5572/5573 認證儀表板)"]
        WebDAV["rclone-webdav<br>(Port 5574 OD1 唯讀 WebDAV)"]
    end

    subgraph Direct_Engine ["⚡ 本地串流加密分發引擎"]
        Crypt["XSalsa20 內存加密管道<br>動態掃描 rclone.conf 所有 [*_union]"]
    end

    subgraph Multi_Cloud ["☁️ 三獨立雲端異地容災 (GD1 + GD3 + OD1)"]
        GD1["☁️ GD1 谷歌主儲存 (gd1_union)<br>Google Drive 5TB"]
        GD3["☁️ GD3 谷歌獨立鏡像 (gd3_union)<br>Google Drive 5TB"]
        OD1["☁️ OD1 微軟合流池 (od1_union)<br>OneDrive 多帳號溢流池"]
    end

    HDD -->|唯讀增量掃描| Crypt
    SSD -.->|SQLite 一致化 + Docker GFS 打包| Crypt
    Crypt -->|並行直推| GD1
    Crypt -->|並行直推| GD3
    Crypt -->|並行直推| OD1

    Guard -->|每日排程與 6h 巡檢| TG["📱 Telegram 互動戰報機器人"]
```

---

## 三、 快速上手指南 (Quick Start)

### 1. Clone 儲存庫
```bash
git clone https://github.com/sam0324sam/fnos-onedrive-backup.git
cd fnos-onedrive-backup
```

### 2. 初始化設定檔與認證憑證
```bash
# 複製環境變數範本並鎖定權限
cp .env.example .env
chmod 600 .env

# 複製 Rclone 配置範本並鎖定權限
cp config/rclone.conf.example config/rclone.conf
chmod 600 config/rclone.conf
```
* **編輯 `.env`**：
  - 填入 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
  - **設定 Web GUI 與 WebDAV 強制認證帳密**：`RCLONE_GUI_USER`、`RCLONE_GUI_PASS`、`WEBDAV_USER`、`WEBDAV_PASSWORD`（`docker-compose.yml` 會強制檢查必填，未設定將拒絕啟動）。
  - **設定監聽介面**：`RCLONE_GUI_BIND` 與 `WEBDAV_BIND` 預設為 `127.0.0.1`（僅本機存取）；若需區網存取請明確設為 NAS 內網 IP（例：`192.168.31.5`）。
  - 依實際環境調整 `NAS_DATA_DIR`、`DOCKER_SRC_DIR`、`SYSTEM_BACKUP_DIR`、`RCLONE_IMAGE_TAG`、`OD_MIN_TOTAL_GB`、`LOG_MAX_MB`。
* **編輯 `config/rclone.conf`**：填入您的 Google Drive（`gd1_1`、`gd3_1`）與 OneDrive（`od1_1`...）Token 及加密密碼。

### 3. 一鍵啟動三服務容器
```bash
docker compose up -d --build
```
容器服務清單（`docker-compose.yml`）：
* `backup-guard`（容器名 `rclone-backup-guard`）：Python 守衛排程與多雲串流同步核心。
* `rclone-gui`（容器名 `rclone-web-dashboard`）：附帳號密碼認證之 Rclone Web Dashboard（Port `5572` / API `5573`）。
* `rclone-webdav`（容器名 `rclone-webdav-od1`）：附認證之 `od1_union:` 唯讀 WebDAV 服務（Port `5574`）。

### 4. 安裝主機裸機系統盤備份排程（選用）
若您掛載了系統備份隨身碟（`/mnt/system_backup`），請將排程範本安裝至主機 `/etc/cron.d/`：
```bash
sudo cp config/fnos_system_backup.cron.example /etc/cron.d/fnos_system_backup
sudo chmod 644 /etc/cron.d/fnos_system_backup
sudo chown root:root /etc/cron.d/fnos_system_backup
```

### 5. 驗證連線與發送首份戰報
```bash
# 檢查健康狀態與雲端容量（注意：docker compose exec 使用服務名稱 backup-guard）
docker compose exec backup-guard python3 /app/scripts/sync_manager.py --check-only

# 發送測試維運戰報至 Telegram
docker compose exec backup-guard python3 /app/scripts/sync_manager.py --test-report
```

---

## 四、 多階段備份流程與資料流向

系統由高韌性排程器（依 `YYYY-MM-DD` 與每 6 小時時段追蹤，不會因跨分鐘或前次任務耗時而漏跑）於每日 **`SYNC_SCHEDULE_TIME`（預設 02:00）** 自動啟動流水線：

### 1. 前置健康與單集群熔斷守衛
* 針對每個 `[*_union]` 獨立檢核連線、配額與 OneDrive 總容量防縮水門檻（`OD_MIN_TOTAL_GB`，預設 `1024 GB`）。
* 若單一集群異常或空間耗盡，自動將該集群隔離並推送警示，**其餘健康集群繼續執行備份**；僅當全集群不可用時才中止。

### 2. 階段 0：Docker 容器堆疊 GFS 快照（含一致化 SQLite 備份）
* **來源**：`/docker_src`（唯讀掛載 `${DOCKER_SRC_DIR}`）。
* **線上 SQLite 一致化**：打包前自動掃描 `*.sqlite3` / `*.db`（如 Vaultwarden `db.sqlite3`），透過 Python `sqlite3` 唯讀 URI `.backup()` 建立時間點一致快照，並於主封裝排除即時 `-wal` / `-shm` / `-journal`，改封裝一致副本；非 SQLite `.db` 會記錄警告並安全回退為一般打包。
* **敏感憑證脫敏排除**：自動排除 `rclone-backup/config/rclone.conf*`、`rclone-backup/.env*`、`rclone-backup/docker-compose.yml.bak*`、`rclone-backup/web-dist/*` 與各類快取/日誌。
* **熱打包容錯**：使用 GNU `tar --warning=no-file-changed` 並容忍線上檔案變動回傳碼 `1`（exit code $\ge 2$ 仍判定失敗）。
* **分發與淘汰**：分發至所有健康集群的 `*_crypt:docker_snapshots/` 並執行 GFS 修剪。

### 3. 階段 1：NAS 主資料並行直灌多雲
* **來源**：`/data`（唯讀掛載 `${NAS_DATA_DIR}`），自動探索 UID 目錄（如 `1000, 1001, 1002, 1003, @team`）或依 `BACKUP_FOLDERS` 指定。
* **並行串流**：以 `ThreadPoolExecutor` 同步直推至所有健康集群（例如 `gd1_crypt:`、`gd3_crypt:`、`od1_crypt:`），自動排除 `.@#local/**`、`thumb/**`、`.recycle/**`，並依後端類型動態附加 `--drive-chunk-size=64M`。

### 4. 階段 2：金絲雀資料完整性檢驗
* 隨機抽樣 10 份檔案（10 KB ~ 20 MB），以內存 `rclone cat` 串流解密比對 SHA-256，並附帶背景 `threading.Timer` 強制超時機制防止單次連線永久阻塞。

---

## 五、 儲存擴充與負載策略 (方案 A 循序填滿)

當單一雲端帳號即將寫滿時，支援**無縫橫向擴充（Scale-Out）**，上層 `*_crypt` 完全無需變動：

```ini
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup od1_3:fnOS_Backup od1_4:fnOS_Backup od1_5:fnOS_Backup
action_policy = epff
create_policy = ff
min_free_space = 110G
```
守衛程式會以**整個儲存池可寫入餘裕**（扣除各帳號 `min_free_space` 保護下限後之總和）評估空間狀態，避免單一已滿溢流帳號產生誤報。

---

## 六、 Docker 堆疊 GFS 階梯式生命週期規劃

| 層級 (Tier) | 保存週期 | 快照頻率 | 保留條件 |
| :--- | :--- | :--- | :--- |
| **Son (日快照)** | 最近 **14 天** | 每天 1 份 | `age_days <= 14` |
| **Father (週快照)** | 最近 **10 週 (70 天)** | 每週日 1 份 | `age_days <= 70` 且週日 |
| **Grandfather (月快照)** | 最近 **1 年 (365 天)** | 每月 1 號 1 份 | `age_days <= 365` 且每月 1 號 |

---

## 七、 零信任安全與資安防禦體系

1. **客戶端加密與全新部署建議**：
   * 內容採用 XSalsa20 串流加密。
   * **既有環境**請維持原 `filename_encryption` / `directory_name_encryption` 設定以避免既有雲端資料無法讀取；**全新部署**建議參考 `config/rclone.conf.example` 開啟 `filename_encryption = standard`、`directory_name_encryption = true` 並設定 `password2` 鹽值。
2. **服務最小暴露與強制認證**：
   * `rclone-gui` 與 `rclone-webdav` 皆移除無驗證模式，強制要求 `.env` 提供密碼，預設僅綁定 `127.0.0.1`。
   * 主機資料與系統備份目錄掛載至容器一律採 `:ro` 唯讀權限，防禦容器內誤刪或異常寫入。
3. **憑證與日誌保護**：
   * `.gitignore` 嚴格排除 `rclone.conf`、`.env`、`*.bak*`、`web-dist/` 與 `logs/`。
   * Docker GFS 快照排除本地憑證與 `.env*`；Telegram 監聽異常日誌自動遮罩 Bot Token。
   * 內建輕量日誌自動輪替（`LOG_MAX_MB`，預設 `10 MB` 保留 `.1` 份），避免日誌無限成長。
4. **微軟 OAuth 權限避坑**：OneDrive 強制使用 `access_scopes = Files.Read Files.ReadWrite offline_access`。

---

## 八、 SRE 監控、單集群熔斷隔離與 Telegram 維運戰報

* **每 6 小時靜默巡檢**：正常狀態不打擾；異常、空間低於門檻或 OneDrive 帳號方案縮水（`< OD_MIN_TOTAL_GB`）時立即推播告警。
* **互動式即時戰報**：於 Telegram 輸入 `/status`、`/progress` 或「`進度`」，可即時查看傳輸速率、ETA、系統隨身碟救援資源（動態驗證 `efi_boot.img` 與 `restore_system.sh` 存在性）與 NAS 負載，並支援一鍵就地刷新。

---

## 九、 災難復原手冊 (Disaster Recovery SOP)

> ⚠️ **重要安全提醒**：運行中的 `backup-guard` 容器將 `/data` 與 `/docker_src` 掛載為 **唯讀 (`:ro`)**。執行還原時**切勿**直接寫入運行中容器的 `/data` 或 `/docker_src`，請使用下方臨時可寫掛載或主機端解壓指令！

### 情境 1：誤刪本地相片或檔案，需從雲端單獨還原
使用一次性臨時容器將目標還原目錄以 `:rw` 掛載至 `/restore_target`：
```bash
# 從 GD1 (亦可改為 gd3_crypt 或 od1_crypt) 還原指定資料夾至主機新目錄
docker compose run --rm --entrypoint rclone \
  -v "${NAS_DATA_DIR:-/vol1}:/restore_target:rw" \
  backup-guard copy "gd1_crypt:1001/Photos" "/restore_target/1001/Photos_Restored" \
  --config=/config/rclone/rclone.conf -P
```

### 情境 2：Docker 容器配置損壞或回滾歷史 GFS 快照
先列出雲端快照，再直接串流解密至主機目錄（不經過容器唯讀掛載或隔離 `/tmp`）：
```bash
# 1. 檢視雲端可用的 GFS 快照
docker compose exec backup-guard rclone lsf "gd1_crypt:docker_snapshots/" --config=/config/rclone/rclone.conf

# 2. 下載特定日期快照至主機目前目錄 (透過 rclone cat 串流輸出至主機檔案)
docker compose exec -T backup-guard rclone cat \
  "gd1_crypt:docker_snapshots/docker_snapshot_20260906.tar.gz" \
  --config=/config/rclone/rclone.conf > ./docker_snapshot_20260906.tar.gz

# 3. 建議先停止受影響容器，再解壓還原至主機 Docker 目錄 (保留原始權限；SQLite 已位於原相對路徑)
tar -zxvf ./docker_snapshot_20260906.tar.gz -C "${DOCKER_SRC_DIR:-/vol2/1000/docker}"
```

### 情境 3：任一雲商中斷時，改由其他健康雲端（GD1 / GD3 / OD1）還原
只需將指令中的遠端名稱切換為任一健康加密池（`gd1_crypt:`、`gd3_crypt:` 或 `od1_crypt:`）：
```bash
docker compose run --rm --entrypoint rclone \
  -v "${NAS_DATA_DIR:-/vol1}:/restore_target:rw" \
  backup-guard copy "od1_crypt:1000/MyDocuments" "/restore_target/1000/MyDocuments_Restored" \
  --config=/config/rclone/rclone.conf -P
```

### 情境 4：NAS 整機冷啟動復原 (Bare-metal Recovery)
* **系統 SSD 損毀**：請參閱隨身碟內或本庫的 [RESTORE_GUIDE.md](RESTORE_GUIDE.md)，使用 Live USB 執行 `./restore_system.sh /dev/<new_ssd>`。
* **全量資料還原**：在新主機 Clone 本倉庫並還原 `.env` 與 `config/rclone.conf` 後，執行：
  ```bash
  docker compose run --rm --entrypoint rclone \
    -v "${NAS_DATA_DIR:-/vol1}:/restore_target:rw" \
    backup-guard copy gd1_crypt: /restore_target/ \
    --config=/config/rclone/rclone.conf -P
  ```

---

## 十、 日常維護與 CLI 指令手冊

進入專案根目錄後執行（所有 `docker compose` 指令皆使用服務名稱 **`backup-guard`**）：

| 維護情境 | 執行指令 |
| :--- | :--- |
| **手動健康與容量檢查** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --check-only` |
| **手動測試 Telegram 戰報** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --test-report` |
| **查看即時狀態戰報** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --status` |
| **隨機金絲雀資料完整性檢驗** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --verify-now` |
| **手動立即執行 Docker GFS 備份** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --docker-backup-now` |
| **手動立即直推谷歌 GD1** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --sync-gd1-now` |
| **手動立即直推谷歌 GD3** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --sync-gd3-now` |
| **手動立即直推微軟 OD1** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --sync-od1-now` |
| **手動立即直推所有鏡像** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --sync-mirrors-now` |
| **手動立即觸發全量多雲直推備份** | `docker compose exec backup-guard python3 /app/scripts/sync_manager.py --sync-now` |
| **即時查看守衛容器日誌** | `docker compose logs -f backup-guard` |
| **檢視詳細歷史日誌** | `cat logs/manager.log` ｜ `cat logs/sync_gd1_1000.log` |
| **存取 Web GUI 儀表板** | 瀏覽器開啟 `http://<RCLONE_GUI_BIND>:5572/`（使用 `.env` 中設定之帳密登入） |
| **執行單元測試** | `python3 -m unittest discover -s tests -v` |

---
*本文件由 AI 研發中心架構團隊（Orchestra Edition）維護，遵循 SOTA 儲存架構與零信任安全規範。*
