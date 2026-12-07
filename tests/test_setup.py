from __future__ import annotations

import hashlib
import io
import os
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from qum import setup as env
from tests.support import temporary_directory

MANIFEST = b"""<?xml version="1.0"?>
<root xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<remotePackage path="cmdline-tools;latest"><archives>
<archive><complete><size>1</size><checksum type="sha1">aaa</checksum><url>cmd-linux.zip</url></complete><host-os>linux</host-os></archive>
<archive><complete><size>1</size><checksum type="sha1">bbb</checksum><url>cmd-mac-x64.zip</url></complete><host-os>macosx</host-os><host-arch>x64</host-arch></archive>
<archive><complete><size>1</size><checksum type="sha1">ccc</checksum><url>cmd-mac-arm.zip</url></complete><host-os>macosx</host-os><host-arch>aarch64</host-arch></archive>
<archive><complete><size>1</size><checksum type="sha1">ddd</checksum><url>cmd-win.zip</url></complete><host-os>windows</host-os></archive>
</archives></remotePackage></root>"""


class FakeResponse(io.BytesIO):
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def context():
    logs = []
    return env.Context(logs.append, lambda *_a: None), logs


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.temporary = temporary_directory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_manifest_selects_host_archive(self):
        with patch("qum.setup.urllib.request.urlopen", side_effect=lambda *a, **k: FakeResponse(MANIFEST)):
            for system, arm, expected in (("macosx", True, "cmd-mac-arm.zip"), ("macosx", False, "cmd-mac-x64.zip"),
                                          ("windows", True, "cmd-win.zip"), ("linux", False, "cmd-linux.zip")):
                with patch("qum.setup.host_os", return_value=system), patch("qum.setup.is_arm", return_value=arm):
                    self.assertEqual(env._cmdline_archive()[0], expected)

    def test_download_verifies_checksum(self):
        payload = b"x" * 1000
        ctx, _logs = context()
        target = self.root / "file"
        with patch("qum.setup.urllib.request.urlopen", side_effect=lambda *a, **k: FakeResponse(payload)):
            env.download("https://example.invalid/f", target, ctx, "sha256", hashlib.sha256(payload).hexdigest())
            with self.assertRaises(RuntimeError):
                env.download("https://example.invalid/f", target, ctx, "sha256", "0" * 64)

    def test_download_resumes_after_truncation(self):
        payload = b"abcdefghij" * 100
        ctx, logs = context()
        target = self.root / "resumed"

        class PartResponse(io.BytesIO):
            def __init__(self, data, status, length):
                super().__init__(data)
                self.status = status
                self.headers = {"Content-Length": str(length)}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.close()

        def fake_open(req, timeout=30):
            if req.headers.get("Range") == "bytes=400-":
                return PartResponse(payload[400:], 206, len(payload) - 400)
            return PartResponse(payload[:400], 200, len(payload))

        with patch("qum.setup.urllib.request.urlopen", side_effect=fake_open), patch("qum.setup.time.sleep"):
            env.download("https://example.invalid/f", target, ctx, "sha256", hashlib.sha256(payload).hexdigest())
        self.assertEqual(target.read_bytes(), payload)
        self.assertTrue(any("续传重试" in line for line in logs))

    def test_extract_zip_rejects_path_traversal_and_keeps_exec_bit(self):
        ctx, _logs = context()
        archive = self.root / "a.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            info = zipfile.ZipInfo("tools/bin/run")
            info.external_attr = 0o755 << 16
            bundle.writestr(info, "#!/bin/sh\n")
        out = self.root / "out"
        env.extract_zip(archive, out, ctx)
        if os.name != "nt":
            self.assertTrue(os.access(out / "tools/bin/run", os.X_OK))
        evil = self.root / "evil.zip"
        with zipfile.ZipFile(evil, "w") as bundle:
            bundle.writestr("../escape.txt", "x")
        with self.assertRaises(RuntimeError):
            env.extract_zip(evil, self.root / "out2", ctx)
        self.assertFalse((self.root / "escape.txt").exists())

    def test_java_major_parsing(self):
        class Result:
            def __init__(self, text):
                self.stdout, self.stderr = "", text
        for text, expected in (('openjdk version "17.0.9" 2023', 17), ('java version "1.8.0_391"', 8),
                               ('openjdk version "21" 2023', 21), ("garbage", None)):
            with patch("qum.setup.subprocess.run", return_value=Result(text)):
                self.assertEqual(env.java_major(Path("java")), expected)

    def test_check_and_blocking_on_empty_sdk(self):
        with patch("qum.setup.java_executable", return_value=None), patch("qum.setup.scrcpy_path", return_value=None):
            items = env.check(self.root / "sdk")
        state = {item.key: item.ok for item in items}
        for key in ("java", "cmdline", "platform-tools", "emulator", "image", "scrcpy"):
            self.assertFalse(state[key], key)
        self.assertEqual(env.blocked_reason("cmdline", items), "")
        self.assertIn("命令行工具", env.blocked_reason("emulator", items))

    def test_image_choices_match_image_pattern(self):
        from qum.android import IMAGE_PATTERN
        for abi in ("arm64-v8a", "x86_64"):
            for _label, package in env.image_choices(abi):
                self.assertTrue(IMAGE_PATTERN.fullmatch(package), package)

    def test_run_streaming_reports_percent_progress(self):
        logs = []
        progress = []
        ctx = env.Context(logs.append, lambda done, total: progress.append((done, total)))

        class FakeProc:
            def __init__(self):
                self.stdout = io.StringIO("Fetching...\n15% Downloading...\n18% Downloading...\n100% Done\n")
                self.stdin = None

            def wait(self):
                return 0

        with patch("qum.setup.subprocess.Popen", return_value=FakeProc()):
            env.run_streaming(ctx, ["sdkmanager", "--install", "emulator"])
        self.assertEqual(progress[0], (0, 0))
        self.assertIn((15, 100), progress)
        self.assertIn((18, 100), progress)
        self.assertEqual(progress[-1], (100, 100))


if __name__ == "__main__":
    unittest.main()
