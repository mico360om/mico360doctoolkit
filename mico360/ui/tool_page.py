"""A self-contained, responsive page for a single tool.

Layout: header (icon + title + status chip) → a ResponsiveRow of the input
panel and the options panel (side-by-side on wide windows, stacked when narrow)
→ an activity log. The processing wiring is unchanged from the engine.

The input panel is a proper QUEUE: a compact drop band on top and a large file
list below, with a toolbar (Add files / Remove selected / Remove finished /
Clear all) and a right-click menu per row. Each row is an independent QueueItem
(by id, not path) so the same file can appear more than once (Duplicate), and
results are mapped back by submission index — robust to duplicates and to
reordering mid-run.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from mico360.config import settings
from mico360.core import isolate
from mico360.core.engine import BatchController, UnitResult
from mico360.core.preview import render as render_preview
from mico360.core.tools import AGGREGATE, Tool
from mico360.core.util import human_size, terminate_child_processes
from mico360.logging_setup import get_logger
from mico360.theme import palette
from mico360.ui.file_collector import MAX_FILES, collect_entries
from mico360.ui.options_widget import OptionsWidget
from mico360.ui.widgets import (
    ROLE_NAME, ROLE_STATE, ROLE_SUB, Card, Chip, DropArea, FileListWidget,
    PathField, QueueRowDelegate, ResponsiveRow, section_label, tip)

log = get_logger("mico360.ui")

_row_ids = itertools.count(1)


_EXT_ALIASES = {".jpeg": ".jpg", ".tiff": ".tif", ".heif": ".heic"}


def drop_prompt(accept: set) -> tuple[str, str]:
    """(prompt, formats) for a tool's drop band — e.g. ("Drag & drop PDFs or
    images here", "PDF · JPG · PNG · TIFF · …")."""
    from mico360.core.tools import IMAGES, OFFICE, PDF, SVG
    acc = {e.lower() for e in accept}
    if "*" in acc:
        return "Drag & drop any files here", "Any file type — or a whole folder"
    kinds = []
    if acc & PDF:
        kinds.append("PDFs")
    if acc & IMAGES:
        kinds.append("images")
    if acc & SVG:
        kinds.append("SVG files")
    if acc & OFFICE:
        kinds.append("Office documents")
    if not kinds:
        kinds.append("files")
    what = kinds[0] if len(kinds) == 1 else ", ".join(kinds[:-1]) + " or " + kinds[-1]
    order = [".pdf", ".jpg", ".png", ".tif", ".webp", ".bmp", ".heic", ".svg"]
    exts = sorted({_EXT_ALIASES.get(e, e) for e in acc},
                  key=lambda e: (order.index(e) if e in order else len(order), e))
    labels = [("TIFF" if e == ".tif" else e.lstrip(".").upper()) for e in exts]
    # A single format adds nothing ("PDFs" / "PDF"): only list several.
    return f"Drag & drop {what} here", (" · ".join(labels) if len(labels) > 1 else "")


def _safe_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return -1


@dataclass
class QueueItem:
    """One row in the queue. Identified by ``id`` (not path) so the same file
    can be queued more than once with independent status."""
    path: Path
    id: int = field(default_factory=lambda: next(_row_ids))
    state: str = "pending"          # pending | running | done | failed
    msg: str = ""
    outputs: list = field(default_factory=list)
    size: int = -1                  # cached at add time — never stat() per repaint
    # De-duplication identity (the resolved path), cached so an import doesn't
    # re-resolve every queued file: that made re-adding a large folder O(queue)
    # filesystem calls (~5 s for 5,000 files). Filled in lazily when missing.
    key: object = field(default=None, repr=False, compare=False)


class _StatusProxy:
    """A dict-like view over a QueueItem's status. Lets path-keyed callers do
    ``st["state"]`` / ``st.update(state=...)`` against the item model."""
    __slots__ = ("_it",)

    def __init__(self, item: QueueItem):
        self._it = item

    def __getitem__(self, key):
        return getattr(self._it, key)

    def __setitem__(self, key, value):
        setattr(self._it, key, value)

    def get(self, key, default=None):
        return getattr(self._it, key, default)

    def update(self, *args, **kw):
        for key, value in dict(*args, **kw).items():
            setattr(self._it, key, value)


class ToolPage(QWidget):
    _scans = 0                    # folder imports still being read in the background
    _scan_cancels: tuple = ()     # their cancel flags (threading.Event)
    activity = Signal(str)        # forwards notable lines to the global activity log
    toast = Signal(str, str)      # (message, kind) for a transient notification
    toastAction = Signal(str, str, str, object)  # (message, kind, action, callback)
    runStatus = Signal(str)       # running summary for the window title ("" = idle)
    openSettings = Signal()       # "take me to Settings" (e.g. to configure AI)

    def __init__(self, tool: Tool, parent: QWidget | None = None):
        super().__init__(parent)
        self.tool = tool
        self.items: list[QueueItem] = []
        self._run_t0 = None
        self._run_total = 0
        self._run_items: list[QueueItem] = []   # snapshot submitted to a run
        self.controller: BatchController | None = None
        self._last_outputs: list[Path] = []
        self._thumb_cache: dict = {}            # (path, mtime) -> QPixmap | None
        self._preview_loading = None            # key of a big file's preview on its way
        self._preview_stop = None               # …and the Event that gives it up
        self._build_ui()

    # -----------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 22)
        root.setSpacing(16)

        root.addLayout(self._build_header())

        # The options column is clamped to a stable width range so the split is
        # identical on every tool (no per-selection width jump) and the form
        # never sprawls on very wide windows; the files column takes the rest.
        self.body = ResponsiveRow(self._build_files_card(),
                                  self._build_options_card(),
                                  threshold=820, stretch=(3, 2),
                                  secondary_width=(320, 460))
        root.addWidget(self.body, 1)

        # Activity log (this run)
        log_card = Card()
        head = QHBoxLayout()
        head.addWidget(section_label("Activity"))
        head.addStretch(1)
        log_card.add_layout(head)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("Log")
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(80)
        self.log_view.setMaximumHeight(132)
        self.log_view.setAccessibleName("Run activity")
        tip(self.log_view, "Messages from the current run on this page. "
                           "The full history is on the Activity page.")
        log_card.add(self.log_view)
        root.addWidget(log_card)
        self._set_tab_order()

    def _set_tab_order(self) -> None:
        """A predictable keyboard path: drop zone → queue → queue toolbar →
        output → the run buttons. The drop zone is first so Tab reaches it early
        and Enter/Space there opens Browse."""
        chain = [self.drop, self.file_list, self.btn_add, self.btn_remove_sel,
                 self.btn_remove_fin, self.btn_clear, self.out_edit,
                 self.chk_same, self.chk_overwrite, self.btn_start,
                 self.btn_retry_failed, self.btn_open, self.btn_cancel]
        for a, b in zip(chain, chain[1:]):
            if a is not None and b is not None:
                self.setTabOrder(a, b)

    def _build_header(self) -> QHBoxLayout:
        header = QHBoxLayout()
        header.setSpacing(12)
        from mico360.ui.icons import IconButton, IconLabel, tool_icon_name
        icon = IconLabel(tool_icon_name(self.tool.id), 30, "primary")
        icon.setObjectName("ToolIcon")
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        t = QLabel(self.tool.name)
        t.setObjectName("PageTitle")
        sub = QLabel(self.tool.tagline)
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        title_box.addWidget(t)
        title_box.addWidget(sub)
        header.addWidget(icon, 0, Qt.AlignTop)
        header.addLayout(title_box, 1)
        # Favourite (pin) toggle: outline star → filled brand-red star when pinned.
        self.btn_fav = IconButton("star", 20, "text_faint")
        self.btn_fav.setObjectName("FavStar")
        self.btn_fav.setCursor(Qt.PointingHandCursor)
        self.btn_fav.setFixedSize(34, 32)
        self.btn_fav.setAccessibleName("Favourite")
        self.btn_fav.clicked.connect(self._toggle_favorite)
        self._sync_fav()
        header.addWidget(self.btn_fav, 0, Qt.AlignTop)
        self.header_chip = Chip("Ready", "ready")
        header.addWidget(self.header_chip, 0, Qt.AlignTop)
        return header

    def _sync_fav(self) -> None:
        on = self.tool.id in settings.favorite_tools
        self.btn_fav.set_icon(name="star-filled" if on else "star",
                              role="primary" if on else "text_faint")
        self.btn_fav.setProperty("pinned", "true" if on else "false")
        self.btn_fav.style().unpolish(self.btn_fav)
        self.btn_fav.style().polish(self.btn_fav)
        tip(self.btn_fav, "Unpin this tool from your favourites." if on
            else "Pin this tool to your favourites — it appears on the Home page.")
        self.btn_fav.setAccessibleName("Favourite: pinned" if on else "Favourite: not pinned")
        self.btn_fav.setAccessibleDescription(
            "Press to unpin from favourites." if on else "Press to pin to favourites.")

    def _toggle_favorite(self) -> None:
        settings.toggle_favorite(self.tool.id)
        self._sync_fav()

    def _build_files_card(self) -> Card:
        card = Card()
        head = QHBoxLayout()
        head.addWidget(section_label("Queue"))
        head.addStretch(1)
        self.count_lbl = QLabel("0 files")
        self.count_lbl.setObjectName("Hint")
        self.count_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        head.addWidget(self.count_lbl)
        card.add_layout(head)

        # Compact drop band — small, so the queue gets the vertical space.
        self.drop = DropArea(compact=True)
        self.drop.set_prompt(*drop_prompt(self.tool.accept))
        self.drop.pathsAdded.connect(self.import_paths)
        self.drop.browseFiles.connect(self._browse_files)
        self.drop.browseFolder.connect(self._browse_folder)
        card.add(self.drop)

        # The queue list — the star of the panel; it takes all the spare height.
        self.file_list = FileListWidget(
            "No files in the queue yet.\n\n"
            "Click here to browse, drag files onto the band above,\n"
            "or paste copied files with Ctrl+V.")
        self.file_list.emptyClicked.connect(self._browse_files)
        self.file_list.setObjectName("FileList")
        self.file_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.file_list.setMinimumHeight(220)
        self.file_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # A custom delegate gives a clean two-line "name + status" row that
        # middle-elides long names (keeping the extension) and never stat()s
        # during a repaint — so resizing while a batch runs stays smooth.
        self._row_delegate = QueueRowDelegate(lambda: palette(settings.theme),
                                              self.file_list)
        self.file_list.setItemDelegate(self._row_delegate)
        self.file_list.setUniformItemSizes(True)
        self.file_list.setMouseTracking(True)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.itemDoubleClicked.connect(self._open_item_output)
        # Drag-to-reorder is always available now (a queue is inherently ordered);
        # self.items is re-synced from the view after any move.
        self.file_list.setDragDropMode(QAbstractItemView.InternalMove)
        self.file_list.setDefaultDropAction(Qt.MoveAction)
        self.file_list.model().rowsMoved.connect(self._sync_order_from_list)
        tip(self.file_list,
            "Drag rows to reorder. Double-click a finished row to open its "
            "output. Right-click for more actions (retry, duplicate, delete…). "
            "Del removes the selected rows.")
        self.file_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.file_list.customContextMenuRequested.connect(self._file_menu)
        from PySide6.QtGui import QKeySequence, QShortcut
        del_sc = QShortcut(QKeySequence(Qt.Key_Delete), self.file_list)
        # Only while the queue itself has focus — Delete in an option field
        # (e.g. a text box) must edit that field, not drop queue rows.
        del_sc.setContext(Qt.WidgetWithChildrenShortcut)
        del_sc.activated.connect(self._remove_selected)
        self.file_list.itemSelectionChanged.connect(self._update_preview)
        card.add(self.file_list)

        # Thumbnail preview of the selected row.
        self.preview = QLabel("Select a file to preview")
        self.preview.setObjectName("ThumbPreview")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setFixedHeight(134)
        self.preview.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        card.add(self.preview)

        # Queue toolbar.
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.btn_add = QPushButton("Add")
        self.btn_add.setObjectName("Subtle")
        self.btn_add.setCursor(Qt.PointingHandCursor)
        tip(self.btn_add, "Add files to the queue.  (Ctrl+O, or Ctrl+V to paste)")
        self.btn_add.clicked.connect(self._browse_files)

        self.btn_remove_sel = QPushButton("Remove")
        self.btn_remove_sel.setObjectName("Subtle")
        self.btn_remove_sel.setCursor(Qt.PointingHandCursor)
        tip(self.btn_remove_sel,
            "Remove the selected rows from the queue (Del). "
            "The files themselves are not touched.")
        self.btn_remove_sel.clicked.connect(self._remove_selected)

        self.btn_remove_fin = QPushButton("Remove finished")
        self.btn_remove_fin.setObjectName("Subtle")
        self.btn_remove_fin.setCursor(Qt.PointingHandCursor)
        tip(self.btn_remove_fin,
            "Remove every finished row (done or failed) from the queue.")
        self.btn_remove_fin.clicked.connect(self._remove_finished)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.setObjectName("Subtle")
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        tip(self.btn_clear, "Empty the whole queue. Your files stay on disk.")
        self.btn_clear.clicked.connect(self._clear)

        bar.addWidget(self.btn_add)
        bar.addStretch(1)
        bar.addWidget(self.btn_remove_sel)
        bar.addWidget(self.btn_remove_fin)
        bar.addWidget(self.btn_clear)
        card.add_layout(bar)
        self._update_counts()
        return card

    def _build_options_card(self) -> Card:
        card = Card()
        card.add(section_label("Options"))

        self.options_widget = OptionsWidget(self.tool)
        # The visual page organizer (Organize tool) needs to know which file to
        # render — the selected row, else the first in the queue.
        self.options_widget.set_file_getter(self._organizer_source)
        self._init_ai_option()
        card.add(self.options_widget)

        # Optional AI assistance (Edit Metadata): suggestions are shown for
        # review and only written into the fields when the user applies them.
        self.ai_panel = None
        if getattr(self.tool, "ai_assist", False):
            from mico360.ui.ai_suggest import AiSuggestPanel
            # Count only the fields AI can actually fill on this tool, so the
            # "x of y fields" summary matches what the user sees.
            from mico360.core.ai_metadata import FIELDS as _AI_FIELDS
            n_fields = sum(1 for o in self.tool.options if o.key in _AI_FIELDS)
            self.ai_panel = AiSuggestPanel(self._selected_path_for_ai,
                                           field_count=n_fields)
            self.ai_panel.applyField.connect(self._apply_ai_field)
            self.ai_panel.openSettings.connect(self.openSettings.emit)
            card.add(self.ai_panel)

        card.add(section_label("Output"))
        out_row = QHBoxLayout()
        self.out_edit = PathField()      # long paths shown as C:\…\Folder
        self._set_output_path(settings.output_dir)
        btn_out = QPushButton("Change")
        btn_out.setObjectName("Ghost")
        btn_out.setCursor(Qt.PointingHandCursor)
        tip(btn_out, "Choose the folder where results are saved "
                     "(also becomes the default for other tools).")
        btn_out.clicked.connect(self._choose_output)
        out_row.addWidget(self.out_edit, 1)
        out_row.addWidget(btn_out)
        card.add_layout(out_row)

        self.chk_same = QCheckBox("Save beside originals")
        tip(self.chk_same,
            "Saves each result in the same folder as its source, named "
            '"name (1).ext", "name (2).ext", … so your originals are never changed.')
        self.chk_same.setChecked(settings.same_as_source)
        self.chk_same.stateChanged.connect(self._sync_output_mode)
        self.out_edit.setEnabled(not self.chk_same.isChecked())
        card.add(self.chk_same)

        self.chk_overwrite = QCheckBox("Overwrite same-named files")
        tip(self.chk_overwrite,
            "When an output file already exists, replace it instead of adding a "
            "number to the name. Careful: the replaced file is not recoverable.")
        self.chk_overwrite.setChecked(settings.overwrite)
        card.add(self.chk_overwrite)
        self._synced_same = self.chk_same.isChecked()
        self._synced_overwrite = self.chk_overwrite.isChecked()

        self.note_lbl = QLabel("Your original files are always kept untouched.")
        self.note_lbl.setObjectName("Muted")
        self.note_lbl.setWordWrap(True)
        card.add(self.note_lbl)
        self._sync_output_mode()

        card.layout().addStretch(1)

        self.progress = QProgressBar()
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setAccessibleName("Batch progress")
        tip(self.progress, "Overall progress across every file in this run.")
        card.add(self.progress)

        # "Current: <file>" — full name, elided to the panel width with the full
        # name on hover, so the running file is always identifiable.
        self.progress_caption = QLabel("")
        self.progress_caption.setObjectName("ProgressCaption")
        self.progress_caption.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.progress_caption.setVisible(False)
        card.add(self.progress_caption)

        self.status_lbl = QLabel("Ready when you are.")
        self.status_lbl.setObjectName("Hint")
        self.status_lbl.setWordWrap(True)
        card.add(self.status_lbl)

        actions = QHBoxLayout()
        self.btn_start = QPushButton("Start")
        self.btn_start.setObjectName("Primary")
        self.btn_start.setCursor(Qt.PointingHandCursor)
        tip(self.btn_start,
            f"Run {self.tool.name} on every pending file in the queue "
            "(Ctrl+Enter). Rows already done are skipped until you retry them.")
        self.btn_start.clicked.connect(self.start)

        # Appears (as its own full-width row) only after a run finishes with
        # failures — one click re-runs just the failed rows.
        self.btn_retry_failed = QPushButton("Retry failed")
        self.btn_retry_failed.setObjectName("Ghost")
        self.btn_retry_failed.setCursor(Qt.PointingHandCursor)
        tip(self.btn_retry_failed,
            "Re-run only the rows that failed in the last run.")
        self.btn_retry_failed.clicked.connect(self._retry_failed)
        retry_lay = QHBoxLayout()
        retry_lay.setContentsMargins(0, 0, 0, 0)
        retry_lay.addWidget(self.btn_retry_failed, 1)
        self.retry_row = QWidget()
        self.retry_row.setLayout(retry_lay)
        self.retry_row.setVisible(False)
        card.add(self.retry_row)

        self.btn_open = QPushButton("Open output")
        self.btn_open.setObjectName("Ghost")
        self.btn_open.setCursor(Qt.PointingHandCursor)
        tip(self.btn_open, "Show the results of the last run in their folder.")
        self.btn_open.setEnabled(False)
        self.btn_open.clicked.connect(self._open_last_output)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("Ghost")
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        tip(self.btn_cancel,
            "Stop the run (Esc). Files in progress stop at the next safe point "
            "and their partial output is removed; finished results are kept.")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        actions.addWidget(self.btn_start, 1)
        actions.addWidget(self.btn_open)
        actions.addWidget(self.btn_cancel)
        card.add_layout(actions)
        return card

    def showEvent(self, event) -> None:          # noqa: N802 (Qt API)
        super().showEvent(event)
        self._resync_from_settings()

    def _resync_from_settings(self) -> None:
        """Pick up changes made elsewhere (Settings page, another tool page)
        since this page was built: output folder, Overwrite, Save-beside-
        originals and whether AI is set up. Never while a run is in progress."""
        if self.controller is not None:
            return
        if settings.output_dir and settings.output_dir != self.out_edit.text():
            self._set_output_path(settings.output_dir)
        for chk, value, attr in (
                (self.chk_same, settings.same_as_source, "_synced_same"),
                (self.chk_overwrite, settings.overwrite, "_synced_overwrite")):
            if chk.isChecked() != bool(value):
                chk.setChecked(bool(value))
            setattr(self, attr, bool(value))
        self._init_ai_option()

    def _sync_output_mode(self) -> None:
        """Reflect the 'save next to source' choice in the output controls."""
        same = self.chk_same.isChecked()
        self.out_edit.setEnabled(not same)
        if same:
            self.note_lbl.setText(
                'Saved beside each source as "name (1).ext", "name (2).ext", … — '
                "originals untouched.")
        else:
            self.note_lbl.setText("Your original files are always kept untouched.")

    # -----------------------------------------------------------------
    # Queue model helpers
    # -----------------------------------------------------------------
    def _selected_items(self) -> list[QueueItem]:
        """QueueItems for the current selection, in on-screen (top→bottom) order."""
        ids = []
        for i in self.file_list.selectedItems():
            ids.append(i.data(Qt.UserRole))
        by_id = {it.id: it for it in self.items}
        # Preserve view order.
        ordered = []
        for r in range(self.file_list.count()):
            rid = self.file_list.item(r).data(Qt.UserRole)
            if rid in ids and rid in by_id:
                ordered.append(by_id[rid])
        return ordered

    def _item_at_row(self, row: int) -> QueueItem | None:
        if 0 <= row < len(self.items):
            return self.items[row]
        return None

    def _init_ai_option(self) -> None:
        """Gate the OCR "Use AI" checkbox on AI being set up: default it ON when
        an AI endpoint is configured (and the user hasn't chosen otherwise),
        else leave it OFF and disabled with a hint pointing to Settings."""
        ctrl = self.options_widget._controls.get("ocr_use_ai")
        if not isinstance(ctrl, QCheckBox):
            return
        try:
            from mico360.core import ai as _ai
            usable, _why = _ai.load_config().is_usable()
        except Exception:                     # noqa: BLE001
            usable = False
        if not usable:
            ctrl.setChecked(False)
            ctrl.setEnabled(False)
            tip(ctrl, "Set up AI in Settings → AI provider to enable this. OCR still works "
                      "without it — recognition always runs on your PC.")
            return
        was_disabled = not ctrl.isEnabled()
        ctrl.setEnabled(True)
        tip(ctrl, "Sends the recognised text of EVERY page to your AI provider, "
                  "which fixes obvious OCR mistakes (small fixes only — numbers are "
                  "never changed) and fills in an empty title/subject. Untick to keep "
                  "everything on your PC; recognition itself always stays local.")
        if "ocr_use_ai" not in settings.tool_options(self.tool.id) and (
                was_disabled or not getattr(self, "_ai_default_applied", False)):
            ctrl.setChecked(True)             # default on once AI is configured
        self._ai_default_applied = True

    def _organizer_source(self):
        """Path the visual page organizer should open: the selected row, else
        the first queued file (None if the queue is empty)."""
        sel = self._selected_items()
        it = sel[0] if sel else (self.items[0] if self.items else None)
        return it.path if it else None

    # -----------------------------------------------------------------
    # Thumbnail preview
    # -----------------------------------------------------------------
    _THUMB_BOX = (720, 480)                    # enough for high-DPI screens

    def _update_preview(self) -> None:
        from PySide6.QtGui import QPixmap
        sel = self._selected_items()
        key = self._thumb_key(sel[0].path) if sel else None
        if key != self._preview_loading:
            self._stop_big_preview()           # another file is selected now
        if not sel:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("Select a file to preview")
            self.preview.setToolTip("")
            return
        it = sel[0]
        if key is not None and key not in self._thumb_cache and isolate.is_heavy([it.path]):
            # Reading a very big file here would freeze the window: a helper
            # process does it, and this runs again once the picture is there.
            self.preview.setPixmap(QPixmap())
            self.preview.setText("Loading preview…")
            self.preview.setToolTip(it.path.name)
            self._load_big_preview(it.path, key)
            return
        pix = self._thumbnail(it.path)
        if pix is not None and not pix.isNull():
            tgt = self.preview.size()
            dpr = max(1.0, self.devicePixelRatioF())
            scaled = pix.scaled(
                int(max(40, tgt.width() - 10) * dpr), int(max(40, tgt.height() - 10) * dpr),
                Qt.KeepAspectRatio, Qt.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)   # crisp at 150–250 % scaling
            self.preview.setPixmap(scaled)
            more = f"  (+{len(sel) - 1} more)" if len(sel) > 1 else ""
            self.preview.setToolTip(it.path.name + more)
        else:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("No preview for this file type"
                                 if key is None or not isolate.is_heavy([it.path])
                                 else "No preview — this file is too large")
            self.preview.setToolTip(it.path.name)

    def _load_big_preview(self, path: Path, key) -> None:
        import threading

        from mico360.ui.bg import run_in_background
        if self._preview_loading == key:
            return                             # already on its way
        stop = threading.Event()
        self._preview_loading, self._preview_stop = key, stop

        def show(data) -> None:
            if stop.is_set():
                return
            self._preview_loading = self._preview_stop = None
            self._remember_thumb(key, data)
            self._update_preview()

        run_in_background(self, lambda: isolate.preview(path, self._THUMB_BOX, stop),
                          show, lambda _message: show(None))

    def _stop_big_preview(self) -> None:
        if self._preview_stop is not None:
            self._preview_stop.set()
            terminate_child_processes(self._preview_stop)
        self._preview_loading = self._preview_stop = None

    @staticmethod
    def _thumb_key(path: Path):
        try:
            return (str(path), path.stat().st_mtime_ns)
        except OSError:
            return None

    def _remember_thumb(self, key, data):
        """Cache a preview — (width, height, RGBA pixels) or None — as a QPixmap."""
        from PySide6.QtGui import QImage, QPixmap
        pix = None
        if data is not None:
            w, h, pixels = data
            pix = QPixmap.fromImage(
                QImage(pixels, w, h, w * 4, QImage.Format_RGBA8888).copy())
        if len(self._thumb_cache) > 64:
            self._thumb_cache.clear()
        self._thumb_cache[key] = pix
        return pix

    def _thumbnail(self, path: Path):
        """Render a small preview of a file (cached). PDF/SVG via PyMuPDF, raster
        images (incl. HEIC) via Pillow. Returns a QPixmap or None."""
        key = self._thumb_key(path)
        if key is None:
            return None
        if key in self._thumb_cache:
            return self._thumb_cache[key]
        try:
            data = render_preview(path, self._THUMB_BOX)
        except Exception:
            data = None
        return self._remember_thumb(key, data)

    # --- backward-compatible, path-keyed accessors over the item model -------
    @property
    def files(self) -> list:
        return [it.path for it in self.items]

    @files.setter
    def files(self, paths) -> None:
        # Cache the size like add_paths does, so rows show their real size (not
        # "?") and the queue's total-bytes summary counts them.
        self.items = [QueueItem(path=Path(p), size=_safe_size(Path(p)))
                      for p in paths]
        self._refresh_list()

    @property
    def status(self) -> dict:
        return {it.path: _StatusProxy(it) for it in self.items}

    def _st(self, p) -> _StatusProxy:
        for it in self.items:
            if it.path == p:
                return _StatusProxy(it)
        it = QueueItem(path=Path(p), size=_safe_size(Path(p)))
        self.items.append(it)
        return _StatusProxy(it)

    def _redo(self) -> None:
        """Reset every finished/failed row back to pending."""
        self._retry([it for it in self.items if it.state in ("done", "failed")])

    def _remove_done(self) -> None:
        """Remove only successfully-done rows (failed rows stay)."""
        before = len(self.items)
        self.items = [it for it in self.items if it.state != "done"]
        if len(self.items) != before:
            self._refresh_list()

    # -----------------------------------------------------------------
    # File management
    # -----------------------------------------------------------------
    @staticmethod
    def _dedupe_key(p: Path):
        """Identity used to spot an already-queued file. Never raises — a path
        that can't be resolved (dead network drive, over-long name) still gets a
        stable key instead of taking the whole import down."""
        try:
            return p.resolve()
        except OSError:
            import os
            return os.path.normcase(os.path.abspath(str(p)))

    def add_paths(self, paths: list) -> None:
        """Import files/folders into the queue, synchronously. Unsupported,
        unreadable and duplicate files are skipped and reported — never fatal.
        (The window's drop / Browse folder use import_paths, which reads
        folders off the UI thread.)"""
        found, stats = collect_entries(paths, self.tool.accept)
        self._merge_found(found, stats)

    def import_paths(self, paths: list) -> None:
        """Import from the UI. Plain files are added right away; anything with
        a folder in it is scanned on a background thread so a huge or slow
        folder never freezes the window. While it scans, the queue header says
        "Scanning…" and Start waits; Esc cancels the scan."""
        import os
        paths = list(paths)

        def _is_dir(p) -> bool:
            try:
                return os.path.isdir(str(p))
            except (OSError, ValueError):
                return False
        if not any(_is_dir(p) for p in paths):
            self.add_paths(paths)
            return
        self._scan_in_background(paths)

    def _scan_in_background(self, paths: list) -> None:
        import threading
        from mico360.ui.bg import run_in_background
        accept = set(self.tool.accept)
        cancel = threading.Event()
        self._scans += 1
        self._scan_cancels = tuple(self._scan_cancels) + (cancel,)
        self._update_counts()

        def work():
            found, stats = collect_entries(paths, accept, is_cancelled=cancel.is_set)
            sizes = []
            for p, _k in found:              # stat here too, not on the UI thread
                if cancel.is_set():
                    stats.stopped = "cancelled"
                    break
                sizes.append(_safe_size(p))
            return found, stats, sizes

        def finish():
            self._scans = max(0, self._scans - 1)
            self._scan_cancels = tuple(c for c in self._scan_cancels if c is not cancel)
            if not self._scans and self.controller is None:
                self.btn_start.setEnabled(True)

        def ok(result):
            finish()
            found, stats, sizes = result
            if stats.stopped == "cancelled":
                self._update_counts()
                self._log("Folder import cancelled — nothing was added.")
                return
            self._merge_found(found, stats, sizes)

        def failed(msg):
            finish()
            self._update_counts()
            self._log(f"Couldn't read the folder: {msg}")

        run_in_background(self, work, ok, failed)

    def _cancel_scans(self) -> bool:
        """Stop any folder scan in progress. True if there was one."""
        for c in self._scan_cancels:
            c.set()
        return bool(self._scan_cancels)

    def _merge_found(self, found, stats, sizes=None) -> None:
        """Add collected ``(path, dedupe_key)`` entries to the queue and report
        what happened. ``sizes`` (one per entry) skips the stat() when the
        background scan already did it."""
        by_key: dict = {}
        for it in self.items:
            if it.key is None:
                it.key = self._dedupe_key(it.path)
            by_key.setdefault(it.key, []).append(it)
        added = dupes = requeued = 0
        for n, (p, key) in enumerate(found):
            if key in by_key:
                # Adding a file that already ran means "do it again": put its
                # finished row back to pending instead of silently ignoring it
                # (which made a second run look like it did nothing).
                again = [it for it in by_key[key] if it.state in ("done", "failed")]
                if again and self.controller is None:
                    for it in again:
                        it.state, it.msg, it.outputs = "pending", "", []
                    requeued += 1
                else:
                    dupes += 1
                continue
            size = sizes[n] if sizes is not None and n < len(sizes) else _safe_size(p)
            item = QueueItem(path=p, size=size, key=key)
            self.items.append(item)
            by_key[key] = [item]
            added += 1
        self._refresh_list()

        if added:
            self._log(f"Added {added} file(s).")
        if requeued:
            self._log(f"{requeued} file(s) already processed are queued to run again "
                      "— press Start.")
        if not added and not requeued:
            if dupes:
                self._log("Those files are already in the queue.")
            elif not stats.unsupported and not stats.unreadable:
                self._log("No supported files found in the selection.")
        # Always say what was skipped, so nothing disappears silently.
        note = stats.summary()
        if note:
            self._log(f"Skipped: {note}.")
            if stats.truncated:
                self.toast.emit(
                    f"Import stopped at the {MAX_FILES:,}-file limit", "info")
            elif stats.stopped in ("scan_limit", "time"):
                self.toast.emit("Import stopped early — the folder is too "
                                "large or slow to read in full", "info")
        if dupes and added:
            self._log(f"{dupes} file(s) were already queued.")

    # --- AI assistance -------------------------------------------------
    def _selected_path_for_ai(self):
        """The file the AI should read: the selected row, else the first."""
        sel = self._selected_items()
        if sel:
            return sel[0].path
        return self.items[0].path if self.items else None

    def _apply_ai_field(self, key: str, value: str) -> None:
        """Write one accepted AI suggestion into its option control.

        Guards: a blank suggestion is never written (it would wipe a good
        value), and nothing is applied while a Privacy preset is selected —
        those presets ignore the edit fields entirely."""
        if not (value or "").strip():
            return
        privacy = self.options_widget.values().get("privacy", "")
        if privacy:
            self._log("Privacy mode is on — AI suggestions were not applied.")
            return
        ctrl = self.options_widget._controls.get(key)
        if ctrl is None:
            self._log(f"No '{key}' field on this tool — suggestion ignored.")
            return
        if isinstance(ctrl, QLineEdit):
            ctrl.setText(value)
        elif isinstance(ctrl, QPlainTextEdit):
            ctrl.setPlainText(value)
        else:
            from PySide6.QtWidgets import QComboBox
            if isinstance(ctrl, QComboBox):
                i = ctrl.findText(value, Qt.MatchFixedString)
                if i >= 0:
                    ctrl.setCurrentIndex(i)
                else:
                    self._log(f"'{value}' isn't one of the {key} choices.")
                return
        self._log(f"Applied AI suggestion for {key}.")

    def _sub_text(self, it: QueueItem) -> str:
        size = human_size(it.size) if it.size >= 0 else "?"
        return f"{size}  ·  {it.msg}" if it.msg else size

    def _apply_item_data(self, row, it: QueueItem) -> None:
        """Write a QueueItem's display data onto a QListWidgetItem (read by the
        delegate). Cheap — no filesystem access."""
        row.setData(Qt.UserRole, it.id)
        row.setData(ROLE_NAME, it.path.name)
        row.setData(ROLE_STATE, it.state)
        row.setData(ROLE_SUB, self._sub_text(it))
        row.setData(Qt.DisplayRole, it.path.name)   # accessibility / fallback
        # State and errors are painted by the delegate; expose them to screen
        # readers too.
        state = {"pending": "queued", "running": "working", "done": "done",
                 "failed": "failed"}.get(it.state, it.state)
        row.setData(Qt.AccessibleTextRole, f"{it.path.name}, {state}")
        row.setData(Qt.AccessibleDescriptionRole, self._sub_text(it))
        row.setToolTip(str(it.path) + (f"\n{it.msg}" if it.msg else ""))

    def _refresh_list(self) -> None:
        from PySide6.QtWidgets import QListWidgetItem

        prev_sel = {self.file_list.item(r).data(Qt.UserRole)
                    for r in range(self.file_list.count())
                    if self.file_list.item(r).isSelected()}
        self.file_list.blockSignals(True)
        self.file_list.clear()
        for it in self.items:
            row = QListWidgetItem()
            self._apply_item_data(row, it)
            self.file_list.addItem(row)
            if it.id in prev_sel:
                row.setSelected(True)
        self.file_list.blockSignals(False)
        self._update_counts()
        self._update_preview()        # never keep previewing a removed file
        self.options_widget.prune_page_plans(it.path for it in self.items)

    def _update_item_rows(self, items) -> None:
        """Refresh just the given rows in place — no full rebuild, no stat() —
        so updating status mid-run (and resizing at the same time) stays smooth."""
        want = {it.id: it for it in items}
        for r in range(self.file_list.count()):
            row = self.file_list.item(r)
            it = want.get(row.data(Qt.UserRole))
            if it is not None:
                self._apply_item_data(row, it)
        self.file_list.viewport().update()
        self._update_counts()

    def _sync_order_from_list(self, *args) -> None:
        """After a drag-reorder, rebuild self.items to match the on-screen order."""
        by_id = {it.id: it for it in self.items}
        new = [by_id[i] for i in (self.file_list.item(r).data(Qt.UserRole)
                                  for r in range(self.file_list.count()))
               if i in by_id]
        if len(new) == len(self.items):
            self.items = new
            self._update_counts()

    def _counts(self) -> tuple[int, int, int, int]:
        n = len(self.items)
        done = sum(1 for it in self.items if it.state == "done")
        failed = sum(1 for it in self.items if it.state == "failed")
        pending = n - done - failed - sum(1 for it in self.items if it.state == "running")
        return n, done, failed, max(0, pending)

    def _update_counts(self) -> None:
        n, done, failed, pending = self._counts()
        running_now = sum(1 for it in self.items if it.state == "running")
        if n == 0:
            self.count_lbl.setText("0 files")
            self.count_lbl.setToolTip("")
        else:
            total_bytes = sum(it.size for it in self.items if it.size >= 0)
            bits = [f"{n} file{'s' if n != 1 else ''}", human_size(total_bytes)]
            if running_now:
                bits.append(f"{running_now} working")
            if pending:
                bits.append(f"{pending} pending")
            if done:
                bits.append(f"{done} done")
            if failed:
                bits.append(f"{failed} failed")
            summary = "  ·  ".join(bits)
            self.count_lbl.setText(summary)
            self.count_lbl.setToolTip(summary)
        if self._scans:
            self.count_lbl.setText("Scanning…" if n == 0
                                   else self.count_lbl.text() + "  ·  scanning…")
        running = self.controller is not None
        if self._scans:
            self.btn_start.setEnabled(False)       # wait for the folder scan
        self.btn_remove_sel.setEnabled(n > 0)
        self.btn_remove_fin.setEnabled((done + failed) > 0)
        self.btn_clear.setEnabled(n > 0 and not running)
        self._update_retry_button()

    def _offer_undo(self, before_items: list, verb: str) -> None:
        """After a queue mutation, offer a brief Undo that restores the prior
        list — cheaper and less annoying than a confirm dialog."""
        removed = len(before_items) - len(self.items)
        if removed <= 0:
            return
        snapshot = list(before_items)

        def _undo():
            # Put back only the rows this action removed, each after its
            # nearest surviving predecessor — rows added (or run) since stay.
            present = {it.id for it in self.items}
            items = list(self.items)
            prev_id = None
            restored = 0
            for it in snapshot:
                if it.id in present:
                    prev_id = it.id
                    continue
                if it.state == "running":
                    it.state = "pending"
                pos = 0
                if prev_id is not None:
                    pos = next((k + 1 for k, x in enumerate(items)
                                if x.id == prev_id), len(items))
                items.insert(pos, it)
                present.add(it.id)
                prev_id = it.id
                restored += 1
            self.items = items
            self._refresh_list()

        plural = "s" if removed != 1 else ""
        self.toastAction.emit(f"{verb} {removed} row{plural}.", "info",
                              "Undo", _undo)

    def _remove_selected(self) -> None:
        sel = {it.id for it in self._selected_items() if it.state != "running"}
        if not sel:
            if self._selected_items():
                self._log("Rows that are being processed can't be removed — "
                          "cancel the run first.")
            return
        before = list(self.items)
        self.items = [it for it in self.items if it.id not in sel]
        self._refresh_list()
        self._offer_undo(before, "Removed")

    def _remove_finished(self) -> None:
        before = list(self.items)
        self.items = [it for it in self.items if it.state not in ("done", "failed")]
        removed = len(before) - len(self.items)
        self._refresh_list()
        if removed:
            self._log(f"Removed {removed} finished row(s).")
            self._offer_undo(before, "Removed")

    def _clear(self) -> None:
        if not self.items:
            return
        before = list(self.items)
        self.items.clear()
        self._refresh_list()
        self._offer_undo(before, "Cleared")

    # --- keyboard-shortcut targets & failed-item recovery -------------
    def paste_from_clipboard(self) -> None:
        """Ctrl+V: add files copied to the clipboard (URLs, or path text)."""
        from PySide6.QtWidgets import QApplication
        md = QApplication.clipboard().mimeData()
        paths: list[str] = []
        if md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.toLocalFile()]
        if not paths and md.hasText():
            for line in md.text().splitlines():
                line = line.strip().strip('"')
                if line and Path(line).exists():
                    paths.append(line)
        if paths:
            self.add_paths(paths)
        else:
            self.toast.emit("Clipboard has no files to paste", "info")

    def cancel_if_running(self) -> None:
        """Esc: stop the run, but only when one is actually in progress.
        Also stops a folder scan that is still reading."""
        self._cancel_scans()
        if self.controller is not None:
            self._cancel()

    def _retry_failed(self) -> None:
        """Re-run only the rows that failed in the last run."""
        failed = [it for it in self.items if it.state == "failed"]
        if not failed:
            self._update_retry_button()
            return
        if self.controller is not None:
            return
        self._retry(failed)          # reset the failed rows to pending…
        self._run(failed)            # …and process just them (not other pending)

    def _update_retry_button(self) -> None:
        if not hasattr(self, "retry_row"):
            return
        failed = sum(1 for it in self.items if it.state == "failed")
        running = self.controller is not None
        self.retry_row.setVisible(failed > 0 and not running)
        if failed:
            self.btn_retry_failed.setText(f"Retry {failed} failed")

    def _total_saved(self) -> str:
        """For compression tools, summarise the total bytes saved this batch."""
        if self.tool.id not in ("pdf_compress", "image_compress"):
            return ""
        before = after = 0
        for it in self.items:
            outs = it.outputs or []
            if it.state != "done" or not outs:
                continue
            try:
                before += it.path.stat().st_size
                after += sum(o.stat().st_size for o in outs if o.exists())
            except OSError:
                continue
        if before <= 0 or after <= 0:
            return ""
        diff = before - after
        pct = diff / before * 100
        if diff > 0:
            return f"saved {human_size(diff)} ({pct:.0f}%)"
        return "already optimized (no reduction)"

    def _browse_files(self) -> None:
        if "*" in self.tool.accept:
            file_filter = "All files (*.*)"
        else:
            exts = " ".join(f"*{e}" for e in sorted(self.tool.accept))
            file_filter = f"Supported files ({exts});;All files (*.*)"
        files, _ = QFileDialog.getOpenFileNames(self, "Select files", "", file_filter)
        if files:
            self.add_paths(files)

    def _browse_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select a folder")
        if folder:
            self.import_paths([folder])

    def _set_output_path(self, path: str) -> None:
        self.out_edit.setText(path)
        self.out_edit.setToolTip(path)
        self.out_edit.setCursorPosition(len(path))

    def _choose_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select output folder",
                                                  self.out_edit.text())
        if folder:
            self._set_output_path(folder)
            settings.output_dir = folder

    # -----------------------------------------------------------------
    # Right-click context menu
    # -----------------------------------------------------------------
    def _file_menu(self, pos) -> None:
        from PySide6.QtWidgets import QMenu

        clicked = self.file_list.itemAt(pos)
        if clicked is None:
            return
        # If the right-clicked row isn't part of the selection, select just it.
        if not clicked.isSelected():
            self.file_list.clearSelection()
            clicked.setSelected(True)
        sel = self._selected_items()
        if not sel:
            return
        n = len(sel)
        s = "s" if n != 1 else ""
        primary = sel[0]
        has_output = any(it.outputs for it in sel)
        has_finished = any(it.state in ("done", "failed") for it in sel)

        menu = QMenu(self)
        act_src = menu.addAction("Open source folder")
        act_out = menu.addAction("Open output folder")
        act_out.setEnabled(has_output)
        menu.addSeparator()
        act_top = menu.addAction("Move to top")
        act_bottom = menu.addAction("Move to bottom")
        act_dup = menu.addAction(f"Duplicate row{s}")
        act_retry = menu.addAction(f"Retry failed/done row{s}")
        act_retry.setEnabled(has_finished)
        menu.addSeparator()
        act_remove = menu.addAction(f"Remove {n} from queue")
        act_delete = menu.addAction(f"Delete {n} from disk…")

        chosen = menu.exec(self.file_list.mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_src:
            self._open_in_explorer(primary.path)
        elif chosen is act_out:
            self._open_output_for(sel)
        elif chosen is act_top:
            self._move_selected(to_top=True)
        elif chosen is act_bottom:
            self._move_selected(to_top=False)
        elif chosen is act_dup:
            self._duplicate(sel)
        elif chosen is act_retry:
            self._retry(sel)
        elif chosen is act_remove:
            self._remove_selected()
        elif chosen is act_delete:
            self._delete_from_disk(sel)

    def _open_output_for(self, items: list[QueueItem]) -> None:
        for it in items:
            if it.outputs:
                self._open_in_explorer(it.outputs[0])
                return
        self._log("No output yet for the selected row(s) — click Start first.")

    def _move_selected(self, to_top: bool) -> None:
        sel_ids = {it.id for it in self._selected_items()}
        if not sel_ids:
            return
        moved = [it for it in self.items if it.id in sel_ids]
        rest = [it for it in self.items if it.id not in sel_ids]
        self.items = moved + rest if to_top else rest + moved
        self._refresh_list()
        # Keep the moved rows selected at their new home.
        self._select_ids(sel_ids)

    def _select_ids(self, ids: set) -> None:
        for r in range(self.file_list.count()):
            if self.file_list.item(r).data(Qt.UserRole) in ids:
                self.file_list.item(r).setSelected(True)

    def _duplicate(self, items: list[QueueItem]) -> None:
        """Insert a fresh (pending) copy of each selected row right after it."""
        by_id = {it.id: it for it in items}
        new_list: list[QueueItem] = []
        new_ids = set()
        for it in self.items:
            new_list.append(it)
            if it.id in by_id:
                # Carry the cached size across, else the copy shows "?" and is
                # left out of the queue's total-size summary.
                copy = QueueItem(path=it.path, size=it.size)
                new_list.append(copy)
                new_ids.add(copy.id)
        self.items = new_list
        self._refresh_list()
        self._select_ids(new_ids)
        self._log(f"Duplicated {len(by_id)} row(s).")

    def _retry(self, items: list[QueueItem]) -> None:
        reset = 0
        for it in items:
            if it.state in ("done", "failed"):
                it.state, it.msg, it.outputs = "pending", "", []
                reset += 1
        self._refresh_list()
        if reset:
            self._log(f"Reset {reset} row(s) to pending — Start will process them again.")

    def _delete_from_disk(self, items: list[QueueItem]) -> None:
        from PySide6.QtGui import QGuiApplication
        from mico360.core.platform_utils import move_to_trash

        # Distinct source paths (duplicates of the same file map to one delete).
        paths = []
        seen = set()
        for it in items:
            rp = it.path.resolve()
            if rp not in seen:
                seen.add(rp)
                paths.append(it.path)
        n = len(paths)
        if n == 0:
            return
        if QGuiApplication.platformName() != "offscreen":
            names = "\n".join(f"• {p.name}" for p in paths[:10])
            more = f"\n…and {n - 10} more" if n > 10 else ""
            res = QMessageBox.question(
                self, "Delete from disk?",
                f"Send {n} source file(s) to the Recycle Bin?\n\n{names}{more}\n\n"
                "They can be restored from the Recycle Bin.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if res != QMessageBox.Yes:
                return
        trashed = set()
        failed = 0
        for p in paths:
            if move_to_trash(p):
                trashed.add(p.resolve())
            else:
                failed += 1
        # Drop every row whose source was trashed (covers duplicates too).
        self.items = [it for it in self.items if it.path.resolve() not in trashed]
        self._refresh_list()
        self._log(f"Deleted {len(trashed)} file(s) to the Recycle Bin"
                  + (f"; {failed} could not be deleted." if failed else "."))
        if failed and QGuiApplication.platformName() != "offscreen":
            QMessageBox.warning(self, "Delete from disk",
                                f"{failed} file(s) could not be sent to the Recycle Bin.")

    # -----------------------------------------------------------------
    # Run
    # -----------------------------------------------------------------
    def start(self, *_args) -> None:
        # Ctrl+Enter reaches here even while the Start button is disabled; a
        # second concurrent batch would process every file twice.
        if self.controller is not None:
            return
        if self._scans:
            self.toast.emit("Still reading the folder — Start when it's done.", "info")
            return
        if not self.items:
            QMessageBox.information(self, "No files", "Add one or more files first.")
            return

        if self.tool.mode == AGGREGATE:
            # One output from the whole queue (Merge, Images → PDF): every row
            # belongs in it, including rows done in an earlier run.
            todo = list(self.items)
        else:
            # Only process rows that are not already done; "done" rows are
            # skipped until the user retries (or removes & re-adds them).
            todo = [it for it in self.items if it.state != "done"]
        if not todo:
            from PySide6.QtGui import QGuiApplication
            if QGuiApplication.platformName() == "offscreen":
                QMessageBox.information(
                    self, "Already done",
                    "Every row here is already done.\n\nRight-click → \"Retry\" to "
                    "process them again, or add new files.")
                return
            # Pressing Start again usually means "run it again" (e.g. with other
            # options) — offer that instead of a dead end.
            res = QMessageBox.question(
                self, "Run again?",
                f"Every file in the queue has already been processed.\n\n"
                f"Run {self.tool.name} on all {len(self.items)} file(s) again with the "
                "current options?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if res != QMessageBox.Yes:
                return
            self._retry(list(self.items))
            todo = [it for it in self.items if it.state != "done"]
        if self.tool.mode == AGGREGATE and self.tool.id == "pdf_merge" and len(todo) < 2:
            QMessageBox.information(self, "Need more files",
                                    "Select at least two PDFs to merge.")
            return
        self._run(todo)

    def _run(self, todo: list) -> None:
        """Submit exactly *todo* (QueueItems) as one batch."""
        if self.controller is not None or not todo:
            return
        if self.tool.mode == AGGREGATE:
            todo = list(self.items)   # an aggregate output always uses the queue
        skipped_done = sum(1 for it in self.items
                           if it.state == "done" and it not in todo)
        options = self.options_widget.values()
        self.options_widget.save()           # remember these for next time
        options["overwrite"] = self.chk_overwrite.isChecked()
        same_as_source = self.chk_same.isChecked()
        out_dir = Path(self.out_edit.text())

        # Write back only what the user changed on this page (so a stale page
        # can't flip the global Overwrite setting back on).
        if same_as_source != self._synced_same:
            settings.same_as_source = same_as_source
            self._synced_same = same_as_source
        if self.chk_overwrite.isChecked() != self._synced_overwrite:
            settings.overwrite = self.chk_overwrite.isChecked()
            self._synced_overwrite = self.chk_overwrite.isChecked()

        for it in todo:                      # mark queued rows as running
            it.state, it.msg = "running", ""
        self._run_items = list(todo)         # snapshot: index aligns with engine
        self._update_item_rows(todo)

        self._set_running(True)
        self.progress.setMaximum(0)  # busy until 'started' sets total
        self.log_view.clear()
        if self.tool.id == "pdf_metadata" and len(todo) > 1 and not options.get("privacy"):
            same = [k for k in ("title", "author", "subject") if options.get(k)]
            if same:
                self._log(f"Note: the same {', '.join(same)} will be written into "
                          f"all {len(todo)} files.")
        msg = f"Starting {self.tool.name} on {len(todo)} file(s)…"
        if skipped_done:
            msg += f"  ({skipped_done} already done, skipped)"
        self._log(msg)

        self.controller = BatchController(max_workers=settings.max_workers, parent=self)
        c = self.controller
        c.started.connect(self._on_started)
        c.progress.connect(self._on_progress)
        c.fine_progress.connect(self._on_fine_progress)
        c.log.connect(self._on_unit_log)
        c.unit_finished.connect(self._on_unit_finished)
        c.finished.connect(self._on_finished)
        c.start(self.tool, [it.path for it in todo], out_dir, options, same_as_source)

    def _cancel(self) -> None:
        if self.controller:
            self.controller.cancel()
            self._log("Cancelling… files in progress stop at the next safe point.")
            self.btn_cancel.setEnabled(False)

    def _set_running(self, running: bool) -> None:
        self.btn_start.setEnabled(not running)
        self.btn_cancel.setEnabled(running)
        if running:
            self.header_chip.set_state("run", "Working…")
        self._update_counts()

    def _on_started(self, total: int) -> None:
        import time
        self._run_t0 = time.monotonic()
        self._run_total = total
        if total > 1:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
        else:
            self.progress.setRange(0, 0)
        self._update_progress_detail(0.0)

    def _on_fine_progress(self, pct: float) -> None:
        if self.progress.maximum() == 0:        # was the busy/animated bar
            self.progress.setRange(0, 100)
        self.progress.setValue(int(round(pct)))
        self._update_progress_detail(pct)

    def _on_progress(self, done: int, total: int) -> None:
        self._update_progress_detail(self.progress.value()
                                     if self.progress.maximum() else 0.0)

    @staticmethod
    def _fmt_eta(secs: float) -> str:
        secs = int(max(0, secs))
        if secs >= 60:
            return f"{secs // 60}m {secs % 60:02d}s"
        return f"{secs}s"

    def _update_progress_detail(self, pct: float) -> None:
        run = self._run_items or self.items
        total = self._run_total or len(run) or 1
        # Count only this run's rows — rows finished in an earlier run made it
        # read "2 of 2" from the very first moment.
        done = sum(1 for it in run if it.state in ("done", "failed"))
        failed = sum(1 for it in run if it.state == "failed")
        running = next((it.path.name for it in run
                        if it.state == "running"), None)
        cur = min(done + 1, total)
        parts = [f"Processing {cur} of {total}"]
        eta = None
        if pct and pct > 1:
            parts.append(f"{int(round(pct))}%")
        if self._run_t0 is not None and pct and pct > 1:
            import time
            elapsed = time.monotonic() - self._run_t0
            eta = elapsed * (100.0 - pct) / max(pct, 1.0)
            parts.append(f"about {self._fmt_eta(eta)} left")
        self.status_lbl.setText("   ·   ".join(parts))

        # Mirror a compact version into the window title / taskbar so progress
        # is readable while the window is minimised or in the background.
        tparts = [f"{cur} of {total}"]
        if eta is not None:
            tparts.append(f"~{self._fmt_eta(eta)} left")
        if failed:
            tparts.append(f"{failed} failed")
        self.runStatus.emit(f"{self.tool.name}: {' · '.join(tparts)}")

        # Current-file caption: show as much of the name as fits, full on hover.
        if running:
            self.progress_caption.setVisible(True)
            self.progress_caption.setToolTip(running)
            from PySide6.QtGui import QFontMetrics
            fm = QFontMetrics(self.progress_caption.font())
            avail = max(120, self.progress_caption.width() - 8)
            self.progress_caption.setText(
                "Current: " + fm.elidedText(running, Qt.ElideMiddle, avail))
        else:
            self.progress_caption.setVisible(False)

    def _on_unit_log(self, label: str, message: str) -> None:
        self._log(f"  {label}: {message}")

    def _on_unit_finished(self, result: UnitResult) -> None:
        # Map the result back to the submitted row(s) BY INDEX (robust to
        # duplicates and to reordering during the run).
        if result.skipped:
            new_state, note = "pending", ""
            self._log(f"⏭  {result.label} — skipped")
        elif result.ok:
            outs = result.outputs or []
            note = (f"→ {outs[0].name}" if len(outs) == 1
                    else (f"→ {len(outs)} files" if outs else "done"))
            new_state = "done"
            warns = list(getattr(result, "warnings", None) or [])
            if warns:
                # Done, but not everything asked for could be applied.
                note += "  ·  ⚠ " + " ".join(warns)
                self._log(f"⚠  {result.label} — done with warnings: "
                          + " ".join(warns))
            else:
                self._log(f"✓  {result.label} — done")
        else:
            new_state, note = "failed", result.message
            self._log(f"✗  {result.label} — {result.message}")

        if self.tool.mode == AGGREGATE:
            targets = list(self._run_items)
        elif 0 <= result.index < len(self._run_items):
            # Normal path: map by submission index (robust to duplicates).
            targets = [self._run_items[result.index]]
        else:
            targets = []
        if not targets:
            # Fallback (direct calls / stale snapshot): map by source path,
            # preferring rows currently marked running.
            srcs = {Path(s) for s in (result.sources or [])}
            targets = [it for it in self.items
                       if it.path in srcs and it.state == "running"]
            if not targets:
                targets = [it for it in self.items if it.path in srcs]
        for it in targets:
            it.state, it.msg, it.outputs = new_state, note, list(result.outputs or [])
        # Update only the affected rows — not the whole list — so a long batch
        # stays responsive (and a concurrent window resize can't stall it).
        if targets:
            self._update_item_rows(targets)
        else:
            self._update_counts()

    def _on_finished(self, summary: dict) -> None:
        if self.controller is not None:
            self.controller.deleteLater()     # don't keep every run's controller
        self.controller = None
        self._set_running(False)
        self.runStatus.emit("")          # clear the running window title
        total = max(1, summary.get("total", 1))
        processed = summary.get("ok", 0) + summary.get("failed", 0)
        self.progress.setRange(0, 100)
        self.progress.setValue(int(100 * processed / total)
                               if summary.get("cancelled") else 100)
        elapsed = summary["elapsed"]
        msg = (f"Done — {summary['ok']} ok, {summary['failed']} failed, "
               f"{summary['skipped']} skipped in {elapsed:.1f}s")
        warned = summary.get("warned", 0)
        if warned:
            msg += f"  ·  {warned} with warnings"
        saved = self._total_saved()
        if saved:
            msg += f"  ·  {saved}"
        self.status_lbl.setText(msg)
        self.progress_caption.setVisible(False)
        self._log(msg)
        self.activity.emit(f"[{self.tool.name}] {msg}")

        from PySide6.QtGui import QGuiApplication
        if summary["failed"]:
            self.header_chip.set_state("err", "Errors")
            if QGuiApplication.platformName() != "offscreen":
                details = "\n".join(f"• {lbl}: {err}"
                                    for lbl, err in summary["errors"][:12])
                QMessageBox.warning(self, "Completed with errors",
                                    f"{summary['failed']} file(s) failed:\n\n{details}")
        elif summary["cancelled"]:
            self.header_chip.set_state("ready", "Cancelled")
        elif warned:
            self.header_chip.set_state("ok", "Done with warnings")
        else:
            self.header_chip.set_state("ok", "Done")

        outputs = summary.get("outputs") or []
        self._last_outputs = list(outputs)
        self.btn_open.setEnabled(bool(outputs))

        if outputs:
            try:
                settings.add_recent_files([str(o) for o in outputs])
            except Exception:
                pass
        ok, failed = summary.get("ok", 0), summary.get("failed", 0)
        if summary.get("cancelled"):
            settings.add_activity(f"{self.tool.name} — cancelled")
        elif failed:
            settings.add_activity(f"{self.tool.name} — {ok} done, {failed} failed")
            self.toast.emit(f"{self.tool.name}: {failed} file(s) failed", "error")
        elif warned:
            settings.add_activity(f"{self.tool.name} — {ok} file(s) done, "
                                  f"{warned} with warnings")
            self.toast.emit(f"{self.tool.name}: {ok} file(s) done, {warned} with "
                            "warnings — see the file list", "info")
        else:
            settings.add_activity(f"{self.tool.name} — {ok} file(s) done")
            self.toast.emit(f"{self.tool.name}: {ok} file(s) done", "ok")

        if (outputs and settings.open_output_when_done and not summary["cancelled"]
                and QGuiApplication.platformName() != "offscreen"):
            self._open_in_explorer(outputs[0])

    # -----------------------------------------------------------------
    def _open_in_explorer(self, sample: Path) -> None:
        from mico360.core.platform_utils import reveal
        reveal(sample)

    def _open_last_output(self) -> None:
        if self._last_outputs:
            self._open_in_explorer(self._last_outputs[0])

    def _open_item_output(self, item) -> None:
        """Double-click a finished row to reveal its output."""
        row = self.file_list.row(item)
        it = self._item_at_row(row)
        if it is None:
            return
        if it.outputs:
            self._open_in_explorer(it.outputs[0])
        else:
            self._log("That row hasn't been processed yet — click Start.")

    def _log(self, text: str) -> None:
        self.log_view.appendPlainText(text)
        sb = self.log_view.verticalScrollBar()
        sb.setValue(sb.maximum())
