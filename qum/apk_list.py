"""Shared read-only package table for AVDs and explicitly selected USB phones."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMenu, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)


def choose_apk_destination(parent, app):
    dialog = QFileDialog(parent, "复制apk", str(Path.home() / "Documents"))
    dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
    dialog.setFileMode(QFileDialog.FileMode.AnyFile)
    dialog.setNameFilter("Android 安装包 (*.apk)")
    dialog.setDefaultSuffix("apk")
    dialog.selectFile(app.package_name + ".apk")
    if dialog.exec() == QDialog.DialogCode.Accepted:
        return dialog.selectedFiles()[0]
    return ""


class APKListWidget(QWidget):
    copy_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.has_result = False
        self.user_id = None
        self.revision = 0
        self.copy_enabled = False
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.refresh_button = QPushButton("刷新列表")
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索包名或 APK 路径…")
        self.category = QComboBox()
        for label, value in (("全部应用", "all"), ("用户应用", "user"), ("系统应用", "system")):
            self.category.addItem(label, value)
        filters.addWidget(self.refresh_button)
        filters.addWidget(self.search, 1)
        filters.addWidget(self.category)
        layout.addLayout(filters)
        scope = QLabel("列出当前 Android 用户的全部已安装应用（含系统应用）；路径为主 APK，拆分包不逐文件列出。")
        scope.setObjectName("muted")
        scope.setWordWrap(True)
        layout.addWidget(scope)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["包名", "版本代码", "类型", "APK 路径"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        for column, width in enumerate((240, 100, 90)):
            self.table.setColumnWidth(column, width)
        self.table.setSortingEnabled(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_context_menu)
        layout.addWidget(self.table)
        self.status = QLabel("请选择设备后读取应用列表")
        self.status.setObjectName("muted")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.search.textChanged.connect(self.filter_rows)
        self.category.currentIndexChanged.connect(self.filter_rows)

    def set_copy_enabled(self, enabled):
        self.copy_enabled = bool(enabled)

    def show_context_menu(self, position):
        row = self.table.indexAt(position).row()
        if row < 0 or not self.has_result:
            return
        app = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        if app is None:
            return
        self.table.setCurrentCell(row, 0)
        self.table.selectRow(row)
        menu = QMenu(self)
        copy = menu.addAction("复制apk")
        copy.setEnabled(self.copy_enabled and bool(app.apk_path))
        revision = self.revision
        try:
            chosen = menu.exec(self.table.viewport().mapToGlobal(position))
            if (chosen == copy and copy.isEnabled() and revision == self.revision
                    and self.copy_enabled and self.isEnabled()):
                self.copy_requested.emit(app)
        finally:
            menu.deleteLater()

    def clear(self, message="尚未读取应用列表"):
        self.revision += 1
        self.has_result = False
        self.user_id = None
        self.table.setRowCount(0)
        self.status.setText(message)

    def set_apps(self, apps):
        self.revision += 1
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(apps))
        for row, app in enumerate(apps):
            values = (app.package_name, str(app.version_code) if app.version_code is not None else "—",
                      "系统应用" if app.is_system else "用户应用", app.apk_path or "—")
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, app)
                self.table.setItem(row, column, item)
        self.table.setSortingEnabled(True)
        self.table.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.has_result = True
        self.user_id = apps[0].user_id if apps else None
        self.filter_rows()

    def filter_rows(self, *_args):
        query = self.search.text().strip().casefold()
        category = self.category.currentData()
        visible = system = 0
        count = self.table.rowCount()
        for row in range(count):
            package = self.table.item(row, 0).text()
            path = self.table.item(row, 3).text()
            is_system = self.table.item(row, 2).text() == "系统应用"
            system += int(is_system)
            matches = ((not query or query in package.casefold() or query in path.casefold())
                       and (category == "all" or (category == "system") == is_system))
            self.table.setRowHidden(row, not matches)
            visible += int(matches)
        if self.has_result:
            user = f" · Android 用户 {self.user_id}" if self.user_id is not None else ""
            self.status.setText(f"显示 {visible} / 共 {count} 个应用（系统 {system} / 用户 {count - system}）{user}")
