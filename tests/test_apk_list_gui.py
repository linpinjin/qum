import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from qum.android import InstalledAPK

ENABLED = os.environ.get("QUM_TEST_GUI") == "1" and importlib.util.find_spec("PySide6") is not None
if ENABLED:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog, QMenu
    from qum.apk_list import APKListWidget, choose_apk_destination

APP = InstalledAPK("com.example.demo", 1, "/data/base.apk", False, 0)


@unittest.skipUnless(ENABLED, "Set QUM_TEST_GUI=1 for APK menu tests")
class APKMenuTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.widget = APKListWidget()
        self.widget.resize(800, 450)
        self.widget.set_apps([APP, InstalledAPK("z.example", 2, "/system/z.apk", True, 0)])
        self.widget.set_copy_enabled(True)
        self.received = []
        self.widget.copy_requested.connect(self.received.append)
        self.widget.show()
        self.app.processEvents()

    def tearDown(self):
        self.widget.close()
        self.widget.deleteLater()
        self.app.processEvents()

    def open_menu(self, choose=None):
        menu = QMenu()
        position = self.widget.table.visualItemRect(self.widget.table.item(0, 2)).center()
        with patch("qum.apk_list.QMenu", return_value=menu), \
                patch.object(menu, "exec", side_effect=lambda _pos: choose(menu) if choose else menu.actions()[0]):
            self.widget.show_context_menu(position)
        return menu

    def test_right_click_uses_clicked_sorted_filtered_row(self):
        self.widget.table.sortItems(0, Qt.SortOrder.DescendingOrder)
        self.widget.search.setText("z.example")
        menu = self.open_menu()
        self.assertEqual([action.text() for action in menu.actions()], ["复制apk"])
        self.assertEqual(self.received[0].package_name, "z.example")
        self.assertEqual(self.received[0].apk_path, "/system/z.apk")

    def test_disabled_copy_and_empty_space_do_not_export(self):
        self.widget.set_copy_enabled(False)
        self.open_menu()
        self.assertFalse(self.received)
        self.widget.clear()
        with patch("qum.apk_list.QMenu") as menu:
            self.widget.show_context_menu(self.widget.table.viewport().rect().center())
            menu.assert_not_called()

    def test_changed_list_while_menu_open_discards_old_action(self):
        def choose(menu):
            self.widget.clear()
            return menu.actions()[0]
        self.open_menu(choose)
        self.assertFalse(self.received)

    def test_save_dialog_defaults_documents_package_filename_and_apk_suffix(self):
        dialog = Mock()
        dialog.exec.return_value = QDialog.DialogCode.Accepted
        dialog.selectedFiles.return_value = ["chosen.apk"]
        with patch("qum.apk_list.QFileDialog", return_value=dialog) as factory:
            self.assertEqual(choose_apk_destination(self.widget, APP), "chosen.apk")
        self.assertEqual(factory.call_args.args, (self.widget, "复制apk", str(Path.home() / "Documents")))
        dialog.selectFile.assert_called_once_with("com.example.demo.apk")
        dialog.setDefaultSuffix.assert_called_once_with("apk")
        dialog.exec.return_value = QDialog.DialogCode.Rejected
        with patch("qum.apk_list.QFileDialog", return_value=dialog):
            self.assertEqual(choose_apk_destination(self.widget, APP), "")
