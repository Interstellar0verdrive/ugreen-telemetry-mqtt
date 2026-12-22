from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ugreen_telemetry import reader, web


class UgosSetupTests(unittest.TestCase):
    def test_volume_labels_keep_existing_home_assistant_identity(self):
        with patch.dict(web.os.environ, {"AVAILABLE_VOLUME_PATHS": "/volume1,/volume2"}):
            self.assertEqual(web.volume_inventory(), [
                {"path": "/host/volume1", "label": "data"},
                {"path": "/host/volume2", "label": "data2"},
            ])

    def test_inventory_and_target_validation_do_not_open_disks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "block" / "sda" / "queue").mkdir(parents=True)
            (root / "block" / "sda" / "queue" / "rotational").write_text("1\n")
            device = root / "devices" / "pci0000:00" / "ata1" / "host0" / "0:0:0:0"
            device.mkdir(parents=True)
            (root / "block" / "sda" / "device").symlink_to(device)
            identifier = hashlib.sha256(b"/sys/devices/pci0000:00/ata1/host0/0:0:0:0").hexdigest()[:10]
            self.assertEqual(web.disk_inventory(root), [{"id": identifier, "path": "/dev/sda", "type": "HDD", "transport": "sata"}])
            good = {"devices": ["/dev/sda"], "volumes": {"data1": "/host/volume1"}}
            self.assertEqual(reader.valid_targets(good, root), good)
            # A selected disk that is gone is skipped, so the other readings continue.
            self.assertEqual(reader.valid_targets({"devices": ["/dev/sda", "/dev/sdb"], "volumes": {}}, root),
                             {"devices": ["/dev/sda"], "volumes": {}})
            for bad in (
                {"devices": ["/dev/sda"], "volumes": {"data1": "/etc"}},
                {"devices": [{"path": "/dev/sda"}], "volumes": {}},
            ):
                with self.assertRaises(ValueError):
                    reader.valid_targets(bad, root)

    def test_selection_follows_the_disk_when_linux_renames_it(self):
        inventory = [
            {"id": "aaaaaaaaaa", "path": "/dev/sdb", "type": "HDD", "transport": "sata"},
            {"id": "bbbbbbbbbb", "path": "/dev/sda", "type": "SATA SSD", "transport": "sata"},
        ]
        config = {"disks": ["aaaaaaaaaa"], "sensor_groups": ["hdd"], "volumes": [], "intervals": web.DEFAULT_INTERVALS}
        with patch.object(web, "disk_inventory", return_value=inventory), patch.object(web, "volume_inventory", return_value=[]):
            self.assertEqual(web.targets_for_config(config)["devices"], ["/dev/sdb"])
            # Settings saved by 0.3.0b3 and earlier keep working.
            self.assertEqual(web.targets_for_config({**config, "disks": ["/dev/sdb"]})["devices"], ["/dev/sdb"])

    def test_nvme_interval_shortens_disk_sampling_only_with_a_sata_ssd(self):
        intervals = {**web.DEFAULT_INTERVALS, "hdd": 60, "nvme": 15}
        hdd = {"id": "aaaaaaaaaa", "path": "/dev/sda", "type": "HDD", "transport": "sata"}
        ssd = {"id": "bbbbbbbbbb", "path": "/dev/sdb", "type": "SATA SSD", "transport": "sata"}
        config = {"sensor_groups": ["hdd", "nvme"], "intervals": intervals}
        self.assertEqual(web.disk_interval_seconds(config, [hdd]), 3600)
        self.assertEqual(web.disk_interval_seconds(config, [hdd, ssd]), 900)

    def test_token_check_survives_a_non_ascii_header(self):
        handler = web.Handler.__new__(web.Handler)
        handler.headers = {"Authorization": "Bearer t\u00f6ken"}
        with tempfile.TemporaryDirectory() as folder:
            token = Path(folder) / "token"
            token.write_text("token\n", encoding="ascii")
            with patch.object(web, "TOKEN", token):
                self.assertFalse(handler._authorized())
                handler.headers = {"Authorization": "Bearer token"}
                self.assertTrue(handler._authorized())

    def test_b3_disk_names_are_stored_by_id_once_and_missing_disks_stay_selected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config_path, targets_path = root / "config.json", root / "targets.json"
            legacy = {"nas_id": "testnas", "nas_name": "Test NAS", "mqtt_host": "192.0.2.1", "mqtt_port": 1883,
                      "mqtt_user": "telemetry", "mqtt_protocol": "5", "mqtt_tls": False,
                      "disks": ["/dev/sda", "/dev/sdc"], "volumes": [], "sensor_groups": ["hdd"],
                      "intervals": web.DEFAULT_INTERVALS}
            config_path.write_text(json.dumps(legacy))
            inventory = [{"id": "aaaaaaaaaa", "path": "/dev/sda", "type": "HDD", "transport": "sata"}]
            with patch.object(web, "CONFIG", config_path), patch.object(web, "TARGETS", targets_path), \
                 patch.object(web, "disk_inventory", return_value=inventory), \
                 patch.object(web, "volume_inventory", return_value=[]):
                web.restore_runtime_targets()
                saved = json.loads(config_path.read_text())
                self.assertEqual(saved["disk_ids"], ["aaaaaaaaaa", "/dev/sdc"])
                # The names stay, so going back to 0.3.0b3 still finds the disks.
                self.assertEqual(saved["disks"], ["/dev/sda", "/dev/sdc"])
                self.assertEqual(json.loads(targets_path.read_text())["device_ids"], {"/dev/sda": "aaaaaaaaaa"})
                # An unconverted old name is not an ID, so the reader never looks it up.
                self.assertEqual(json.loads(targets_path.read_text())["missing_ids"], [])
                # The missing legacy disk counts as an internal HDD, so the maximum waits for it.
                self.assertEqual(web.missing_disks(saved, inventory),
                                 [{"id": "/dev/sdc", "type": "HDD", "transport": "sata"}])
                # A disk selected by ID that is unplugged now can stay selected when saving.
                current = {**saved, "disk_ids": ["aaaaaaaaaa", "dddddddddd"],
                           "disk_details": {"dddddddddd": {"type": "HDD", "transport": "usb"}}}
                config_path.write_text(json.dumps(current))
                raw = {**legacy, "disks": ["aaaaaaaaaa", "dddddddddd"], "mqtt_password": "test-only"}
                config, _ = web.validate_config(raw)
                self.assertEqual(config["disk_details"]["dddddddddd"], {"type": "HDD", "transport": "usb"})
                self.assertEqual((config["disks"], config["disk_ids"]), (["/dev/sda"], ["aaaaaaaaaa", "dddddddddd"]))
                with self.assertRaises(ValueError):
                    web.validate_config({**legacy, "disks": ["eeeeeeeeee"], "mqtt_password": "test-only"})

    def test_reader_skips_a_disk_whose_name_now_belongs_to_another_disk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "block" / "sda" / "queue").mkdir(parents=True)
            (root / "block" / "sda" / "queue" / "rotational").write_text("1\n")
            device = root / "devices" / "pci0000:00" / "ata3" / "host2" / "2:0:0:0"
            device.mkdir(parents=True)
            (root / "block" / "sda" / "device").symlink_to(device)
            good = web.disk_inventory(root)[0]["id"]
            targets = {"devices": ["/dev/sda"], "volumes": {}}
            self.assertEqual(reader.valid_targets({**targets, "device_ids": {"/dev/sda": good}}, root)["devices"], ["/dev/sda"])
            self.assertEqual(reader.valid_targets({**targets, "device_ids": {"/dev/sda": "0000000000"}}, root)["devices"], [])
            # The selected disk now answers as sdb: the reader follows it.
            (root / "block" / "sda").rename(root / "block" / "sdb")
            self.assertEqual(reader.valid_targets({**targets, "device_ids": {"/dev/sda": good}}, root)["devices"], ["/dev/sdb"])
            # A selected disk that was absent when the targets were written is read once it appears.
            self.assertEqual(reader.valid_targets({"devices": [], "volumes": {}, "missing_ids": [good]}, root)["devices"], ["/dev/sdb"])

    def test_usb_disk_keeps_its_id_when_plugged_in_again(self):
        from ugreen_telemetry.disks import disk_id
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            first = root / "devices" / "pci0000:00" / "usb2" / "2-1" / "2-1:1.0" / "host6" / "target6:0:0" / "6:0:0:0"
            again = root / "devices" / "pci0000:00" / "usb2" / "2-1" / "2-1:1.0" / "host9" / "target9:0:0" / "9:0:0:0"
            other_port = root / "devices" / "pci0000:00" / "usb2" / "2-2" / "2-2:1.0" / "host9" / "target9:0:0" / "9:0:0:0"
            self.assertEqual(disk_id(first, root), disk_id(again, root))
            self.assertNotEqual(disk_id(first, root), disk_id(other_port, root))

    def test_password_is_kept_out_of_config_and_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            secret = root / "secrets"
            data.mkdir()
            secret.mkdir()
            raw = {
                "nas_id": "testnas", "nas_name": "Test NAS", "mqtt_host": "192.0.2.1",
                "mqtt_port": 1883, "mqtt_user": "telemetry", "mqtt_password": "private-test-password",
                "mqtt_protocol": "5", "mqtt_tls": False, "disks": ["/dev/sda"],
                "volumes": ["/host/volume1"], "sensor_groups": ["cpu", "hdd", "volume"],
            }
            with patch.object(web, "CONFIG", data / "config.json"), patch.object(web, "TARGETS", data / "targets.json"), \
                 patch.object(web, "PASSWORD", secret / "mqtt_password"), \
                 patch.object(web, "disk_inventory", return_value=[{"id": "aaaaaaaaaa", "path": "/dev/sda", "type": "HDD", "transport": "sata"}]), \
                 patch.object(web, "volume_inventory", return_value=[{"path": "/host/volume1", "label": "data"}]):
                web.save_config(raw)
                self.assertNotIn("private-test-password", (data / "config.json").read_text())
                self.assertNotIn("private-test-password", (data / "targets.json").read_text())
                self.assertEqual(json.loads((data / "targets.json").read_text()),
                                 {"devices": ["/dev/sda"], "device_ids": {"/dev/sda": "aaaaaaaaaa"}, "missing_ids": [], "volumes": {"data": "/host/volume1"},
                                  "interval_seconds": 900, "volume_interval_seconds": 900})
                self.assertEqual((data / "targets.json").stat().st_mode & 0o777, 0o644)
                self.assertEqual((data / "config.json").stat().st_mode & 0o777, 0o600)
                self.assertEqual((secret / "mqtt_password").stat().st_mode & 0o777, 0o600)

    def test_disabled_storage_groups_are_not_sampled(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            secret = root / "secrets"
            data.mkdir()
            secret.mkdir()
            raw = {
                "nas_id": "testnas", "nas_name": "Test NAS", "mqtt_host": "192.0.2.1",
                "mqtt_port": 1883, "mqtt_user": "telemetry", "mqtt_password": "private-test-password",
                "mqtt_protocol": "5", "mqtt_tls": False,
                "disks": ["/dev/sda", "/dev/sdb"], "volumes": ["/host/volume1"],
                "sensor_groups": ["cpu", "nvme"],
            }
            disks = [{"id": "aaaaaaaaaa", "path": "/dev/sda", "type": "HDD", "transport": "sata"}, {"id": "bbbbbbbbbb", "path": "/dev/sdb", "type": "SATA SSD", "transport": "sata"}]
            with patch.object(web, "CONFIG", data / "config.json"), patch.object(web, "TARGETS", data / "targets.json"), \
                 patch.object(web, "PASSWORD", secret / "mqtt_password"), \
                 patch.object(web, "disk_inventory", return_value=disks), \
                 patch.object(web, "volume_inventory", return_value=[{"path": "/host/volume1", "label": "data"}]):
                web.save_config(raw)
                self.assertEqual(json.loads((data / "targets.json").read_text()),
                                 {"devices": ["/dev/sdb"], "device_ids": {"/dev/sdb": "bbbbbbbbbb"}, "missing_ids": [], "volumes": {},
                                  "interval_seconds": 900, "volume_interval_seconds": 900})

    def test_runtime_targets_are_restored_from_persistent_config(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            runtime = root / "runtime"
            secrets = root / "secrets"
            for path in (data, runtime, secrets):
                path.mkdir()
            raw = {
                "nas_id": "testnas", "nas_name": "Test NAS", "mqtt_host": "192.0.2.1",
                "mqtt_port": 1883, "mqtt_user": "telemetry", "mqtt_password": "private-test-password",
                "mqtt_protocol": "5", "mqtt_tls": False, "disks": ["/dev/sda"],
                "volumes": ["/host/volume1"], "sensor_groups": ["hdd", "volume"],
            }
            with patch.object(web, "CONFIG", data / "config.json"), \
                 patch.object(web, "TARGETS", runtime / "targets.json"), \
                 patch.object(web, "PASSWORD", secrets / "mqtt_password"), \
                 patch.object(web, "disk_inventory", return_value=[{"id": "aaaaaaaaaa", "path": "/dev/sda", "type": "HDD", "transport": "sata"}]), \
                 patch.object(web, "volume_inventory", return_value=[{"path": "/host/volume1", "label": "data"}]):
                web.save_config(raw)
                self.assertFalse((data / "targets.json").exists())
                (runtime / "targets.json").unlink()  # Simulate a cleared RAM volume after restart.
                web.restore_runtime_targets()
                self.assertEqual(json.loads((runtime / "targets.json").read_text()),
                                 {"devices": ["/dev/sda"], "device_ids": {"/dev/sda": "aaaaaaaaaa"}, "missing_ids": [], "volumes": {"data": "/host/volume1"},
                                  "interval_seconds": 900, "volume_interval_seconds": 900})
                self.assertEqual((runtime / "targets.json").stat().st_mode & 0o777, 0o644)

            with patch.object(web, "CONFIG", data / "config.json"), \
                 patch.object(web, "TARGETS", runtime / "targets.json"), \
                 patch.object(web, "disk_inventory", return_value=[]), \
                 patch.object(web, "volume_inventory", return_value=[]):
                web.restore_runtime_targets()
                self.assertEqual(json.loads((runtime / "targets.json").read_text()),
                                 {"devices": [], "device_ids": {}, "missing_ids": ["aaaaaaaaaa"], "volumes": {},
                                  "interval_seconds": 900, "volume_interval_seconds": 900})

    def test_empty_snapshot_replaces_old_storage_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "telemetry.json"
            path.write_text('{"readings":[{"temperature":42}]}')
            reader.write_empty_snapshot(path)
            data = json.loads(path.read_text())
            self.assertEqual(data["readings"], [])
            self.assertEqual(data["volumes"], [])
            self.assertEqual(data["hdd_count"], 0)

    def test_setup_token_rejects_missing_and_wrong_values(self):
        with tempfile.TemporaryDirectory() as folder:
            token = Path(folder) / "admin_token"
            token.write_text("test-token\n")
            handler = object.__new__(web.Handler)
            with patch.object(web, "TOKEN", token):
                handler.headers = {}
                self.assertFalse(handler._authorized())
                handler.headers = {"Authorization": "Bearer wrong-token"}
                self.assertFalse(handler._authorized())
                handler.headers = {"Authorization": "Bearer test-token"}
                self.assertTrue(handler._authorized())

    def test_saved_password_requires_setup_token_and_preserves_trailing_spaces(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = root / "admin_token"
            password = root / "mqtt_password"
            token.write_text("test-token\n")
            password.write_text("private-test-password  \n")
            handler = object.__new__(web.Handler)
            handler.path = "/api/password"
            handler._json = Mock()
            with patch.object(web, "TOKEN", token), patch.object(web, "PASSWORD", password):
                handler.headers = {"Authorization": "Bearer wrong-token"}
                handler.do_GET()
                handler._json.assert_called_with(401, {"error": "Invalid or missing setup token"})
                handler.headers = {"Authorization": "Bearer test-token"}
                handler.do_GET()
                handler._json.assert_called_with(200, {"password": "private-test-password  "})

    def test_publisher_restarts_on_config_save_signal(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.json"
            changed = threading.Event()
            supervisor = web.PublisherSupervisor()
            calls = 0

            def advance(_timeout):
                nonlocal calls
                calls += 1
                if calls == 1:
                    config.write_text("{}", encoding="utf-8")
                    changed.set()
                else:
                    supervisor.stop.set()

            with patch.object(web, "CONFIG", config), patch.object(web, "CONFIG_CHANGED", changed), \
                 patch.object(supervisor.stop, "wait", side_effect=advance), \
                 patch.object(supervisor, "_restart") as restart:
                supervisor.run()
                restart.assert_called_once()


if __name__ == "__main__":
    unittest.main()
