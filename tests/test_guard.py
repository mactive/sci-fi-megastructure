"""Offline tests. No Blender, GPU, or large memory allocation is needed."""
import fcntl
import json
from pathlib import Path
import signal
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import render_guard as guard


def png(width=1920, height=8, truncate_rows=False):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 16, 2, 0, 0, 0)
    rows = bytes((width * 6 + 1) * (height - int(truncate_rows)))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class GuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.scene = self.root / "sample.blend"
        self.scene.write_bytes(b"fixture")
        self.out = self.root / "frames"
        self.out.mkdir()
        self.args = guard.parser().parse_args([
            str(self.scene), "--output", str(self.out), "--frames", "1-5",
            "--blender", sys.executable,
        ])
        self.calls = []

    def simulate(self, cmd, folder, lock, memory, limit, timeout, batch):
        self.calls.append(batch)
        self.assertEqual(json.loads(cmd[-1])["frames"], batch)
        guard.atomic_json(folder / "size.json", [1920, 8])
        for n in batch:
            with guard.frame_path(folder, n).open("xb") as output:
                output.write(png())

    def test_defaults_and_selectors(self):
        self.assertEqual((self.args.limit_gib, self.args.batch_size, self.args.resolution), (40, 4, "1080p"))
        self.assertEqual(guard.frames("3,1,5-7,3"), [1, 3, 5, 6, 7])
        for invalid in ["4-1", "-1", "2,", "1-10000000"]:
            with self.assertRaises(ValueError):
                guard.frames(invalid)

    def test_batch_skip_and_repair(self):
        with mock.patch.object(guard, "run_batch", self.simulate):
            guard.run(self.args)
            self.assertEqual(self.calls, [[1, 2, 3, 4], [5]])
            self.calls.clear()
            guard.run(self.args)
            self.assertFalse(self.calls)
            guard.frame_path(self.out, 2).unlink()
            guard.frame_path(self.out, 4).write_bytes(png()[:-5])
            self.args.limit_gib = 24
            guard.run(self.args)
            self.assertEqual(self.calls, [[2, 4]])
            self.assertEqual(len(list(self.out.glob("*.partial"))), 1)

    def test_invalid_images(self):
        path = self.out / "test.png"
        data = png()
        for value in [data[:40], png(truncate_rows=True), png(960), data[:-1] + b"!", data + b"bad"]:
            path.write_bytes(value)
            self.assertFalse(guard.png_ok(path, [1920, 8]))

    def test_revision_and_size_do_not_mix(self):
        with mock.patch.object(guard, "run_batch", self.simulate):
            guard.run(self.args)
            for name, value in [("resolution", "4k"), ("revision", "new"), ("samples", 10)]:
                with mock.patch.object(self.args, name, value), self.assertRaises(guard.Stop):
                    guard.run(self.args)
            self.scene.write_bytes(b"new")
            with self.assertRaises(guard.Stop):
                guard.run(self.args)
            self.assertEqual(len(self.calls), 2)

    def test_pause_and_resume(self):
        pause = self.out / "PAUSE"

        def once(*args):
            self.simulate(*args)
            pause.touch()

        with mock.patch.object(guard, "run_batch", once), self.assertRaises(guard.Stop):
            guard.run(self.args)
        self.assertEqual(self.calls, [[1, 2, 3, 4]])
        pause.unlink()
        with mock.patch.object(guard, "run_batch", self.simulate):
            guard.run(self.args)
        self.assertEqual(self.calls[-1], [5])

    def test_lock_and_unowned_files(self):
        with (self.out / ".guard.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(guard.Stop, "already rendering"):
                guard.run(self.args)
        (self.out / "foreign.png").write_bytes(b"unrelated")
        with self.assertRaisesRegex(guard.Stop, "empty output"):
            guard.run(self.args)

    def test_preflight_pressure(self):
        mem = mock.Mock()
        mem.pressure.return_value = "warning"
        with mock.patch.object(guard, "monitor", return_value=mem), \
                mock.patch.object(guard.subprocess, "Popen") as launch, self.assertRaises(guard.Stop):
            guard.run(self.args)
        launch.assert_not_called()

    def test_monitor_stops_child_and_does_not_retry(self):
        for event in ("memory-limit", "system-pressure", "metrics-failure"):
            mem = mock.Mock()
            mem.pressure.side_effect = ["normal", "warning" if event == "system-pressure" else "normal"]
            mem.used.return_value = 40 if event == "memory-limit" else 1
            if event == "metrics-failure":
                mem.used.side_effect = OSError("sampling failed")
            proc = mock.Mock(pid=192, returncode=-15)
            proc.poll.return_value = None
            with mock.patch.object(guard, "monitor", return_value=mem), \
                    mock.patch.object(guard.subprocess, "Popen", return_value=proc) as start, \
                    self.assertRaises((guard.Stop, OSError)):
                guard.run(self.args)
            start.assert_called_once()
            proc.send_signal.assert_called_once_with(signal.SIGTERM)
            if event != "metrics-failure":
                self.assertIn(event, (self.out / "memory.tsv").read_text())

    def test_crash_never_restarts(self):
        proc = mock.Mock(pid=191, returncode=-9)
        proc.poll.return_value = -9
        mem = mock.Mock()
        mem.pressure.return_value = "normal"
        with mock.patch.object(guard, "monitor", return_value=mem), \
                mock.patch.object(guard.subprocess, "Popen", return_value=proc) as start, \
                self.assertRaisesRegex(guard.Stop, "unexpectedly"):
            guard.run(self.args)
        start.assert_called_once()

    def test_linux_metric(self):
        mem = guard.LinuxMemory()
        with mock.patch.object(Path, "read_text", return_value="VmRSS: 1048576 kB\nVmSwap: 524288 kB"):
            self.assertEqual(mem.used(15), 1.5)
        with mock.patch.object(Path, "read_text", return_value="MemTotal: 10000 kB\nMemAvailable: 499 kB"):
            self.assertEqual(mem.pressure(), "warning")


if __name__ == "__main__":
    unittest.main()
