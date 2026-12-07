import contextlib
import io
import sys

from qum.android import native_abi
from scripts.configure_android import configure
from tests.test_android import AndroidFixture, PACKAGE


class ConfigureAndroidTest(AndroidFixture):
    def configure(self, **options):
        with contextlib.redirect_stdout(io.StringIO()):
            return configure(self.store, self.tools, **options)

    def test_repeatable_and_preserves_existing_image(self):
        manager, config = self.configure(name="My Android")
        self.assertEqual(self.store.settings()["android_sdk"], str(self.sdk))
        newer = self.sdk / f"system-images/android-37.0/google_apis/{native_abi()}"
        newer.mkdir(parents=True)
        (newer / "system.img").touch()
        _, repeated = self.configure(name="My Android")
        self.assertEqual(repeated.id, config.id)
        self.assertEqual(repeated.image, PACKAGE)
        self.assertEqual(len(manager.list_devices()), 1)
        with self.assertRaises(ValueError):
            self.configure(name="My Android", image=PACKAGE.replace("35", "37.0"))

    def test_explicit_resource_settings_only(self):
        _, first = self.configure(name="My Android", memory=4096, cpus=4, gpu="software")
        _, updated = self.configure(name="My Android", cpus=2)
        self.assertEqual(updated.id, first.id)
        self.assertEqual(updated.memory_mb, 4096)
        self.assertEqual(updated.cpus, 2)
        self.assertEqual(updated.gpu, "software")

    def test_api37_rejects_ineffective_low_memory_requests(self):
        package = PACKAGE.replace("android-35", "android-37.0")
        image = self.tools.image_path(package)
        image.mkdir(parents=True)
        (image / "system.img").touch()
        with self.assertRaisesRegex(ValueError, "4096"):
            self.configure(image=package, memory=1536)
        self.assertEqual(self.manager.list_devices(), [])
        _, config = self.configure(image=package)
        self.assertEqual(config.memory_mb, 4096)
        android16 = PACKAGE.replace("android-35", "android-36")
        path = self.tools.image_path(android16)
        path.mkdir(parents=True)
        (path / "system.img").touch()
        with self.assertRaisesRegex(ValueError, "2560"):
            self.configure(name="Android 16", image=android16, memory=2048)

    def test_missing_tool_does_not_create_partial_device(self):
        suffix = ".bat" if sys.platform == "win32" else ""
        (self.sdk / "cmdline-tools/latest/bin" / ("avdmanager" + suffix)).unlink()
        with self.assertRaises(FileNotFoundError):
            self.configure()
        self.assertEqual(self.manager.list_devices(), [])
        self.assertNotIn("android_sdk", self.store.settings())
