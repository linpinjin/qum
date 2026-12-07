"""Tabbed detailed views for the independent character observer."""
import json
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QGraphicsOpacityEffect, QHeaderView, QLabel, QLineEdit,
    QPlainTextEdit, QSplitter, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

COLOR_NAMES = {"WHITE": "白", "LIGHT_GREEN": "浅绿", "DARK_GREEN": "深绿", "LIGHT_BLUE": "浅蓝",
               "DARK_BLUE": "深蓝", "LIGHT_PURPLE": "浅紫", "DARK_PURPLE": "深紫",
               "LIGHT_GOLD": "浅金", "GOLDEN": "金", "ORANGE": "橙", "RED": "红"}
COLORS = {1: "#cbd4e6", 2: "#9ad7b1", 3: "#64c290", 4: "#9ad9f0", 5: "#72aff0",
          6: "#c4adef", 7: "#ae8be9", 8: "#e5d4a2", 9: "#efcd7f", 10: "#efaf7c", 11: "#ee9ca5"}


def identity(row):
    for key in ("guid", "skill_ex_id", "id", "slot_index", "field"):
        if key in row:
            return key, str(row[key])
    return None


def cell_value(value, key):
    if value is None:
        return "—"
    if type(value) is bool:
        return "是" if value else "否"
    if key == "color":
        return COLOR_NAMES.get(value, value)
    return value if isinstance(value, (str, int, float)) else json.dumps(value, ensure_ascii=False)


def row_description(row):
    if "data_id" not in row:
        return json.dumps(row, ensure_ascii=False, indent=2)
    lines = ["%s · %s" % (row.get("slot", ""), row.get("name", "")),
             "物品 ID：%s    GUID：%s" % (row["data_id"], row.get("guid", "—")),
             "数量：%s    绑定：%s    星级：%s" % (row.get("count", "—"), "是" if row.get("bound") else "否", row.get("star_level", "—")),
             "精炼等级：%s    升阶字段：%s    制作者：%s" % (row.get("refine_level", "—"), row.get("upgrade_level", "—"), row.get("maker") or "—")]
    for key, title in [("base_attributes", "基础属性"), ("additional_attributes", "附加属性"), ("random_attributes", "随机属性")]:
        values = row.get(key, [])
        lines.append(title + "：" + ("；".join("%s = %s" % (v["name"], v["value"]) for v in values) if values else "无缓存词条"))
    lines += ["", "完整原始字段（未解释字段不推断用途）：", json.dumps(row, ensure_ascii=False, indent=2)]
    return "\n".join(lines)


class DetailTable(QWidget):
    def __init__(self, columns):
        super().__init__()
        self.columns = columns
        self.rows = []
        self.search_texts = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 0)
        self.summary = QLabel("等待读取详细信息")
        self.summary.setObjectName("muted")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.summary)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索名称、部位、ID 或原始字段…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.apply_filter)
        layout.addWidget(self.search)
        split = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, len(columns))
        self.table.setHorizontalHeaderLabels([title for _, title in columns])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        for index, (key, _) in enumerate(columns):
            if key == "name":
                self.table.horizontalHeader().setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
                self.table.setColumnWidth(index, 190)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.setSortingEnabled(True)
        self.table.setMinimumHeight(150)
        split.addWidget(self.table)
        self.description = QPlainTextEdit()
        self.description.setReadOnly(True)
        self.description.setPlaceholderText("选择一行，查看完整属性和原始字段。")
        self.description.setMinimumHeight(100)
        split.addWidget(self.description)
        split.setSizes([370, 170])
        layout.addWidget(split, 1)
        self.opacity = QGraphicsOpacityEffect(self.table)
        self.table.setGraphicsEffect(self.opacity)
        self.opacity.setOpacity(0.65)

    def selected_row(self):
        item = self.table.item(self.table.currentRow(), 0)
        if item is None:
            return None
        index = item.data(Qt.ItemDataRole.UserRole)
        return self.rows[index] if type(index) is int and 0 <= index < len(self.rows) else None

    def set_rows(self, rows, message):
        previous = identity(self.selected_row() or {})
        self.rows = list(rows)
        self.search_texts = [json.dumps(r, ensure_ascii=False).casefold() for r in self.rows]
        self.summary.setText(message)
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        self.table.clearContents()
        self.table.setRowCount(len(self.rows))
        for i, row in enumerate(self.rows):
            for col, (key, _) in enumerate(self.columns):
                item = QTableWidgetItem()
                item.setData(Qt.ItemDataRole.DisplayRole, cell_value(row.get(key), key))
                item.setData(Qt.ItemDataRole.UserRole, i)
                if key == "name" and row.get("color_id") in COLORS:
                    item.setForeground(QColor(COLORS[row["color_id"]]))
                self.table.setItem(i, col, item)
        self.table.setSortingEnabled(True)
        self.table.blockSignals(False)
        self.apply_filter()
        self.description.clear()
        preferred = None
        first = None
        for row in range(self.table.rowCount()):
            if not self.table.isRowHidden(row):
                if first is None:
                    first = row
                index = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
                if previous is not None and identity(self.rows[index]) == previous:
                    preferred = row
        selected = preferred if preferred is not None else first
        if selected is not None:
            self.table.selectRow(selected)
            self._selection_changed()

    def apply_filter(self):
        needle = self.search.text().casefold()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                index = item.data(Qt.ItemDataRole.UserRole)
                self.table.setRowHidden(row, needle not in self.search_texts[index])

    def _selection_changed(self):
        row = self.selected_row()
        self.description.setPlainText(row_description(row) if row else "")


class DetailsTabs(QTabWidget):
    def __init__(self, overview):
        super().__init__()
        self.setDocumentMode(True)
        self.tabBar().setDrawBase(False)
        self.setUsesScrollButtons(True)
        self.addTab(overview, "概览")
        self.pages = {}
        self.indices = {}
        item_columns = [("slot", "部位/格子"), ("name", "名称"), ("required_level", "需求等级"),
                        ("color", "颜色"), ("star_level", "星级"), ("refine_level", "精炼"), ("bound", "绑定"), ("data_id", "物品 ID")]
        definitions = [
            ("equipment", "装备", item_columns),
            ("inventory", "背包", [("slot", "格子"), ("name", "名称"), ("count", "数量"), ("color", "颜色"), ("bound", "绑定"), ("data_id", "物品 ID")]),
            ("map", "地图 / 状态", [("field", "字段"), ("value", "值")]),
            ("attributes", "属性", [("id", "属性 ID"), ("name", "名称"), ("symbol", "枚举名"), ("value", "原始值")]),
            ("skills", "技能", [("name", "技能"), ("level", "等级"), ("real_level", "实际等级"), ("unlocked", "已解锁"), ("active", "已激活"), ("base_id", "基础 ID"), ("skill_ex_id", "扩展 ID")]),
            ("currencies", "货币", [("name", "名称"), ("value", "原始余额"), ("symbol", "枚举名"), ("id", "ID")]),
        ]
        self.titles = {}
        for key, title, columns in definitions:
            page = DetailTable(columns)
            self.pages[key] = page
            self.titles[key] = title
            self.indices[key] = self.addTab(page, title)
        self.raw = QPlainTextEdit()
        self.raw.setReadOnly(True)
        self.raw.setPlaceholderText("等待角色快照")
        self.raw_index = self.addTab(self.raw, "原始 JSON")
        self.snapshot = None
        self.currentChanged.connect(self.update_raw)

    def set_stale(self, stale):
        for page in self.pages.values():
            page.opacity.setOpacity(0.58 if stale else 1)

    def update_raw(self, index=None):
        if self.currentIndex() == self.raw_index and self.snapshot:
            self.raw.setPlainText(json.dumps(self.snapshot, ensure_ascii=False, indent=2))

    def update_snapshot(self, snapshot):
        self.snapshot = snapshot
        details = snapshot.get("details", {})
        for key, page in self.pages.items():
            section = details.get(key, {})
            if section.get("status") != "ok":
                page.set_rows([], "暂不可用：" + section.get("message", "读取器尚未提供这一部分数据。"))
                self.setTabText(self.indices[key], self.titles[key])
                continue
            rows = section.get("items", [])
            if key == "map":
                rows = self.map_rows(snapshot, section)
                message = "地图名称来自本地配置表；最近同步坐标不是实时 Transform 坐标。"
            elif key == "equipment":
                message = "已穿戴 %s / %s 个槽位。选择装备查看词条、GUID、精炼与原始参数。" % (section.get("occupied", 0), section.get("capacity", "—"))
            elif key == "inventory":
                message = "已占用 %s / %s 个格子；显示有物品的格子，不包含未读取的仓库。" % (section.get("occupied", len(rows)), section.get("capacity", "—"))
            elif key == "attributes":
                message = "共 %d 项属性缓存，含零值。原始整数尚未推断百分比或最终加成公式。" % len(rows)
            elif key == "skills":
                message = "共 %d 个有效技能条目；名称来自 SkillXmlBase，冷却层数等原始字段在下方。" % len(rows)
            else:
                message = "64 位余额以十进制字符串保留；货币含义以枚举名为准。"
            page.set_rows(rows, message)
            suffix = (" %s/%s" % (section.get("occupied", 0), section.get("capacity", "—"))) if key == "equipment" else (" %d" % len(rows) if key != "map" else "")
            self.setTabText(self.indices[key], self.titles[key] + suffix)
        self.update_raw()

    @staticmethod
    def map_rows(snapshot, scene):
        role = snapshot["character"]
        config = scene.get("scene_config", {})
        position = scene.get("last_sync_position")
        values = [
            ("当前地图（配置名）", scene.get("name") or "名称未解析"), ("场景 ID", scene.get("scene_id")),
            ("分线（原始值）", scene.get("channel")), ("场景服务器 ID", scene.get("scene_server_id")),
            ("最近同步坐标 X / Y / Z（缓存）", " / ".join("%.3f" % v for v in position) if position else None),
            ("实时 Transform 坐标", "尚未解析，不能用同步缓存冒充实时位置"),
            ("当前区域 / 小地图标题", "尚未解析"),
            ("地图配置长 / 宽", "%s / %s" % (config.get("Length", "—"), config.get("Width", "—"))),
            ("地图推荐等级", config.get("RecommendLevel")), ("地图类型（原始）", config.get("Type")),
            ("世界名缓存", role.get("original_world_name")),
            ("原始世界编号", role.get("real_world_id")), ("当前世界编号", role.get("current_world_id")),
            ("死亡标志", role.get("is_dead")), ("战斗标志", role.get("in_combat")),
            ("移动速度缓存", role.get("move_speed")), ("PK 状态 / PK 值（原始）", "%s / %s" % (role.get("pk_state", "—"), role.get("pk_value", "—"))),
            ("称号内容缓存", role.get("title")), ("帮会简称缓存", role.get("guild_short_name")),
            ("帮会贡献", role.get("guild_contribution")), ("角色创建时间（原始）", role.get("role_create_time")),
        ]
        return [{"field": key, "value": value, "source_notes": scene.get("notes", [])} for key, value in values]
