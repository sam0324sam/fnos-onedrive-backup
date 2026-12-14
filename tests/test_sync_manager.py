import os
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
