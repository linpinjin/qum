#!/usr/bin/env python3
"""Standalone TLBB2 character dashboard. Does not import or embed QUM.

The existing read-only CLI runs as an asynchronous JSON-lines child process.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.read_tlbb_character import DEFAULT_PROFILE, ROOT, ReaderError, find_adb
from scripts.tlbb_detail_widgets import DetailsTabs
from scripts.tlbb_automation_panel import AutomationPanel
from PySide6.QtCore import QProcess, QProcessEnvironment, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFileDialog, QFrame,
    QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

STYLE = """
QWidget { background: #11151f; color: #e9edf5; font-size: 13px; }
QLabel { background: transparent; }
QLabel#eyebrow { color: #c8a96c; font-size: 11px; font-weight: 600; }
QLabel#title { font-size: 26px; font-weight: 600; }
QLabel#muted { color: #8e9aaf; font-size: 12px; }
QLabel#sectionTitle { font-size: 15px; font-weight: 600; }
QFrame#sidebar { background: #171d2a; border: 1px solid #293246; border-radius: 18px; }
QFrame#card { background: #1a2130; border: 1px solid #2b3549; border-radius: 16px; }
QFrame#hero { background: #20283a; border: 1px solid #454337; border-radius: 18px; }
QLabel#portrait { background: #303345; color: #e4c98f; border: 1px solid #776342;
 border-radius: 30px; font-size: 26px; font-weight: 600; }
QLabel#roleName { font-size: 26px; font-weight: 600; }
QLabel#roleMeta { color: #c6b58f; font-size: 13px; }
QLabel#metricValue { font-size: 27px; font-weight: 600; color: #ecdeb7; }
QLabel#detailValue { color: #d5dfee; font-size: 13px; }
QLabel#statusBadge { border-radius: 13px; padding: 6px 13px; font-size: 12px;
 background: #253047; color: #a6bbd8; }
QLabel#statusBadge[kind="live"] { background: #153c36; color: #80dbc4; }
QLabel#statusBadge[kind="warning"] { background: #463921; color: #e7c785; }
QLabel#statusBadge[kind="error"] { background: #452832; color: #f1a8ae; }
QLabel#banner { background: #232c3d; border: 1px solid #35435c; border-radius: 10px;
 color: #b6c6df; padding: 10px 13px; }
QLabel#banner[kind="error"] { background: #35232b; border-color: #67404b; color: #f0b7be; }
QLabel#banner[kind="warning"] { background: #352f22; border-color: #65583b; color: #e2cca0; }
QComboBox, QLineEdit, QDoubleSpinBox { background: #101622; border: 1px solid #354159;
 border-radius: 8px; padding: 8px; selection-background-color: #426a8d; min-height: 20px; }
QComboBox:focus, QLineEdit:focus, QDoubleSpinBox:focus { border-color: #c8a96c; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox QAbstractItemView { background: #202a3b; selection-background-color: #3a4a64; }
QPushButton { background: #28344a; border: 1px solid #3b4b65; border-radius: 8px;
 padding: 9px 14px; font-weight: 500; }
QPushButton:hover { background: #344660; border-color: #6a839f; }
QPushButton:pressed { background: #1e2c40; }
QPushButton#primary { background: #d2b478; color: #1c2029; border-color: #e4c88e; font-weight: 600; }
QPushButton#primary:hover { background: #e4c78e; }
QPushButton#quiet { background: transparent; border-color: #354159; color: #abb9cf; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled, QDoubleSpinBox:disabled {
 color: #606b80; border-color: #2a3344; background: #19202e; }
QProgressBar { border: none; border-radius: 5px; background: #0e1420; min-height: 10px; max-height: 10px; }
QProgressBar::chunk { border-radius: 5px; background: #6bb5dc; }
QProgressBar#hpBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #a84c65,stop:1 #ed8c98); }
QProgressBar#mpBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #346eab,stop:1 #6ecce5); }
QScrollArea { border: none; background: transparent; }
QScrollBar:vertical { background: #171d29; width: 8px; }
QScrollBar::handle:vertical { background: #38455d; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QToolTip { color: #edf1fa; background: #263248; border: 1px solid #65748b; }
QTabWidget::pane { border: none; }
QTabBar::tab { background: #1a2130; color: #9cacbf; border: 1px solid #2b3549;
 padding: 10px 13px; margin-right: 3px; border-top-left-radius: 7px; border-top-right-radius: 7px; }
QTabBar::tab:selected { background: #2c3446; color: #e4c98f; border-bottom: 2px solid #d2b478; }
QTableWidget { background: #181f2d; alternate-background-color: #1d2737; gridline-color: #2a3549;
 border: 1px solid #303b50; border-radius: 8px; selection-background-color: #354c69; }
QHeaderView::section { background: #253148; color: #bdcce0; padding: 8px; border: none;
 border-right: 1px solid #364258; border-bottom: 1px solid #364258; }
QPlainTextEdit { background: #151c29; color: #c4d1e3; border: 1px solid #303b50;
 border-radius: 8px; padding: 10px; selection-background-color: #3a5372; }
QSplitter::handle { background: #2d3a50; height: 6px; }
"""


def label(text="", name=None):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    if name:
        item.setObjectName(name)
    return item


def panel(name="card"):
    widget = QFrame()
    widget.setObjectName(name)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(12)
    return widget, layout


def format_number(value):
    return format(value, ",") if type(value) is int else "—"


def display_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except (ValueError, AttributeError):
        return "—"


def parse_devices(text):
    return [(parts[0], parts[1]) for line in text.splitlines()
            if len(parts := line.split()) >= 2 and re.fullmatch(r"emulator-\d+", parts[0])]


def decode_snapshot(line):
    data = json.loads(line)
    if not isinstance(data, dict) or data.get("status") not in {"ok", "not_in_world", "game_not_running", "error"}:
        raise ValueError("读取器返回了未知的数据格式。")
    if data["status"] == "ok":
        c = data.get("character")
        if not isinstance(c, dict):
            raise ValueError("快照缺少角色信息。")
        for key in ("level", "profession_id", "sex_id", "hp", "max_hp", "mp", "max_mp"):
            if type(c.get(key)) is not int:
                raise ValueError("角色字段无效：" + key)
        for key in ("role_guid", "profession", "sex"):
            if not isinstance(c.get(key), str):
                raise ValueError("角色字段无效：" + key)
        if c.get("role_name") is not None and not isinstance(c["role_name"], str):
            raise ValueError("角色名格式无效。")
        if not isinstance(data.get("context", {}), dict):
            raise ValueError("上下文格式无效。")
        if not isinstance(data.get("warnings", []), list) or any(not isinstance(w, str) for w in data.get("warnings", [])):
            raise ValueError("警告格式无效。")
        details = data.get("details", {})
        if not isinstance(details, dict):
            raise ValueError("详细信息格式无效。")
        for key in ("equipment", "inventory", "map", "attributes", "skills", "currencies"):
            if key in details:
                section = details[key]
                if not isinstance(section, dict) or section.get("status") not in {"ok", "error", "unavailable"}:
                    raise ValueError("详细信息分区无效：" + key)
                rows = section.get("items", [])
                if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                    raise ValueError("详细信息条目无效：" + key)
    return data


class VitalBar(QWidget):
    def __init__(self, title, kind):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        row = QHBoxLayout()
        row.addWidget(label(title, "muted"))
        row.addStretch()
        self.value_label = label("— / —")
        row.addWidget(self.value_label)
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setObjectName(kind + "Bar")
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)

    def set_values(self, value, maximum):
        self.value_label.setText(format_number(value) + " / " + format_number(maximum))
        ratio = value / maximum if type(value) is int and type(maximum) is int and maximum > 0 else 0
        self.bar.setValue(int(max(0, min(1, ratio)) * 1000))


class CharacterWindow(QMainWindow):
    def __init__(self, adb=None, serial=None, profile=DEFAULT_PROFILE, interval=2,
                 auto_discover=True, auto_connect=False):
        super().__init__()
        self.setWindowTitle("天龙八部2 · 角色观测台")
        self.resize(1280, 860)
        self.setMinimumSize(1020, 720)
        self.reader_process = None
        self.discovery_process = None
        self.last_success = None
        self.latest_status = "disconnected"
        self.last_message_at = None
        self.is_stale = True
        self.requested_serial = serial
        self.auto_connect = auto_connect
        self.watch_mode = False
        self._closing = False
        self._stdout = b""
        self._stderr = ""
        self._got_snapshot = False
        self._build(adb, profile, interval)
        self.automation_panel = AutomationPanel(self._automation_settings)
        self.tabs.addTab(self.automation_panel, "自动操作")
        self.automation_panel.running_changed.connect(lambda active: self._set_busy(bool(self.reader_process)))
        self.setStyleSheet(STYLE)
        self.health_timer = QTimer(self)
        self.health_timer.timeout.connect(self._check_freshness)
        self.health_timer.start(1000)
        if auto_discover:
            QTimer.singleShot(0, self.discover_devices)

    def _build(self, adb, profile, interval):
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(26, 24, 26, 18)
        outer.setSpacing(20)
        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(4)
        titles.addWidget(label("TLBB2  /  CHARACTER OBSERVATORY", "eyebrow"))
        titles.addWidget(label("角色观测台", "title"))
        titles.addWidget(label("角色数据只读 · 自动操作单独开启 · 不注入、不改包", "muted"))
        header.addLayout(titles)
        header.addStretch()
        self.status_badge = label("●  未连接", "statusBadge")
        self.status_badge.setProperty("kind", "idle")
        header.addWidget(self.status_badge, alignment=Qt.AlignmentFlag.AlignTop)
        outer.addLayout(header)
        body = QHBoxLayout()
        body.setSpacing(20)
        self.sidebar, side = panel("sidebar")
        self.sidebar.setFixedWidth(260)
        side.addWidget(label("连接设置", "sectionTitle"))
        side.addWidget(label("本机 Android 模拟器", "muted"))
        self.device_combo = QComboBox()
        self.device_combo.setAccessibleName("目标模拟器")
        self.device_combo.addItem("正在查找模拟器…", None)
        side.addWidget(self.device_combo)
        self.discover_button = QPushButton("刷新设备列表")
        self.discover_button.setObjectName("quiet")
        self.discover_button.clicked.connect(self.discover_devices)
        side.addWidget(self.discover_button)
        side.addSpacing(4)
        side.addWidget(label("自动刷新间隔", "muted"))
        self.interval_spin = QDoubleSpinBox()
        self.interval_spin.setRange(0.5, 60)
        self.interval_spin.setSingleStep(0.5)
        self.interval_spin.setValue(interval)
        self.interval_spin.setSuffix(" 秒")
        self.interval_spin.setAccessibleName("自动刷新间隔")
        side.addWidget(self.interval_spin)
        hint = label("只读取当前主角。需要模拟器具备 root 权限，并进入角色场景。", "muted")
        hint.setWordWrap(True)
        side.addWidget(hint)
        self.connect_button = QPushButton("连接并开始读取")
        self.connect_button.setObjectName("primary")
        self.connect_button.clicked.connect(self.toggle_reading)
        side.addWidget(self.connect_button)
        self.refresh_button = QPushButton("立即读取一次")
        self.refresh_button.clicked.connect(self.refresh_now)
        side.addWidget(self.refresh_button)
        self.advanced_button = QPushButton("高级设置  ▸")
        self.advanced_button.setObjectName("quiet")
        self.advanced_button.setCheckable(True)
        self.advanced_button.toggled.connect(self._toggle_advanced)
        side.addWidget(self.advanced_button)
        self.advanced = QWidget()
        advanced = QVBoxLayout(self.advanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.addWidget(label("ADB 路径（留空自动检测）", "muted"))
        self.adb_edit = QLineEdit(adb or "")
        self.adb_edit.setPlaceholderText("Android SDK / platform-tools / adb")
        self.adb_edit.setAccessibleName("ADB 路径")
        advanced.addWidget(self.adb_edit)
        advanced.addWidget(label("版本布局文件", "muted"))
        self.profile_edit = QLineEdit(str(profile))
        self.profile_edit.setAccessibleName("角色版本布局文件")
        self.profile_edit.setToolTip(str(profile))
        advanced.addWidget(self.profile_edit)
        self.advanced.hide()
        side.addWidget(self.advanced)
        side.addStretch()
        side.addWidget(label("数据来源", "eyebrow"))
        source = label("本机 ADB → IL2CPP 内存\n版本与 SHA-256 校验后只读访问", "muted")
        source.setWordWrap(True)
        side.addWidget(source)
        self.version_label = label("等待版本校验", "muted")
        side.addWidget(self.version_label)
        body.addWidget(self.sidebar)
        right = QVBoxLayout()
        right.setSpacing(12)
        toolbar = QHBoxLayout()
        toolbar.addWidget(label("当前角色", "sectionTitle"))
        toolbar.addStretch()
        self.export_button = QPushButton("导出 JSON")
        self.export_button.setObjectName("quiet")
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self.export_json)
        toolbar.addWidget(self.export_button)
        right.addLayout(toolbar)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.data_panel = QWidget()
        content = QVBoxLayout(self.data_panel)
        content.setContentsMargins(0, 0, 2, 0)
        content.setSpacing(14)
        self.opacity = QGraphicsOpacityEffect(self.data_panel)
        self.opacity.setOpacity(0.65)
        self.data_panel.setGraphicsEffect(self.opacity)
        hero, hero_layout = panel("hero")
        identity = QHBoxLayout()
        self.portrait = label("侠", "portrait")
        self.portrait.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.portrait.setFixedSize(62, 62)
        identity.addWidget(self.portrait)
        name_area = QVBoxLayout()
        name_area.setSpacing(4)
        self.role_name = label("等待角色信息", "roleName")
        self.role_name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.role_meta = label("登录游戏后，连接模拟器开始读取", "roleMeta")
        name_area.addWidget(self.role_name)
        name_area.addWidget(self.role_meta)
        identity.addSpacing(8)
        identity.addLayout(name_area, 1)
        hero_layout.addLayout(identity)
        self.hp_bar = VitalBar("生命 HP", "hp")
        self.mp_bar = VitalBar("内力 MP", "mp")
        hero_layout.addWidget(self.hp_bar)
        hero_layout.addWidget(self.mp_bar)
        content.addWidget(hero)
        metric_row = QHBoxLayout()
        metric_row.setSpacing(12)
        self.metrics = {}
        for key, title, note in [("level", "角色等级", "当前主角"),
                                 ("combat_value", "战力", "客户端缓存值"),
                                 ("experience", "经验", "原始字段 · 非百分比")]:
            card, layout = panel()
            layout.addWidget(label(title, "muted"))
            value = label("—", "metricValue")
            self.metrics[key] = value
            layout.addWidget(value)
            small = label(note, "muted")
            small.setWordWrap(True)
            layout.addWidget(small)
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
            metric_row.addWidget(card)
        content.addLayout(metric_row)
        details, details_layout = panel()
        details_layout.addWidget(label("身份与世界", "sectionTitle"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(12)
        self.details = {}
        for index, (key, title) in enumerate([
            ("role_guid", "角色 GUID"), ("guild_guid", "帮会 GUID · 原始值"),
            ("real_world_id", "原始世界编号"), ("current_world_id", "当前世界编号"),
        ]):
            cell = QVBoxLayout()
            cell.setSpacing(5)
            cell.addWidget(label(title, "muted"))
            value = label("—", "detailValue")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.details[key] = value
            cell.addWidget(value)
            grid.addLayout(cell, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        details_layout.addLayout(grid)
        content.addWidget(details)
        content.addStretch()
        scroll.setWidget(self.data_panel)
        self.tabs = DetailsTabs(scroll)
        right.addWidget(self.tabs, 1)
        self.banner = label("请先选择模拟器。所有信息只在本机读取，不会向游戏服务器发起请求。", "banner")
        self.banner.setWordWrap(True)
        right.addWidget(self.banner)
        self.last_update_label = label("最后成功读取：—", "muted")
        right.addWidget(self.last_update_label)
        body.addLayout(right, 1)
        outer.addLayout(body, 1)
        footer = QHBoxLayout()
        footer.addWidget(label("角色读取为只读 / 自动操作需手动开启 · 客户端缓存非原子快照", "muted"))
        footer.addStretch()
        footer.addWidget(label("独立窗口 · 未接入 QUM", "muted"))
        outer.addLayout(footer)

    def _toggle_advanced(self, checked):
        self.advanced.setVisible(checked)
        self.advanced_button.setText("高级设置  ▾" if checked else "高级设置  ▸")

    def _badge(self, text, kind="idle"):
        self.status_badge.setText("●  " + text)
        self.status_badge.setProperty("kind", kind)
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)

    def _notice(self, text, kind="info"):
        self.banner.setText(text)
        self.banner.setProperty("kind", kind)
        self.banner.style().unpolish(self.banner)
        self.banner.style().polish(self.banner)

    def _mark_stale(self):
        self.is_stale = True
        self.opacity.setOpacity(0.58 if self.last_success else 0.65)
        self.tabs.set_stale(True)

    def _automation_settings(self):
        if self.discovery_process:
            raise ReaderError("请等待设备查询完成。")
        serial = self.device_combo.currentData()
        if not serial:
            raise ReaderError("请先选择在线模拟器。")
        profile = Path(self.profile_edit.text()).expanduser().resolve()
        if not profile.is_file():
            raise ReaderError("版本布局文件不存在。")
        return {"serial": serial, "adb": find_adb(self.adb_edit.text().strip() or None), "profile": str(profile)}

    def _set_busy(self, busy):
        automating = hasattr(self, "automation_panel") and self.automation_panel.is_running()
        for widget in (self.device_combo, self.discover_button, self.interval_spin, self.adb_edit, self.profile_edit):
            widget.setEnabled(not (busy or automating))
        self.connect_button.setText("停止读取" if busy else "连接并开始读取")
        self.refresh_button.setText("立即重新读取" if busy else "立即读取一次")

    def _environment(self):
        (ROOT / "temp").mkdir(exist_ok=True)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("TMPDIR", str(ROOT / "temp"))
        env.insert("PYTHONPYCACHEPREFIX", str(ROOT / "temp/pycache"))
        env.insert("PYTHONUNBUFFERED", "1")
        env.insert("PYTHONIOENCODING", "utf-8")
        return env

    def discover_devices(self):
        if self.reader_process or self.discovery_process:
            return
        try:
            adb = find_adb(self.adb_edit.text().strip() or None)
        except ReaderError as exc:
            self._notice(str(exc), "error")
            return
        process = QProcess(self)
        self.discovery_process = process
        self.discover_button.setEnabled(False)
        process.setProcessEnvironment(self._environment())
        process.finished.connect(lambda code, status: self._devices_finished(process, code))
        process.errorOccurred.connect(lambda error: self._devices_error(process, error))
        process.start(adb, ["-H", "127.0.0.1", "-P", "5037", "devices"])
        QTimer.singleShot(15000, lambda: self._discovery_timeout(process))

    def _discovery_timeout(self, process):
        if self.discovery_process is process:
            self._notice("查找设备超时，请检查本机 ADB 服务。", "error")
            process.kill()

    def _devices_error(self, process, error):
        if self.discovery_process is process and error == QProcess.ProcessError.FailedToStart:
            self.discovery_process = None
            self.discover_button.setEnabled(True)
            self._notice("无法启动 ADB：" + process.errorString(), "error")
            process.deleteLater()

    def _devices_finished(self, process, code):
        if self.discovery_process is not process:
            return
        self.discovery_process = None
        self.discover_button.setEnabled(True)
        text = bytes(process.readAllStandardOutput()).decode("utf-8", "replace")
        error = bytes(process.readAllStandardError()).decode("utf-8", "replace")
        process.deleteLater()
        if code:
            self._notice("设备查询失败：" + error.strip()[:300], "error")
            return
        selected = self.requested_serial or self.device_combo.currentData()
        self.device_combo.clear()
        for serial, state in parse_devices(text):
            if state == "device":
                self.device_combo.addItem(serial, serial)
        if not self.device_combo.count():
            self.device_combo.addItem("没有在线模拟器", None)
            self._notice("未发现在线模拟器，请先启动模拟器并确认 ADB 已连接。", "warning")
            return
        index = self.device_combo.findData(selected)
        if index >= 0:
            self.device_combo.setCurrentIndex(index)
        self._notice("已发现模拟器。点击「连接并开始读取」查看角色。")
        if self.auto_connect:
            self.auto_connect = False
            if self.requested_serial and index < 0:
                self._notice("指定模拟器不在线：" + self.requested_serial, "error")
            elif not self.requested_serial and self.device_combo.count() > 1:
                self._notice("发现多个模拟器，请选择目标后手动开始读取。", "warning")
            else:
                self.start_reading()

    def toggle_reading(self):
        if self.reader_process:
            self.stop_reading()
        else:
            self.start_reading()

    def refresh_now(self):
        watch = bool(self.reader_process and self.watch_mode)
        self.stop_reading(announce=False)
        self.start_reading(watch=watch)

    def start_reading(self, watch=True):
        if self.reader_process or self.discovery_process:
            return
        serial = self.device_combo.currentData()
        if not serial:
            self._notice("请先刷新设备列表并选择在线模拟器。", "warning")
            return
        try:
            adb = find_adb(self.adb_edit.text().strip() or None)
        except ReaderError as exc:
            self._notice(str(exc), "error")
            return
        profile = Path(self.profile_edit.text()).expanduser().resolve()
        if not profile.is_file():
            self._notice("版本布局文件不存在：" + str(profile), "error")
            return
        self._mark_stale()
        self._set_busy(True)
        self._badge("连接校验中", "idle")
        self._notice("正在检查 root、客户端版本和运行库。首次校验可能需要数秒。")
        self.latest_status = "connecting"
        self.version_label.setText("等待版本校验")
        self._stdout, self._stderr, self._got_snapshot = b"", "", False
        self.last_message_at = None
        self.watch_mode = watch
        process = QProcess(self)
        self.reader_process = process
        process.setProcessEnvironment(self._environment())
        process.setWorkingDirectory(str(ROOT))
        process.readyReadStandardOutput.connect(lambda: self._read_stdout(process))
        process.readyReadStandardError.connect(lambda: self._read_stderr(process))
        process.finished.connect(lambda code, status: self._reader_finished(process, code))
        process.errorOccurred.connect(lambda error: self._reader_error(process, error))
        args = ["-u", str(ROOT / "scripts/read_tlbb_character.py"), "--json", "--serial", serial,
                "--adb", adb, "--profile", str(profile)]
        if watch:
            args += ["--watch", str(self.interval_spin.value())]
        process.start(sys.executable, args)

    def _read_stderr(self, process):
        if self.reader_process is process:
            self._stderr = (self._stderr + bytes(process.readAllStandardError()).decode("utf-8", "replace"))[-8192:]

    def _read_stdout(self, process):
        if self.reader_process is not process:
            return
        self._stdout += bytes(process.readAllStandardOutput())
        if len(self._stdout) > 4 * 1024 * 1024:
            self._reader_protocol_error("读取器输出超出预期大小，已停止读取。")
            return
        while b"\n" in self._stdout:
            line, self._stdout = self._stdout.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                snapshot = decode_snapshot(line)
                self.accept_snapshot(snapshot)
                self._got_snapshot = True
            except (ValueError, TypeError, KeyError) as exc:
                self._reader_protocol_error("无法解析角色快照：" + str(exc))
                return

    def _reader_protocol_error(self, message):
        self.stop_reading(announce=False)
        self.latest_status = "error"
        self._badge("数据异常", "error")
        self._notice(message, "error")

    def accept_snapshot(self, snapshot):
        self.last_message_at = time.monotonic()
        self.latest_status = snapshot["status"]
        if snapshot["status"] != "ok":
            self._mark_stale()
            self._badge("数据已过期" if self.last_success else "等待角色", "warning" if snapshot["status"] != "error" else "error")
            message = snapshot.get("message", "暂时无法读取角色。")
            if self.last_success:
                message += " 当前显示最后一次成功快照，不是实时信息。"
            self._notice(message, "error" if snapshot["status"] == "error" else "warning")
            return
        self.last_success = snapshot
        self.is_stale = snapshot.get("context", {}).get("client_online_flag") is False
        self.opacity.setOpacity(0.58 if self.is_stale else 1)
        c = snapshot["character"]
        self.role_name.setText(c.get("role_name") or "未命名角色")
        scene_name = snapshot.get("details", {}).get("map", {}).get("name")
        self.role_meta.setText("%s  ·  %s  ·  等级 %s%s" % (c["profession"], c["sex"], c["level"], "  ·  " + scene_name if scene_name else ""))
        self.portrait.setText((c["profession"] or "侠")[0])
        self.hp_bar.set_values(c["hp"], c["max_hp"])
        self.mp_bar.set_values(c["mp"], c["max_mp"])
        for key, widget in self.metrics.items():
            widget.setText(format_number(c.get(key)))
        for key, widget in self.details.items():
            widget.setText(str(c[key]) if key in c and c[key] is not None else "—")
        self.version_label.setText("已校验版本  " + snapshot.get("version", "—"))
        self.last_update_label.setText("最后成功读取：%s  ·  %s  ·  PID %s" % (
            display_time(snapshot.get("timestamp")), snapshot.get("serial", "—"), snapshot.get("pid", "—")))
        self.tabs.update_snapshot(snapshot)
        self.tabs.set_stale(self.is_stale)
        self.export_button.setEnabled(True)
        warnings = snapshot.get("warnings", [])
        if self.is_stale:
            self._badge("离线缓存", "warning")
        else:
            self._badge("部分数据" if warnings else "读取正常", "warning" if warnings else "live")
        self._notice("；".join(warnings) if warnings else "只读采样正常。角色数值来自客户端缓存，战斗与升级期间可能存在相邻时刻的差异。",
                     "warning" if warnings else "info")

    def _reader_error(self, process, error):
        if self.reader_process is process and error == QProcess.ProcessError.FailedToStart:
            self._reader_protocol_error("无法启动读取器：" + process.errorString())

    def _reader_finished(self, process, code):
        if self.reader_process is not process:
            return
        self._read_stdout(process)
        if self.reader_process is not process:
            return
        self._read_stderr(process)
        self.reader_process = None
        self._set_busy(False)
        process.deleteLater()
        self._mark_stale()
        if code or not self._got_snapshot or self.watch_mode:
            self.latest_status = "error"
            self._badge("连接已中断", "error")
            message = self._stderr.strip() or "读取器已退出，请检查模拟器连接、root 权限与游戏版本。"
            if self.last_success:
                message += " 当前保留的是历史快照。"
            self._notice(message[:1000], "error")
        elif self.latest_status == "ok":
            self._badge("单次快照", "idle")
            self._notice("单次读取完成，当前显示已保存的快照。点击「连接并开始读取」启用自动刷新。")

    def stop_reading(self, announce=True):
        process = self.reader_process
        self.reader_process = None  # Ignore all late signals from this session.
        if process:
            process.kill()
            process.waitForFinished(1000)
            process.deleteLater()
        self._set_busy(False)
        self._mark_stale()
        if announce:
            self.latest_status = "disconnected"
            self._badge("已停止", "idle")
            self._notice("已停止读取，保留最后一次快照。游戏和模拟器继续运行。")

    def _check_freshness(self):
        if self.reader_process and self.last_message_at is not None:
            if time.monotonic() - self.last_message_at > max(15, self.interval_spin.value() * 4 + 10):
                self.latest_status = "stale"
                self._mark_stale()
                self._badge("等待新数据", "warning")
                self._notice("较长时间未收到新快照，当前数值已标记为过期。读取器可能正在等待 ADB 或校验新进程。", "warning")

    def export_payload(self):
        if not self.last_success:
            return None
        result = dict(self.last_success)
        result["viewer"] = {"is_stale": self.is_stale, "latest_status": self.latest_status,
                            "automatic_refresh": bool(self.reader_process and self.watch_mode)}
        return result

    def export_json(self):
        payload = self.export_payload()
        if payload is None:
            return
        initial = ROOT / "results/tlbb2-23.1.0/character.json"
        filename, _ = QFileDialog.getSaveFileName(self, "导出角色快照", str(initial), "JSON 文件 (*.json)")
        if not filename:
            return
        try:
            Path(filename).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self.statusBar().showMessage("角色快照已导出；请妥善保存角色 GUID 等个人数据。", 6000)

    def closeEvent(self, event):
        self._closing = True
        self.health_timer.stop()
        self.automation_panel.stop()
        self.stop_reading(announce=False)
        if self.discovery_process:
            process, self.discovery_process = self.discovery_process, None
            process.kill()
            process.waitForFinished(1000)
            process.deleteLater()
        event.accept()


def main(argv=None):
    parser = argparse.ArgumentParser(description="天龙八部2独立角色信息 GUI，不接入 QUM。")
    parser.add_argument("--adb")
    parser.add_argument("--serial")
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--connect", action="store_true", help="发现目标模拟器后自动开始只读采样")
    args = parser.parse_args(argv)
    if not 0.5 <= args.interval <= 60:
        parser.error("--interval 必须在 0.5 到 60 秒之间")
    (ROOT / "temp").mkdir(exist_ok=True)
    os.environ["TMPDIR"] = str(ROOT / "temp")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("TLBB2 Character Observatory")
    app.setFont(QFont("PingFang SC", 12))
    icon = QPixmap(64, 64)
    icon.fill(QColor("#20283a"))
    painter = QPainter(icon)
    painter.setPen(QColor("#e4c98f"))
    painter.setFont(QFont("PingFang SC", 28))
    painter.drawText(icon.rect(), Qt.AlignmentFlag.AlignCenter, "侠")
    painter.end()
    from PySide6.QtGui import QIcon
    app.setWindowIcon(QIcon(icon))
    window = CharacterWindow(args.adb, args.serial, args.profile, args.interval,
                             auto_connect=args.connect)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
