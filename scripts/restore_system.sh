#!/bin/bash
# ==============================================================================
# fnOS 系統一鍵極速災難復原腳本 (Disaster Recovery Restore Script)
# ==============================================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "================================================================="
echo "   🛡️  fnOS 4-3-2 系統一鍵極速災難復原精靈 (Disaster Recovery)   "
echo "================================================================="

TARGET_DISK="$1"
if [ -z "$TARGET_DISK" ] || [ ! -b "$TARGET_DISK" ]; then
    echo "❌ 錯誤：未指定有效的目標磁碟設備！"
    echo ""
    echo "用法："
    echo "  sudo ./restore_system.sh /dev/sdX  (SATA SSD)"
    echo "  sudo ./restore_system.sh /dev/nvmeXn1 (M.2 NVMe SSD)"
    echo ""
    echo "當前主機可用硬碟清單："
    lsblk -d -o NAME,SIZE,MODEL,TRAN,SERIAL
    echo ""
    exit 1
fi

echo "⚠️  【極度危險警告】"
echo "即將對目標磁碟：[$TARGET_DISK] 進行重新分割、格式化並還原 fnOS 全系統！"
echo "目標磁碟上的所有舊資料將被 100% 永久清除覆蓋！"
echo ""
echo "請務必再三確認 [$TARGET_DISK] 是您新裝上的「空系統 SSD」，"
echo "絕不能是您的 4 顆 12TB 資料碟或 NVMe 應用池！"
echo "-----------------------------------------------------------------"
read -p "請輸入大寫 'YES' 確認開始復原: " CONFIRM
if [ "$CONFIRM" != "YES" ]; then
    echo "操作已安全取消。"
    exit 0
fi

# 0. 前置驗證：在清除目標磁碟前，先確認必備元數據與備份檔皆存在且可解析
UUID_FILE="${SCRIPT_DIR}/disk_uuids.txt"
if [ ! -f "$UUID_FILE" ]; then
    echo "❌ 錯誤：未在 ${SCRIPT_DIR} 找到磁碟 UUID 元數據檔 (disk_uuids.txt)！"
    echo "   請確認此隨身碟已由 backup_system_os.sh 完成完整備份後再執行還原。"
    exit 1
fi

ORIGINAL_BOOT_UUID=$(grep -i -E 'vfat|fat32' "$UUID_FILE" | grep -o 'UUID="[^"]*"' | head -n1 | cut -d'"' -f2 2>/dev/null || true)
ORIGINAL_ROOT_UUID=$(grep -i -E 'ext4|xfs' "$UUID_FILE" | grep -o 'UUID="[^"]*"' | head -n1 | cut -d'"' -f2 2>/dev/null || true)

if [ -z "$ORIGINAL_BOOT_UUID" ] || [ -z "$ORIGINAL_ROOT_UUID" ]; then
    echo "❌ 錯誤：無法從 ${UUID_FILE} 解析原始 BOOT 或 ROOT 分區 UUID！"
    echo "   解析結果 -> BOOT_UUID='${ORIGINAL_BOOT_UUID}', ROOT_UUID='${ORIGINAL_ROOT_UUID}'"
    echo "   為避免寫入錯誤 UUID 導致無法開機，已中止操作。"
    exit 1
fi

BACKUP_ARCHIVE="${SCRIPT_DIR}/fnos_system_backup_latest.tar.zst"
if [ ! -f "$BACKUP_ARCHIVE" ]; then
    BACKUP_ARCHIVE=$(ls -t "${SCRIPT_DIR}"/fnos_system_backup_*.tar.zst 2>/dev/null | head -n 1 || true)
fi

if [ -z "$BACKUP_ARCHIVE" ] || [ ! -f "$BACKUP_ARCHIVE" ]; then
    echo "❌ 錯誤：未在 ${SCRIPT_DIR} 找到任何系統備份壓縮檔 (fnos_system_backup_*.tar.zst)！"
    exit 1
fi

# 1. 識別分割區名稱
if [[ "$TARGET_DISK" =~ [0-9]$ ]]; then
    PART_BOOT="${TARGET_DISK}p1"
    PART_ROOT="${TARGET_DISK}p2"
else
    PART_BOOT="${TARGET_DISK}1"
    PART_ROOT="${TARGET_DISK}2"
fi

echo ""
echo "[1/5] 正在清除舊分區並建立 GPT 分割表..."
umount "${TARGET_DISK}"* 2>/dev/null || true

# 優先檢查並套用備份之 disk_partition_table.sfdisk；若不適用則依 efi_boot.img 動態計算 EFI 分區大小 (最低 100 MiB)
SFDISK_FILE=""
if [ -f "${SCRIPT_DIR}/disk_partition_table.sfdisk" ]; then
    SFDISK_FILE="${SCRIPT_DIR}/disk_partition_table.sfdisk"
elif [ -f "${SCRIPT_DIR}/sde_partition_table.sfdisk" ]; then
    SFDISK_FILE="${SCRIPT_DIR}/sde_partition_table.sfdisk"
fi

PARTITIONED_VIA_SFDISK=0
if [ -n "$SFDISK_FILE" ] && command -v sfdisk >/dev/null 2>&1; then
    SANITIZED_SFDISK=$(mktemp)
    grep -v -E '^(device:|last-lba:)' "$SFDISK_FILE" > "$SANITIZED_SFDISK" || true
    if [ -s "$SANITIZED_SFDISK" ] && sfdisk --no-act "$TARGET_DISK" < "$SANITIZED_SFDISK" >/dev/null 2>&1; then
        echo "ℹ️  驗證相容，使用備份分區表 $(basename "$SFDISK_FILE") 重建分割區..."
        sfdisk --force "$TARGET_DISK" < "$SANITIZED_SFDISK"
        PARTITIONED_VIA_SFDISK=1
    else
        echo "ℹ️  備份分區表與目標磁碟幾何結構不相容，改採動態 parted GPT 分區模式..."
    fi
    rm -f "$SANITIZED_SFDISK"
fi

if [ "$PARTITIONED_VIA_SFDISK" -eq 0 ]; then
    EFI_SIZE_MIB=100
    if [ -f "${SCRIPT_DIR}/efi_boot.img" ]; then
        EFI_IMG_BYTES=$(stat -c%s "${SCRIPT_DIR}/efi_boot.img" 2>/dev/null || wc -c < "${SCRIPT_DIR}/efi_boot.img")
        COMPUTED_EFI_MIB=$(( (EFI_IMG_BYTES + 1048575) / 1048576 + 16 ))
        if [ "$COMPUTED_EFI_MIB" -gt "$EFI_SIZE_MIB" ]; then
            EFI_SIZE_MIB="$COMPUTED_EFI_MIB"
        fi
    fi
    EFI_END_MIB=$((1 + EFI_SIZE_MIB))
    echo "ℹ️  動態建立 GPT 分割表：BOOT (1MiB ~ ${EFI_END_MIB}MiB, ${EFI_SIZE_MIB}MiB) + SYSTEM (${EFI_END_MIB}MiB ~ 100%)"
    parted -s "$TARGET_DISK" mklabel gpt
    parted -s "$TARGET_DISK" mkpart "BOOT" fat32 1MiB "${EFI_END_MIB}MiB"
    parted -s "$TARGET_DISK" set 1 esp on
    parted -s "$TARGET_DISK" mkpart "SYSTEM" ext4 "${EFI_END_MIB}MiB" 100%
fi

# 確保內核重讀分區表
partprobe "$TARGET_DISK" 2>/dev/null || sleep 2

echo "[2/5] 正在格式化並還原系統原始 UUID..."
echo "ℹ️  BOOT UUID=${ORIGINAL_BOOT_UUID} ｜ ROOT UUID=${ORIGINAL_ROOT_UUID}"

# 格式化 EFI
mkfs.vfat -F 32 -i "${ORIGINAL_BOOT_UUID//-/}" "$PART_BOOT"

# 格式化 根分區 (強制指定原 UUID，保證開機引導 fstab 零修改秒開機)
mkfs.ext4 -F -U "$ORIGINAL_ROOT_UUID" -L "SYSTEM" "$PART_ROOT"

echo "[3/5] 還原 EFI 開機導引鏡像..."
if [ -f "${SCRIPT_DIR}/efi_boot.img" ]; then
    dd if="${SCRIPT_DIR}/efi_boot.img" of="$PART_BOOT" bs=1M status=none
    echo "✅ EFI 引導鏡像已直接位元寫入 $PART_BOOT"
else
    echo "⚠️  未找到 efi_boot.img，跳過 EFI 鏡像寫入"
fi

echo "[4/5] 解壓還原 fnOS 根目錄全量系統..."

TMP_ROOT="/tmp/fnos_restore_mount"
mkdir -p "$TMP_ROOT"
mount "$PART_ROOT" "$TMP_ROOT"

echo "正在由 $(basename "$BACKUP_ARCHIVE") 還原檔案至 $PART_ROOT..."
tar --numeric-owner --xattrs --acls -xp -I zstd -f "$BACKUP_ARCHIVE" -C "$TMP_ROOT"

echo "[5/5] 重建虛擬核心掛載目錄與權限修復..."
mkdir -p "$TMP_ROOT"/{proc,sys,dev,run,tmp,mnt,vol1,vol2,vol00}
chmod 1777 "$TMP_ROOT/tmp"

# 安全卸載
sync
umount "$TMP_ROOT"

echo ""
echo "================================================================="
echo "🎉 恭喜！fnOS 全系統已成功復原至 $TARGET_DISK！"
echo "================================================================="
echo "後續操作："
echo "1. 拔掉 Live USB 開機隨身碟"
echo "2. 重新啟動主機 (sudo reboot)"
echo "3. 系統將自動由新 SSD 開機，完全無縫回到原有的所有配置！"
echo "================================================================="
