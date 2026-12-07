"""Opt-in automation controls; separate from the read-only data tabs."""
import json
from pathlib import Path
import sys

from PySide6.QtCore import QProcess, QProcessEnvironment, Signal
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QSpinBox, QVBoxLayout, QWidget,
)
from scripts.read_tlbb_character import ROOT, ReaderError


class AutomationPanel(QWidget):
    running_changed = Signal(bool)

    def __init__(self, settings_provider):
        super().__init__()
        self.settings_provider = settings_provider
        self.process = None
        self.buffer = b""
        self.stderr = ""
        self.last_kind = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 14, 0, 0)
        intro = QLabel("自动操作会实际点击游戏界面，不属于只读功能。默认关闭；不要同时手动操控游戏。\n智能升级直接读取游戏只读内存控件与坐标（无需截屏），敏感消费弹窗自动暂停。")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItem("智能驱动升级（纯内存，含引导/养成）", "smart-level")
        self.mode.addItem("跟随主线升级（含剧情跳过，保守模式）", "level")
        self.mode.addItem("仅自动跳过剧情", "story")
        form.addRow("模式", self.mode)
        self.target = QSpinBox()
        self.target.setRange(1, 10000)
        self.target.setValue(25)
        form.addRow("目标等级", self.target)
        self.minutes = QSpinBox()
        self.minutes.setRange(1, 60)
        self.minutes.setValue(10)
        self.minutes.setSuffix(" 分钟")
        form.addRow("最长运行", self.minutes)
        self.mode.currentIndexChanged.connect(lambda: self.target.setEnabled(self.mode.currentData() in ("smart-level", "level")))
        layout.addLayout(form)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("开启自动操作…")
        self.start_button.setObjectName("primary")
        self.stop_button = QPushButton("停止自动操作")
        self.stop_button.setEnabled(False)
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        layout.addLayout(buttons)
        self.status = QLabel("未开启。角色信息读取不受影响。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(200)
        self.log.setPlaceholderText("检测、点击和暂停原因将在这里显示。")
        layout.addWidget(self.log, 1)
        note = QLabel("不会点击充值、购买、付费复活或材料消耗确认。没有完整实现所有任务；不认识的界面不会盲点。\n剧情跳过不可撤销。无需改包或注入；要求已校验客户端、root 读取权限及 macOS Vision OCR 工具。")
        note.setWordWrap(True)
        layout.addWidget(note)

    def is_running(self):
        return self.process is not None

    def _busy(self, busy):
        self.start_button.setEnabled(not busy)
        self.stop_button.setEnabled(busy)
        self.mode.setEnabled(not busy)
        self.minutes.setEnabled(not busy)
        self.target.setEnabled(not busy and self.mode.currentData() in ("smart-level", "level"))
        self.running_changed.emit(busy)

    def start(self):
        if self.process:
            return
        try:
            settings = self.settings_provider()
        except ReaderError as exc:
            self.status.setText(str(exc))
            return
        mode = self.mode.currentData()
        if mode != "smart-level":
            ocr = ROOT / "tools/apple-vision-ocr/vision-ocr"
            if not ocr.is_file():
                self.status.setText("缺少 OCR 工具，请按 docs/tlbb2-automation.md 构建。")
                return
        prompt_text = (
            "将通过只读进程内存感知界面控件并自动点击推动升级（无需截屏）。\n遇到元宝消费、充值或异常弹窗会自动暂停。\n是否开启？"
            if mode == "smart-level"
            else "将自动点击主线任务/剧情跳过按钮。\n剧情跳过不可撤销；请勿同时手动操作。\n遇到消费、心境突破或材料门槛会暂停，不能保证完成所有任务。\n是否开启？"
        )
        answer = QMessageBox.question(self, "开启自动操作", prompt_text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        process = QProcess(self)
        self.process = process
        self.buffer, self.stderr, self.last_kind = b"", "", None
        env = QProcessEnvironment.systemEnvironment()
        env.insert("TMPDIR", str(ROOT / "temp"))
        env.insert("PYTHONPYCACHEPREFIX", str(ROOT / "temp/pycache"))
        env.insert("PYTHONIOENCODING", "utf-8")
        process.setProcessEnvironment(env)
        process.setWorkingDirectory(str(ROOT))
        if mode == "smart-level":
            args = ["-u", str(ROOT / "scripts/tlbb_leveling.py"),
                    "--serial", settings["serial"], "--adb", settings["adb"], "--profile", settings["profile"],
                    "--target-level", str(self.target.value()), "--max-seconds", str(self.minutes.value() * 60), "--apply"]
        else:
            args = ["-u", str(ROOT / "scripts/auto_tlbb.py"), "--mode", mode,
                    "--serial", settings["serial"], "--adb", settings["adb"], "--profile", settings["profile"],
                    "--max-seconds", str(self.minutes.value() * 60), "--apply"]
            if mode == "level":
                args += ["--target-level", str(self.target.value())]
        process.readyReadStandardOutput.connect(lambda: self._read(process))
        process.readyReadStandardError.connect(lambda: self._read_error(process))
        process.finished.connect(lambda code, status: self._finished(process, code))
        process.errorOccurred.connect(lambda error: self._start_error(process, error))
        self.status.setText("正在校验客户端与自动化条件…")
        self._busy(True)
        process.start(sys.executable, args)

    def _read_error(self, process):
        if self.process is process:
            self.stderr = (self.stderr + bytes(process.readAllStandardError()).decode("utf-8", "replace"))[-8192:]

    def _read(self, process):
        if self.process is not process:
            return
        self.buffer += bytes(process.readAllStandardOutput())
        if len(self.buffer) > 262144:
            self.stop()
            self.status.setText("自动化输出异常，已停止。")
            return
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            try:
                event = json.loads(line)
                message = str(event["message"])
                self.last_kind = event["kind"]
                if event.get("level") is not None:
                    message += "（当前 %s 级）" % event["level"]
                self.status.setText(message)
                self.log.appendPlainText(str(event.get("timestamp", "")) + "  " + message)
            except (ValueError, KeyError, TypeError):
                self.stop()
                self.status.setText("自动化返回无效数据，已停止。")
                return

    def _start_error(self, process, error):
        if self.process is process and error == QProcess.ProcessError.FailedToStart:
            self.stop()
            self.status.setText("自动化进程无法启动。")

    def _finished(self, process, code):
        if self.process is not process:
            return
        self._read(process)
        if self.process is not process:
            return
        self._read_error(process)
        self.process = None
        self._busy(False)
        process.deleteLater()
        if self.last_kind not in {"completed", "paused", "stopped", "error"}:
            self.status.setText(self.stderr.strip()[:500] or "自动化进程已退出（%s）。" % code)

    def stop(self):
        process, self.process = self.process, None
        if process:
            process.terminate()
            if not process.waitForFinished(1500):
                process.kill()
                process.waitForFinished(500)
            process.deleteLater()
        self._busy(False)
        self.status.setText("自动操作已停止；已提交给系统的单次点击无法撤回。")
