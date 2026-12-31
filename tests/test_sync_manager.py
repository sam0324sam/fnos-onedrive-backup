import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

_TMP_LOG_DIR = tempfile.mkdtemp(prefix="fnos_test_logs_")
os.environ.setdefault("LOG_DIR", _TMP_LOG_DIR)

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sync_manager  # noqa: E402


class TestClusterCapacityGuard(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.conf_path = Path(self.tmpdir.name) / "rclone.conf"
        self.orig_config_path = sync_manager.CONFIG_PATH
        self.orig_threshold = sync_manager.FREE_THRESHOLD_GB
        sync_manager.CONFIG_PATH = str(self.conf_path)
        sync_manager.FREE_THRESHOLD_GB = 100.0

    def tearDown(self):
        sync_manager.CONFIG_PATH = self.orig_config_path
        sync_manager.FREE_THRESHOLD_GB = self.orig_threshold
        self.tmpdir.cleanup()

    def _write_conf(self, content: str):
        self.conf_path.write_text(content, encoding="utf-8")

    def test_parse_rclone_size_gb(self):
        self.assertAlmostEqual(sync_manager._parse_rclone_size_gb("110G"), 110.0)
        self.assertAlmostEqual(sync_manager._parse_rclone_size_gb("50Gi"), 50.0)
        self.assertAlmostEqual(sync_manager._parse_rclone_size_gb("1T"), 1024.0)
        self.assertAlmostEqual(sync_manager._parse_rclone_size_gb("512M"), 0.5)
        self.assertAlmostEqual(sync_manager._parse_rclone_size_gb(""), 0.0)

    def test_multi_account_pool_overflow_does_not_alert(self):
        """When od1_1 is full (49.9 GB) but od1_2..od1_5 have ample space, no warning should fire."""
        self._write_conf(
            """
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup od1_3:fnOS_Backup od1_4:fnOS_Backup od1_5:fnOS_Backup
create_policy = lfs
min_free_space = 110G

[gd1_union]
type = alias
remote = gd1_1:fnOS_Backup
"""
        )
        quotas = {
            "od1_1": {"remote": "od1_1", "status": "LOW_SPACE", "error": "", "total_gb": 1024.0, "used_gb": 974.1, "free_gb": 49.9},
            "od1_2": {"remote": "od1_2", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 500.0, "free_gb": 524.0},
            "od1_3": {"remote": "od1_3", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 0.0, "free_gb": 1024.0},
            "od1_4": {"remote": "od1_4", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 0.0, "free_gb": 1024.0},
            "od1_5": {"remote": "od1_5", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 0.0, "free_gb": 1024.0},
            "gd1_1": {"remote": "gd1_1", "status": "OK", "error": "", "total_gb": 5120.0, "used_gb": 1500.0, "free_gb": 3620.0},
        }
        sent_messages = []
        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()

        self.assertTrue(can_proceed)
        self.assertEqual(status, "READY")
        self.assertEqual(sent_messages, [])

    def test_multi_account_pool_low_usable_space_warns_without_hardcoded_5tb(self):
        """When last remaining account has < 100GB writable headroom above min_free_space, warn once at pool level."""
        self._write_conf(
            """
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup
min_free_space = 110G
"""
        )
        quotas = {
            "od1_1": {"remote": "od1_1", "status": "LOW_SPACE", "error": "", "total_gb": 1024.0, "used_gb": 974.1, "free_gb": 49.9},
            "od1_2": {"remote": "od1_2", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 854.0, "free_gb": 170.0},
        }
        sent_messages = []
        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()

        self.assertTrue(can_proceed)
        self.assertEqual(status, "READY")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("容量提示", sent_messages[0])
        self.assertIn("60.0 GB", sent_messages[0])
        self.assertNotIn("5TB", sent_messages[0])

    def test_single_exhausted_cluster_triggers_circuit_breaker_even_if_other_cluster_healthy(self):
        """If OD1 is completely exhausted while GD1 is healthy, OD1 must trigger SPACE_EXHAUSTED."""
        self._write_conf(
            """
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup
min_free_space = 110G

[gd1_union]
type = alias
remote = gd1_1:fnOS_Backup
"""
        )
        quotas = {
            "od1_1": {"remote": "od1_1", "status": "LOW_SPACE", "error": "", "total_gb": 1024.0, "used_gb": 974.1, "free_gb": 49.9},
            "od1_2": {"remote": "od1_2", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 915.0, "free_gb": 109.0},
            "gd1_1": {"remote": "gd1_1", "status": "OK", "error": "", "total_gb": 5120.0, "used_gb": 1500.0, "free_gb": 3620.0},
        }
        sent_messages = []
        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()

        self.assertFalse(can_proceed)
        self.assertEqual(status, "SPACE_EXHAUSTED")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("空間耗盡警報", sent_messages[0])
        self.assertNotIn("5TB", sent_messages[0])
        self.assertNotIn("電腦池", sent_messages[0])

    def test_single_account_alias_low_warning_and_exhaustion(self):
        self._write_conf(
            """
[gd1_union]
type = alias
remote = gd1_1:fnOS_Backup
"""
        )
        # 150 GB left -> advance warning (100 <= 150 < 200)
        sent_messages = []
        q_warn = {"remote": "gd1_1", "status": "OK", "error": "", "total_gb": 5120.0, "used_gb": 4970.0, "free_gb": 150.0}
        with patch.object(sync_manager, "check_remote_quota", return_value=q_warn), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()
        self.assertTrue(can_proceed)
        self.assertEqual(status, "READY")
        self.assertIn("容量提示", sent_messages[0])

        # 80 GB left -> exhausted (< 100)
        sent_messages.clear()
        q_dead = {"remote": "gd1_1", "status": "LOW_SPACE", "error": "", "total_gb": 5120.0, "used_gb": 5040.0, "free_gb": 80.0}
        with patch.object(sync_manager, "check_remote_quota", return_value=q_dead), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()
        self.assertFalse(can_proceed)
        self.assertEqual(status, "SPACE_EXHAUSTED")

    def test_daily_report_dynamic_capacity_label(self):
        self._write_conf(
            """
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup
"""
        )
        quotas = {
            "od1_1": {"remote": "od1_1", "status": "LOW_SPACE", "error": "", "total_gb": 1024.0, "used_gb": 974.1, "free_gb": 49.9},
            "od1_2": {"remote": "od1_2", "status": "OK", "error": "", "total_gb": 1024.0, "used_gb": 500.0, "free_gb": 524.0},
        }
        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "get_local_storage_stats", return_value={}):
            report = sync_manager.generate_daily_executive_report(
                "1 分 0 秒",
                {"od1_crypt": (True, "✅ 直傳完成")},
                ["1000"],
            )
        self.assertIn("M365 2TB", report)

    def test_od_account_below_1tb_triggers_error_in_check_remote_quota(self):
        """If an OD account's total quota drops below 1TB (e.g. license closed -> 5GB), alert as ERROR."""
        self._write_conf(
            """
[od1_1]
type = onedrive

[gd1_1]
type = drive

[od1_union]
type = union
upstreams = od1_1:fnOS_Backup
min_free_space = 110G
"""
        )
        fake_od_about = type("Res", (), {"returncode": 0, "stdout": '{"total": 5368709120, "used": 1073741824, "free": 4294967296}', "stderr": ""})()
        with patch.object(sync_manager, "_run_rclone_about_with_retry", return_value=(fake_od_about, "")):
            q_od = sync_manager.check_remote_quota("od1_1")
        self.assertEqual(q_od["status"], "ERROR")
        self.assertIn("方案失效", q_od["error"])

        # Normal 1029 GiB OD account passes
        fake_od_ok = type("Res", (), {"returncode": 0, "stdout": '{"total": 1104880336896, "used": 1051300619879, "free": 53579717017}', "stderr": ""})()
        with patch.object(sync_manager, "_run_rclone_about_with_retry", return_value=(fake_od_ok, "")):
            q_od_ok = sync_manager.check_remote_quota("od1_1")
        self.assertEqual(q_od_ok["status"], "LOW_SPACE")

        # Non-OD (Google Drive) < 1TB does not trigger OD 1TB check
        fake_gd_small = type("Res", (), {"returncode": 0, "stdout": '{"total": 214748364800, "used": 0, "free": 214748364800}', "stderr": ""})()
        with patch.object(sync_manager, "_run_rclone_about_with_retry", return_value=(fake_gd_small, "")):
            q_gd = sync_manager.check_remote_quota("gd1_1")
        self.assertEqual(q_gd["status"], "OK")

    def test_run_health_guard_halts_when_od_account_below_1tb(self):
        self._write_conf(
            """
[od1_1]
type = onedrive

[od1_2]
type = onedrive

[od1_union]
type = union
upstreams = od1_1:fnOS_Backup od1_2:fnOS_Backup
min_free_space = 110G
"""
        )
        fake_od1_closed = type("Res", (), {"returncode": 0, "stdout": '{"total": 5368709120, "used": 5368709120, "free": 0}', "stderr": ""})()
        fake_od2_ok = type("Res", (), {"returncode": 0, "stdout": '{"total": 1104880336896, "used": 0, "free": 1104880336896}', "stderr": ""})()
        sent_messages = []
        with patch.object(
            sync_manager,
            "_run_rclone_about_with_retry",
            side_effect=lambda r: (fake_od1_closed if r == "od1_1" else fake_od2_ok, ""),
        ), patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True):
            can_proceed, status = sync_manager.run_health_guard()

        self.assertFalse(can_proceed)
        self.assertEqual(status, "ACCOUNT_ERROR")
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("帳號異常告警", sent_messages[0])
        self.assertIn("od1_1", sent_messages[0])
        self.assertIn("總容量異常縮水", sent_messages[0])


class TestGfsPruning(unittest.TestCase):
    def test_gfs_retention_tiers(self):
        fixed_today = date(2026, 12, 23)  # Wednesday
        # Age 0 (Son, keep), Age 14 (Son, keep), Age 15 Tue (prune),
        # Age 17 Sun 2026-12-06 (Father, keep), Age 66 Sun 2026-10-18 (Father, keep),
        # Age 73 Sun 2026-10-11 (prune), Age 83 1st 2026-10-01 (Grandfather, keep),
        # Age 356 1st 2026-01-01 (Grandfather, keep), Age 387 1st 2025-12-01 (prune),
        # unrelated file (ignore)
        listing = "\n".join([
            "docker_snapshot_20261223.tar.gz",
            "docker_snapshot_20261209.tar.gz",
            "docker_snapshot_20261208.tar.gz",
            "docker_snapshot_20261206.tar.gz",
            "docker_snapshot_20261018.tar.gz",
            "docker_snapshot_20261011.tar.gz",
            "docker_snapshot_20261001.tar.gz",
            "docker_snapshot_20260101.tar.gz",
            "docker_snapshot_20251201.tar.gz",
            "README.txt",
        ])

        deleted = []

        def fake_run(cmd, *args, **kwargs):
            if cmd[1] == "lsf":
                return type("Res", (), {"returncode": 0, "stdout": listing, "stderr": ""})()
            if cmd[1] == "deletefile":
                deleted.append(cmd[2])
                return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            raise AssertionError(f"Unexpected command: {cmd}")

        class FixedDate(date):
            @classmethod
            def today(cls):
                return fixed_today

        with patch.object(sync_manager, "date", FixedDate), \
             patch.object(sync_manager.subprocess, "run", side_effect=fake_run):
            sync_manager.prune_gfs_snapshots("gd1_crypt:docker_snapshots")

        self.assertEqual(
            sorted(deleted),
            sorted([
                "gd1_crypt:docker_snapshots/docker_snapshot_20261208.tar.gz",
                "gd1_crypt:docker_snapshots/docker_snapshot_20261011.tar.gz",
                "gd1_crypt:docker_snapshots/docker_snapshot_20251201.tar.gz",
            ]),
        )


class TestPerClusterCircuitBreaker(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.conf_path = Path(self.tmpdir.name) / "rclone.conf"
        self.orig_config_path = sync_manager.CONFIG_PATH
        self.orig_threshold = sync_manager.FREE_THRESHOLD_GB
        sync_manager.CONFIG_PATH = str(self.conf_path)
        sync_manager.FREE_THRESHOLD_GB = 100.0

    def tearDown(self):
        sync_manager.CONFIG_PATH = self.orig_config_path
        sync_manager.FREE_THRESHOLD_GB = self.orig_threshold
        self.tmpdir.cleanup()

    def _write_three_cluster_conf(self):
        self.conf_path.write_text(
            """
[gd1_1]
type = drive
[gd1_union]
type = alias
remote = gd1_1:fnOS_Backup

[gd3_1]
type = drive
[gd3_union]
type = alias
remote = gd3_1:fnOS_Backup

[od1_1]
type = onedrive
[od1_union]
type = alias
remote = od1_1:fnOS_Backup
""",
            encoding="utf-8",
        )

    def test_partial_cluster_failure_isolates_bad_cluster_and_continues_healthy_ones(self):
        self._write_three_cluster_conf()
        quotas = {
            "gd1_1": {"remote": "gd1_1", "status": "OK", "error": "", "total_gb": 5120.0, "used_gb": 1000.0, "free_gb": 4120.0},
            "gd3_1": {"remote": "gd3_1", "status": "OK", "error": "", "total_gb": 5120.0, "used_gb": 1000.0, "free_gb": 4120.0},
            "od1_1": {"remote": "od1_1", "status": "ERROR", "error": "invalid_grant", "total_gb": 0, "used_gb": 0, "free_gb": 0},
        }
        sent_messages = []
        synced_crypts = []
        docker_target_clusters = []
        verified_clusters = []

        def fake_docker(target_clusters=None):
            docker_target_clusters.extend(target_clusters or [])
            return True, "✅ 已封存 (120.0 MB, GFS 階梯保留中)"

        def fake_sync(target_crypt, cloud_label, targets, log_prefix):
            synced_crypts.append(target_crypt)
            return True, "✅ 直傳完成"

        def fake_verify(sample_count=10, target_clusters=None):
            verified_clusters.extend(target_clusters or [])
            return {
                "all_ok": True,
                "samples_count": 2,
                "clusters": {
                    c.replace("_union", "_crypt"): {"label": sync_manager.get_cluster_label(c), "passed": 2, "total": 2, "is_ok": True, "failed": []}
                    for c in (target_clusters or [])
                },
            }

        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True), \
             patch.object(sync_manager, "get_backup_targets", return_value=["1000"]), \
             patch.object(sync_manager, "get_local_storage_stats", return_value={}), \
             patch.object(sync_manager, "execute_docker_gfs_backup", side_effect=fake_docker), \
             patch.object(sync_manager, "sync_local_to_cloud", side_effect=fake_sync), \
             patch.object(sync_manager, "run_data_integrity_verification", side_effect=fake_verify):
            sync_manager.execute_backup()

        self.assertEqual(docker_target_clusters, ["gd1_union", "gd3_union"])
        self.assertEqual(sorted(synced_crypts), ["gd1_crypt", "gd3_crypt"])
        self.assertEqual(verified_clusters, ["gd1_union", "gd3_union"])
        self.assertEqual(len(sent_messages), 2)
        self.assertIn("部分集群熔斷隔離", sent_messages[0])
        self.assertIn("已熔斷略過", sent_messages[1])
        self.assertIn("鏈路警示", sent_messages[1])

    def test_all_clusters_unhealthy_halts_completely(self):
        self._write_three_cluster_conf()
        quotas = {
            "gd1_1": {"remote": "gd1_1", "status": "LOW_SPACE", "error": "", "total_gb": 5120.0, "used_gb": 5070.0, "free_gb": 50.0},
            "gd3_1": {"remote": "gd3_1", "status": "LOW_SPACE", "error": "", "total_gb": 5120.0, "used_gb": 5070.0, "free_gb": 50.0},
            "od1_1": {"remote": "od1_1", "status": "ERROR", "error": "invalid_grant", "total_gb": 0, "used_gb": 0, "free_gb": 0},
        }
        sent_messages = []
        with patch.object(sync_manager, "check_remote_quota", side_effect=lambda r: quotas[r]), \
             patch.object(sync_manager, "send_telegram", side_effect=lambda m, **kw: sent_messages.append(m) or True), \
             patch.object(sync_manager, "execute_docker_gfs_backup") as mock_docker, \
             patch.object(sync_manager, "sync_local_to_cloud") as mock_sync:
            sync_manager.execute_backup()

        mock_docker.assert_not_called()
        mock_sync.assert_not_called()
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("全集群帳號異常告警", sent_messages[0])


class TestSchedulerCatchUp(unittest.TestCase):
    def test_catches_up_after_minute_boundary_and_avoids_duplicates(self):
        # Prior day done, health slot was block 0 (00:00-05:59)
        last_b = "2026-12-22"
        last_h = ("2026-12-23", 0)

        # At 01:59 -> before 02:00, neither fires
        run_b, run_h, last_b, last_h = sync_manager.evaluate_daemon_schedule(
            datetime(2026, 12, 23, 1, 59), "02:00", last_b, last_h
        )
        self.assertFalse(run_b)
        self.assertFalse(run_h)

        # Slow job crossed 02:00; next tick is 02:04 -> backup STILL fires
        run_b, run_h, last_b, last_h = sync_manager.evaluate_daemon_schedule(
            datetime(2026, 12, 23, 2, 4), "02:00", last_b, last_h
        )
        self.assertTrue(run_b)
        self.assertFalse(run_h)
        self.assertEqual(last_b, "2026-12-23")

        # Same day 02:05 -> no duplicate backup
        run_b, run_h, last_b, last_h = sync_manager.evaluate_daemon_schedule(
            datetime(2026, 12, 23, 2, 5), "02:00", last_b, last_h
        )
        self.assertFalse(run_b)
        self.assertFalse(run_h)

        # Backup finished at 06:12 crossing 06:00 -> 6h health slot 1 STILL fires
        run_b, run_h, last_b, last_h = sync_manager.evaluate_daemon_schedule(
            datetime(2026, 12, 23, 6, 12), "02:00", last_b, last_h
        )
        self.assertFalse(run_b)
        self.assertTrue(run_h)
        self.assertEqual(last_h, ("2026-12-23", 1))

        # Still in slot 1 at 06:13 -> no duplicate health check
        run_b, run_h, last_b, last_h = sync_manager.evaluate_daemon_schedule(
            datetime(2026, 12, 23, 6, 13), "02:00", last_b, last_h
        )
        self.assertFalse(run_b)
        self.assertFalse(run_h)


class TestCanaryTimeoutAndLogRotation(unittest.TestCase):
    def test_stream_remote_file_sha256_kills_hung_subprocess_on_timeout(self):
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            # Spawn a python subprocess that blocks silently on stdout
            return real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        start = time.monotonic()
        with patch.object(sync_manager.subprocess, "Popen", side_effect=fake_popen):
            ok, msg = sync_manager.stream_remote_file_sha256("gd1_crypt", "1000/test.bin", timeout=1)
        elapsed = time.monotonic() - start

        self.assertFalse(ok)
        self.assertIn("超時", msg)
        self.assertLess(elapsed, 6.0)

    def test_rotate_log_if_needed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "sync_gd1_1000.log"
            log_file.write_bytes(b"a" * 50)
            self.assertFalse(sync_manager.rotate_log_if_needed(str(log_file), max_bytes=100))
            self.assertTrue(log_file.exists())

            log_file.write_bytes(b"b" * 120)
            self.assertTrue(sync_manager.rotate_log_if_needed(str(log_file), max_bytes=100))
            self.assertFalse(log_file.exists())
            rotated = Path(f"{log_file}.1")
            self.assertTrue(rotated.exists())
            self.assertEqual(rotated.read_bytes(), b"b" * 120)

    def test_redact_secret_hides_bot_token(self):
        secret = "123456:ABC-DEF_secret_token"
        raw = f"HTTP Error 502 for https://api.telegram.org/bot{secret}/getUpdates"
        redacted = sync_manager._redact_secret(raw, secret)
        self.assertNotIn(secret, redacted)
        self.assertIn("[REDACTED]", redacted)


class TestDockerSnapshotAndSqliteHelpers(unittest.TestCase):
    def test_docker_tar_excludes_secrets_and_live_sqlite_while_including_staged(self):
        cmd = sync_manager.build_docker_tar_command(
            staging_archive="/logs/staging/docker_snapshot_20261223.tar.gz",
            docker_src="/docker_src",
            sqlite_staging_dir="/logs/staging/sqlite_snap_xyz",
            sqlite_rel_paths=["vaultwarden/db.sqlite3"],
        )
        self.assertIn("--warning=no-file-changed", cmd)
        self.assertIn("--exclude=rclone-backup/config/rclone.conf*", cmd)
        self.assertIn("--exclude=rclone-backup/.env*", cmd)
        self.assertIn("--exclude=rclone-backup/docker-compose.yml.bak*", cmd)
        self.assertIn("--exclude=rclone-backup/web-dist/*", cmd)
        self.assertIn("--exclude=./vaultwarden/db.sqlite3", cmd)
        self.assertIn("--exclude=./vaultwarden/db.sqlite3-wal", cmd)
        self.assertIn("--exclude=./vaultwarden/db.sqlite3-shm", cmd)
        # Staged consistent copy added without './' prefix so GNU tar includes it
        self.assertEqual(cmd[-3:], ["-C", "/logs/staging/sqlite_snap_xyz", "vaultwarden/db.sqlite3"])

    def test_snapshot_sqlite_databases_consistent_wal_and_non_sqlite_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src_root = Path(tmpdir) / "docker_src"
            staging_dir = Path(tmpdir) / "sqlite_staging"
            (src_root / "vaultwarden").mkdir(parents=True)
            (src_root / "other_app").mkdir(parents=True)
            (src_root / "cache").mkdir(parents=True)

            # Live WAL-mode SQLite DB
            db_path = src_root / "vaultwarden" / "db.sqlite3"
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE secrets (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO secrets (val) VALUES ('consistent_entry')")
            conn.commit()

            # Non-SQLite .db file (should warn and skip gracefully)
            non_sqlite = src_root / "other_app" / "binary.db"
            non_sqlite.write_bytes(b"NOT_A_SQLITE_FILE_HEADER")

            # SQLite DB inside cache/ (should be ignored)
            cached_db = src_root / "cache" / "ignored.sqlite3"
            c2 = sqlite3.connect(str(cached_db))
            c2.execute("CREATE TABLE c (x INT)")
            c2.commit()
            c2.close()

            try:
                snapshotted = sync_manager.snapshot_sqlite_databases(str(src_root), str(staging_dir))
            finally:
                conn.close()

            self.assertEqual(snapshotted, ["vaultwarden/db.sqlite3"])
            staged_db = staging_dir / "vaultwarden" / "db.sqlite3"
            self.assertTrue(staged_db.exists())
            verify_conn = sqlite3.connect(str(staged_db))
            try:
                rows = verify_conn.execute("SELECT val FROM secrets").fetchall()
            finally:
                verify_conn.close()
            self.assertEqual(rows, [("consistent_entry",)])
            self.assertFalse((staging_dir / "other_app" / "binary.db").exists())
            self.assertFalse((staging_dir / "cache" / "ignored.sqlite3").exists())

    def test_execute_docker_gfs_backup_tolerates_tar_rc1_and_fails_on_rc2(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            docker_src = Path(tmpdir) / "docker_src"
            staging_dir = Path(tmpdir) / "staging"
            docker_src.mkdir()
            orig_src = sync_manager.DOCKER_SRC
            orig_stg = sync_manager.STAGING_DIR
            sync_manager.DOCKER_SRC = str(docker_src)
            sync_manager.STAGING_DIR = str(staging_dir)

            try:
                def fake_run_rc1(cmd, *args, **kwargs):
                    if cmd[0] == "tar":
                        # Create dummy archive as tar would on rc=1
                        arc_idx = cmd.index("-czf") + 1
                        Path(cmd[arc_idx]).write_bytes(b"dummy-tar-gz")
                        return type("Res", (), {"returncode": 1, "stdout": "", "stderr": "file changed as we read it"})()
                    return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

                with patch.object(sync_manager.subprocess, "run", side_effect=fake_run_rc1), \
                     patch.object(sync_manager, "prune_gfs_snapshots"):
                    ok, msg = sync_manager.execute_docker_gfs_backup(target_clusters=["gd1_union"])
                self.assertTrue(ok)
                self.assertIn("已封存", msg)

                def fake_run_rc2(cmd, *args, **kwargs):
                    if cmd[0] == "tar":
                        return type("Res", (), {"returncode": 2, "stdout": "", "stderr": "fatal tar error"})()
                    return type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()

                with patch.object(sync_manager.subprocess, "run", side_effect=fake_run_rc2):
                    ok2, msg2 = sync_manager.execute_docker_gfs_backup(target_clusters=["gd1_union"])
                self.assertFalse(ok2)
                self.assertIn("打包失敗", msg2)
            finally:
                sync_manager.DOCKER_SRC = orig_src
                sync_manager.STAGING_DIR = orig_stg


class TestBackendFlagsAndReports(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.conf_path = Path(self.tmpdir.name) / "rclone.conf"
        self.orig_config_path = sync_manager.CONFIG_PATH
        sync_manager.CONFIG_PATH = str(self.conf_path)
        self.conf_path.write_text(
            """
[gd1_1]
type = drive
[gd1_union]
type = alias
remote = gd1_1:fnOS_Backup

[od1_1]
type = onedrive
[od1_union]
type = union
upstreams = od1_1:fnOS_Backup
""",
            encoding="utf-8",
        )

    def tearDown(self):
        sync_manager.CONFIG_PATH = self.orig_config_path
        self.tmpdir.cleanup()

    def test_drive_chunk_size_only_added_for_google_drive(self):
        self.assertEqual(sync_manager.get_rclone_backend_flags("gd1_crypt"), ["--drive-chunk-size=64M"])
        self.assertEqual(sync_manager.get_rclone_backend_flags("gd1_union"), ["--drive-chunk-size=64M"])
        self.assertEqual(sync_manager.get_rclone_backend_flags("od1_crypt"), [])
        self.assertEqual(sync_manager.get_rclone_backend_flags("od1_union"), [])

    def test_realtime_report_checks_usb_artifacts_and_honors_nas_data_dir(self):
        usb_dir = Path(self.tmpdir.name) / "usb"
        usb_dir.mkdir()
        (usb_dir / "fnos_system_backup_latest.tar.zst").write_bytes(b"0" * 1024)
        (usb_dir / "efi_boot.img").write_bytes(b"0" * 16)
        # Intentionally omit restore_system.sh to verify dynamic detection

        orig_usb = sync_manager.SYSTEM_BACKUP_DIR
        sync_manager.SYSTEM_BACKUP_DIR = str(usb_dir)
        real_exists = os.path.exists
        try:
            fake_ps = type("Res", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            with patch.dict(os.environ, {"NAS_DATA_DIR": "/volume1"}), \
                 patch.object(sync_manager.subprocess, "run", return_value=fake_ps), \
                 patch.object(sync_manager.os.path, "exists", side_effect=lambda p: p == "/volume1" or real_exists(p)), \
                 patch.object(sync_manager.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(10**12, 2 * 10**11, 8 * 10**11)):
                report = sync_manager.generate_realtime_status_report()
        finally:
            sync_manager.SYSTEM_BACKUP_DIR = orig_usb

        self.assertIn("✅ efi_boot.img", report)
        self.assertIn("❌ 缺失 restore_system.sh", report)
        self.assertIn("/volume1", report)
        self.assertIn("保留 3 份", report)


class TestShellScriptsAndSecurityRegressions(unittest.TestCase):
    @staticmethod
    def _find_working_bash() -> str | None:
        candidates = [
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            "/bin/bash",
            "/usr/bin/bash",
            shutil.which("bash"),
        ]
        for candidate in candidates:
            if not candidate or not os.path.exists(candidate):
                continue
            try:
                probe = subprocess.run([candidate, "-c", "true"], capture_output=True, timeout=5)
                if probe.returncode == 0:
                    return candidate
            except Exception:
                continue
        return None

    def test_shell_scripts_pass_bash_syntax_check(self):
        bash_bin = self._find_working_bash()
        if not bash_bin:
            self.skipTest("No working bash executable available on this host")
        for script_name in ("backup_system_os.sh", "restore_system.sh"):
            script_path = REPO_ROOT / "scripts" / script_name
            res = subprocess.run([bash_bin, "-n", str(script_path)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=f"bash -n failed for {script_name}: {res.stderr}")

    def test_backup_system_os_retention_default_validation_and_rotation(self):
        script_path = REPO_ROOT / "scripts" / "backup_system_os.sh"
        script_text = script_path.read_text(encoding="utf-8")
        cron_text = (REPO_ROOT / "config" / "fnos_system_backup.cron.example").read_text(encoding="utf-8")

        self.assertIn('OS_BACKUP_KEEP_COUNT="${OS_BACKUP_KEEP_COUNT:-3}"', script_text)
        self.assertIn("tail -n +$((OS_BACKUP_KEEP_COUNT + 1))", script_text)
        self.assertNotIn("tail -n +5", script_text)
        self.assertIn("保留最新 3 份", cron_text)
        self.assertIn("OS_BACKUP_KEEP_COUNT=3", cron_text)

        bash_bin = self._find_working_bash()
        if not bash_bin:
            self.skipTest("No working bash executable available on this host")

        # Invalid OS_BACKUP_KEEP_COUNT values must exit non-zero cleanly
        for bad_val in ("0", "-1", "abc", "08"):
            env = os.environ.copy()
            env["OS_BACKUP_KEEP_COUNT"] = bad_val
            res = subprocess.run(
                [bash_bin, str(script_path)],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertNotEqual(res.returncode, 0, msg=f"Expected failure for OS_BACKUP_KEEP_COUNT={bad_val!r}")
            self.assertIn("OS_BACKUP_KEEP_COUNT", res.stderr)

        # Verify retention formula keeps latest N timestamped snapshots and preserves latest pointer
        for keep_count, expected_kept in (
            (3, ["fnos_system_backup_20261205_030000.tar.zst", "fnos_system_backup_20261204_030000.tar.zst", "fnos_system_backup_20261203_030000.tar.zst"]),
            (2, ["fnos_system_backup_20261205_030000.tar.zst", "fnos_system_backup_20261204_030000.tar.zst"]),
        ):
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                names = [
                    "fnos_system_backup_20261201_030000.tar.zst",
                    "fnos_system_backup_20261202_030000.tar.zst",
                    "fnos_system_backup_20261203_030000.tar.zst",
                    "fnos_system_backup_20261204_030000.tar.zst",
                    "fnos_system_backup_20261205_030000.tar.zst",
                ]
                base_ts = 1700000000
                for idx, name in enumerate(names):
                    f = tmp_path / name
                    f.write_bytes(b"snapshot")
                    os.utime(f, (base_ts + idx * 60, base_ts + idx * 60))
                latest_file = tmp_path / "fnos_system_backup_latest.tar.zst"
                latest_file.write_bytes(b"latest")

                rotate_cmd = (
                    'cd "$1" && '
                    'ls -t fnos_system_backup_[0-9]*.tar.zst 2>/dev/null '
                    '| tail -n +$((OS_BACKUP_KEEP_COUNT + 1)) '
                    '| while read -r old_backup; do [ -n "$old_backup" ] && [ -f "$old_backup" ] && rm -f "$old_backup"; done'
                )
                env = os.environ.copy()
                env["OS_BACKUP_KEEP_COUNT"] = str(keep_count)
                res = subprocess.run(
                    [bash_bin, "-c", rotate_cmd, "_", str(tmp_path)],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                remaining = sorted(p.name for p in tmp_path.iterdir())
                self.assertEqual(remaining, sorted(expected_kept + ["fnos_system_backup_latest.tar.zst"]))

    def test_no_hardcoded_personal_chat_id_or_fallback_uuids(self):
        sync_text = (REPO_ROOT / "scripts" / "sync_manager.py").read_text(encoding="utf-8")
        restore_sh_text = (REPO_ROOT / "scripts" / "restore_system.sh").read_text(encoding="utf-8")
        restore_md_text = (REPO_ROOT / "RESTORE_GUIDE.md").read_text(encoding="utf-8")

        self.assertNotIn("1004669639", sync_text)
        self.assertNotIn("69F9-D2E7", restore_sh_text)
        self.assertNotIn("fd95eab2-de97-4308-926a-852750bfcb60", restore_sh_text)
        self.assertNotIn("fd95eab2-de97-4308-926a-852750bfcb60", restore_md_text)


if __name__ == "__main__":
    unittest.main()
