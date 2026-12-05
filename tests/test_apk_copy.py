from dataclasses import replace
from pathlib import Path
import unittest
import zipfile

from qum.android import InstalledAPK, copy_installed_apk
from tests.support import temporary_directory

APP = InstalledAPK("com.example.demo", 2, "/data/app/~~a==/demo==/base.apk", False, 0)


class APKCopyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = temporary_directory()
        self.root = Path(self.temporary.name)
        self.destination = self.root / "saved app.apk"
        self.calls = []
        self.user = "0"
        self.failure = None
        self.invalid = False
        self.manifest = True

    def tearDown(self):
        self.temporary.cleanup()

    def adb(self, arguments, timeout=10):
        self.calls.append((arguments, timeout))
        if arguments == ["shell", "am", "get-current-user"]:
            return self.user
        if arguments[:4] == ["shell", "pm", "list", "packages"]:
            return "" if "-s" in arguments else f"package:{APP.apk_path}={APP.package_name} versionCode:2"
        if arguments[0] == "pull":
            if self.failure:
                raise self.failure
            if self.invalid:
                Path(arguments[2]).write_bytes(b"not an APK")
            else:
                with zipfile.ZipFile(arguments[2], "w") as archive:
                    archive.writestr("AndroidManifest.xml" if self.manifest else "readme.txt", b"test")
            return "1 file pulled"
        raise AssertionError(arguments)

    def test_copy_main_apk_atomically(self):
        self.destination.write_bytes(b"previous file")
        self.assertEqual(copy_installed_apk(self.adb, APP, self.destination), str(self.destination))
        with zipfile.ZipFile(self.destination) as archive:
            self.assertIn("AndroidManifest.xml", archive.namelist())
        pull, timeout = self.calls[-1]
        self.assertEqual(pull[:2], ["pull", APP.apk_path])
        self.assertEqual(timeout, 180)
        self.assertNotEqual(pull[2], str(self.destination))
        self.assertFalse(list(self.root.glob(".qum-apk-*")))

    def test_stale_path_version_or_android_user_never_pulled(self):
        for changed in (replace(APP, apk_path="/private/other.apk"), replace(APP, version_code=3),
                        replace(APP, user_id=10), replace(APP, package_name="other.package")):
            with self.subTest(app=changed), self.assertRaisesRegex(RuntimeError, "刷新"):
                copy_installed_apk(self.adb, changed, self.destination)
        self.assertFalse(any(call[0][0] == "pull" for call in self.calls))
        self.assertFalse(self.destination.exists())

    def test_changed_active_android_user_is_rejected(self):
        self.user = "10"
        with self.assertRaises(RuntimeError):
            copy_installed_apk(self.adb, APP, self.destination)
        self.assertFalse(any(call[0][0] == "pull" for call in self.calls))

    def test_transfer_failure_timeout_and_invalid_apk_preserve_original(self):
        for failure, invalid, manifest in ((RuntimeError("Permission denied"), False, True),
                                           (TimeoutError("timeout"), False, True),
                                           (None, True, True), (None, False, False)):
            self.failure, self.invalid, self.manifest = failure, invalid, manifest
            self.destination.write_bytes(b"preserve")
            with self.subTest(failure=failure, invalid=invalid, manifest=manifest), self.assertRaises((RuntimeError, TimeoutError)):
                copy_installed_apk(self.adb, APP, self.destination)
            self.assertEqual(self.destination.read_bytes(), b"preserve")
            self.assertFalse(list(self.root.glob(".qum-apk-*")))

    def test_missing_path_or_wrong_extension_rejected(self):
        for app, destination in ((replace(APP, apk_path=""), self.destination),
                                 (replace(APP, apk_path="relative.apk"), self.destination),
                                 (APP, self.destination.with_suffix(".txt"))):
            with self.subTest(app=app, destination=destination), self.assertRaises(ValueError):
                copy_installed_apk(self.adb, app, destination)
        self.assertFalse(self.calls)
