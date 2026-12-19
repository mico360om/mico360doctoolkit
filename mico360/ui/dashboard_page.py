"""Dashboard / home page: quick actions, favourites, recent files & activity.

Accepts file drops anywhere and routes them to a sensible tool.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from mico360 import __app_name__
from mico360.config import settings
from mico360.core.tools import IMAGES, OFFICE, PDF, SVG, TOOLS_BY_ID
from mico360.ui.icons import IconLabel, icon as make_icon, theme_color
from mico360.ui.widgets import Card, section_label, tip

QUICK_ACTIONS = ["pdf_compress", "pdf_merge", "pdf_convert", "office_to_pdf",
                 "pdf_ocr", "image_compress", "pdf_organize", "to_markdown"]

# Route a dropped file extension to a sensible default tool. The extension sets
# come straight from the tool registry so this can never drift out of sync with
# what the tools actually accept (e.g. HEIC photos route to Compress Image).
_ROUTES = [
    (PDF, "pdf_compress"),
    (OFFICE, "office_to_pdf"),
    (IMAGES, "image_compress"),
    (SVG, "svg_to_image"),
]


def route_for(paths) -> str | None:
    """The default tool for a drop. Folders are looked inside (a folder of
    photos goes to Compress Image, not Compress PDF); the most common kind of
    supported file wins. None when nothing in the drop is supported."""
    import os
    from mico360.ui.file_collector import collect_files_detailed
    files = []
    for p in paths:
        if os.path.isdir(str(p)):
            files += collect_files_detailed([p], {"*"}, limit=2000)[0]
        else:
            files.append(Path(p))
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for n, p in enumerate(files):
        ext = Path(p).suffix.lower()
        for exts, tool in _ROUTES:
            if ext in exts:
                counts[tool] = counts.get(tool, 0) + 1
                first.setdefault(tool, n)
                break
    if not counts:
        return None
    return max(counts, key=lambda t: (counts[t], -first[t]))


class Tile(QPushButton):
    """A clickable tool tile: an icon chip, the tool name, and (optionally) a
    one-line description and a chevron — a horizontal card matching the brand
    design system. ``compact`` drops the description/chevron (used for the
    Favourites row, which carries a star instead)."""

    def __init__(self, tool_id: str, parent: QWidget | None = None,
                 compact: bool = False):
        super().__init__(parent)
        tool = TOOLS_BY_ID.get(tool_id)
        self.tool_id = tool_id
        from PySide6.QtWidgets import QSizePolicy
        self.setObjectName("DashTile")
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(56 if compact else 88)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(12)

        from mico360.ui.icons import IconLabel, tool_icon_name
        icon = IconLabel(tool_icon_name(tool_id), 22, "primary")
        icon.setObjectName("DashTileIcon")
        icon.setFixedSize(40, 40)
        lay.addWidget(icon, 0, Qt.AlignTop if not compact else Qt.AlignVCenter)

        textbox = QVBoxLayout()
        textbox.setContentsMargins(0, 0, 0, 0)
        textbox.setSpacing(3)
        name = QLabel(tool.name if tool else tool_id)
        name.setObjectName("DashTileName")
        name.setWordWrap(True)
        textbox.addWidget(name)
        if not compact and tool and tool.tagline:
            desc = QLabel(tool.tagline)
            desc.setObjectName("DashTileDesc")
            desc.setWordWrap(True)
            textbox.addWidget(desc)
        textbox.addStretch(1)
        lay.addLayout(textbox, 1)

        if not compact:
            chev = QLabel("›")           # ›
            chev.setObjectName("DashChevron")
            lay.addWidget(chev, 0, Qt.AlignVCenter)

        if tool:
            self.setAccessibleName(tool.name)
            tip(self, tool.tagline)


class DashboardPage(QWidget):
    openTool = Signal(str)              # tool_id
    openToolWithFiles = Signal(str, list)
    toast = Signal(str, str)            # (message, kind)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._cols = 4                      # tiles per row; follows the width

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        outer.addWidget(scroll)

        body = QWidget()
        scroll.setWidget(body)
        self.root = QVBoxLayout(body)
        self.root.setContentsMargins(28, 22, 28, 22)
        self.root.setSpacing(16)

        # Two labels rather than inline HTML colour, so the brand accent follows
        # the active theme when the user toggles (the stylesheet re-applies).
        grow = QHBoxLayout()
        grow.setContentsMargins(0, 0, 0, 0)
        grow.setSpacing(0)
        g_lead = QLabel("Welcome to ")
        g_lead.setObjectName("DashGreeting")
        g_brand = QLabel(__app_name__)
        g_brand.setObjectName("DashGreetingBrand")
        grow.addWidget(g_lead)
        grow.addWidget(g_brand)
        grow.addStretch(1)
        greeting = QWidget()
        greeting.setLayout(grow)
        self.root.addWidget(greeting)
        sub = QLabel("Pick a quick action, drop files anywhere, or choose a tool "
                     "from the sidebar.")
        sub.setObjectName("PageSubtitle")
        self.root.addWidget(sub)

        hints = self._build_first_run_hints()
        if hints is not None:
            self.root.addWidget(hints)

        self.root.addWidget(self._quick_card())
        self._fav_card = Card()
        self.root.addWidget(self._fav_card)
        self._recent_card = Card()
        self.root.addWidget(self._recent_card)
        self._activity_card = Card()
        self.root.addWidget(self._activity_card)
        self.root.addStretch(1)

        self.refresh()

    # ------------------------------------------------------------------
    def _build_first_run_hints(self):
        """A one-time, dismissable strip of pointers shown only on first launch.
        Sets a flag when dismissed so it never appears again — no wizard, no nag."""
        if settings.first_run_hints_shown:
            return None
        card = Card(flat=True)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(IconLabel("sparkles", 18, "primary"), 0, Qt.AlignTop)
        tips = QLabel(
            "<b>New here?</b>&nbsp;&nbsp;•&nbsp; Drop files anywhere to start"
            "&nbsp;&nbsp;•&nbsp; Pin tools with the star button&nbsp;&nbsp;•&nbsp; "
            "AI suggestions live in <b>Edit Metadata</b> (set them up in "
            "Settings → AI provider)")
        tips.setObjectName("Hint")
        tips.setTextFormat(Qt.RichText)
        tips.setWordWrap(True)
        row.addWidget(tips, 1)
        btn = QPushButton("Got it")
        btn.setObjectName("Ghost")
        btn.setCursor(Qt.PointingHandCursor)
        tip(btn, "Dismiss these tips (they won't show again).")

        def _dismiss():
            settings.first_run_hints_shown = True
            card.setVisible(False)

        btn.clicked.connect(_dismiss)
        row.addWidget(btn, 0, Qt.AlignTop)
        card.add_layout(row)
        return card

    def _quick_card(self) -> Card:
        card = Card()
        card.add(section_label("Quick actions"))
        grid = QGridLayout()
        grid.setSpacing(10)
        tiles = []
        for tid in QUICK_ACTIONS:
            if tid not in TOOLS_BY_ID:
                continue
            tile = Tile(tid)
            tile.clicked.connect(lambda _=False, t=tid: self.openTool.emit(t))
            tiles.append(tile)
        self._quick_grid = (grid, tiles)
        self._place(grid, tiles)
        holder = QWidget()
        holder.setLayout(grid)
        card.add(holder)
        return card

    # Tiles per row: 4 on a wide window, fewer as it narrows, so a tile never
    # gets so thin that its name and description are cut off.
    _TILE_MIN_W = 220

    def _columns_for(self, width: int) -> int:
        return max(1, min(4, (width - 46) // self._TILE_MIN_W))

    def _place(self, grid: QGridLayout, widgets: list, cols: int | None = None) -> None:
        cols = cols or self._cols
        for w in widgets:
            grid.removeWidget(w)
        for c in range(grid.columnCount()):
            grid.setColumnStretch(c, 0)
        for i, w in enumerate(widgets):
            grid.addWidget(w, i // cols, i % cols)
        for c in range(min(cols, len(widgets))):   # equal columns, as before
            grid.setColumnStretch(c, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        cols = self._columns_for(self.width())
        if cols != self._cols:
            self._cols = cols
            self._place(*self._quick_grid)
            fav = getattr(self, "_fav_grid", None)
            if fav is not None:
                try:
                    self._place(*fav)
                except RuntimeError:          # favourites rebuilt meanwhile
                    pass

    def _fill_card(self, card: Card, title: str) -> QVBoxLayout:
        # Clear and re-add a section label; return the card's layout for content.
        while card.layout().count():
            item = card.layout().takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)   # detach now so it can't paint over new content
                w.deleteLater()
        card.add(section_label(title))
        return card.layout()

    def refresh(self) -> None:
        self._build_favorites()
        self._build_recent()
        self._build_activity()

    def _build_favorites(self) -> None:
        self._fill_card(self._fav_card, "Favourite tools")
        favs = [t for t in settings.favorite_tools if t in TOOLS_BY_ID]
        self._fav_grid = None
        if not favs:
            hint = QLabel("No favourites yet — open a tool and click the star button to pin it.")
            hint.setObjectName("Hint")
            self._fav_card.add(hint)
            return
        grid = QGridLayout()
        grid.setSpacing(10)
        rows = []
        for tid in favs:
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(2)
            tile = Tile(tid, compact=True)
            tile.clicked.connect(lambda _=False, t=tid: self.openTool.emit(t))
            h.addWidget(tile, 1)
            rows.append(row)
        self._fav_grid = (grid, rows)
        self._place(grid, rows)
        holder = QWidget()
        holder.setLayout(grid)
        self._fav_card.add(holder)

    def _build_recent(self) -> None:
        self._fill_card(self._recent_card, "Recent files")
        recents = [p for p in settings.recent_files if Path(p).exists()]
        if not recents:
            hint = QLabel("Files you create will appear here.")
            hint.setObjectName("Hint")
            self._recent_card.add(hint)
            return
        lst = QListWidget()
        lst.setObjectName("FileList")
        lst.setMaximumHeight(180)
        lst.setAccessibleName("Recent files")
        file_icon = make_icon("file", 16, theme_color("text_muted"))
        for p in recents[:10]:
            it = QListWidgetItem(file_icon, Path(p).name)
            it.setToolTip(f"{p}\nDouble-click to show this file in its folder.")
            it.setData(Qt.UserRole, p)
            lst.addItem(it)
        # itemActivated already fires on double-click (and Enter); wiring
        # itemDoubleClicked too opened two Explorer windows.
        lst.itemActivated.connect(self._open_recent)
        lst.setContextMenuPolicy(Qt.CustomContextMenu)
        lst.customContextMenuRequested.connect(
            lambda pos, w=lst: self._recent_menu(w, pos))
        self._recent_card.add(lst)
        clear = QPushButton("Clear recent")
        clear.setObjectName("Ghost")
        clear.setCursor(Qt.PointingHandCursor)
        tip(clear, "Clear the Recent files and Last activity lists. "
                   "No files are deleted.")
        clear.clicked.connect(lambda: (settings.clear_recent(), self.refresh()))
        self._recent_card.add(clear)

    def _build_activity(self) -> None:
        self._fill_card(self._activity_card, "Last activity")
        acts = settings.recent_activity
        if not acts:
            hint = QLabel("Your recent actions will be listed here.")
            hint.setObjectName("Hint")
            self._activity_card.add(hint)
            return
        for line in acts[:8]:
            lbl = QLabel(f"•  {line}")
            lbl.setObjectName("Hint")
            lbl.setWordWrap(True)
            self._activity_card.add(lbl)

    def _open_recent(self, item) -> None:
        p = item.data(Qt.UserRole)
        if not p:
            return
        from mico360.core.platform_utils import reveal
        reveal(p)

    def _recent_menu(self, lst, pos) -> None:
        from PySide6.QtWidgets import QMenu
        item = lst.itemAt(pos)
        if item is None:
            return
        path = item.data(Qt.UserRole)
        menu = QMenu(self)
        act_open = menu.addAction("Show in folder")
        tool = route_for([path]) if path else None
        act_rerun = None
        if tool and tool in TOOLS_BY_ID:
            act_rerun = menu.addAction(f"Re-run with {TOOLS_BY_ID[tool].name}")
        chosen = menu.exec(lst.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_open:
            self._open_recent(item)
        elif act_rerun is not None and chosen == act_rerun:
            self.openToolWithFiles.emit(tool, [path])

    # --- drag & drop anywhere -----------------------------------------
    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):  # noqa: N802
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.toLocalFile()]
        if not paths:
            return
        tool = route_for(paths)
        if not tool:
            self.toast.emit("None of those files can be opened by a tool here", "info")
            return
        self.openToolWithFiles.emit(tool, paths)
        event.acceptProposedAction()
