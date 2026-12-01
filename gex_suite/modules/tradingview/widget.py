"""TradingViewPage UI.

Reads TV codes that the chart module has already imported into
``stocks.db`` and can paste the selected code to TradingView by attaching
to a user-launched browser via CDP.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
import html as html_lib
from pathlib import Path
import re
import subprocess
import sys
import time

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from gex_suite.shared import config as shared_config
from gex_suite.shared import db
from gex_suite.shared.paths import TRADINGVIEW_LOG_DIR
from .automator import (
    IndicatorLegendOverflowError,
    IndicatorQuotaExceededError,
    LayoutInfo,
    PlaywrightCDPAutomator,
    WeeklyGexSubchartCache,
)
from . import layout_groups as layout_groups_mod
from .browser_paths import find_browser, launch_cdp_browser, wait_cdp_ready
from .groups_tab import LayoutGroupsTab
from .qt_async import AsyncCoroThread
from .run_log import SEVERITY_CSS, TVRunLogWriter, latest_log_path, new_log_path
from .engine import (
    BatchOptions,
    BatchReport,
    BatchResultItem,
    WorkItem,
    batch_options_from_config,
    compute_target_mondays,
)
from . import quote_source as _quote_source
from . import symbol_resolve as _symbol_resolve
from .symbol_resolve import (  # 正本在 symbol_resolve.py；舊名供既有引用
    FUTURES_ALIAS_MAP as _FUTURES_ALIAS_MAP,
    FUTURES_DEFAULT_MODE as _FUTURES_DEFAULT_MODE,
)

_DAY_ORDER = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
_DAY_ABBR = {
    "Monday": "一",
    "Tuesday": "二",
    "Wednesday": "三",
    "Thursday": "四",
    "Friday": "五",
}

# _FUTURES_ALIAS_MAP／_FUTURES_DEFAULT_MODE 正本已搬到 symbol_resolve.py（GUI／CLI／
# gex-chain 共用的 symbol → DB ticker 解析規則，含「1!」尾碼隱含 alias）。

_FUTURES_START_TIME = "18:00"

# Layout-name markers (English, case-insensitive substring match).
# Multiple aliases per mode supported — pick whichever feels natural in your layout name.
_LAYOUT_MODE_MARKERS: dict[str, tuple[str, ...]] = {
    "futures": ("[futures]", "[future]", "[fut]"),
    "equity":  ("[equity]", "[etf]", "[eq]"),
    "index":   ("[index]", "[idx]", "[ix]"),
}

_PREVIEW_COL_CHART_URL = 1
# Narrow columns clip the left side of long URLs; keep this small so "…/chart/<id>/" tail stays visible.
_PREVIEW_URL_DISPLAY_MAX = 36


def datetime_now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


class _PhaseBScanThread(QThread):
    """Runs ``_phase_b_scan_flow`` on a dedicated event loop so the UI stays responsive."""

    succeeded = Signal(object)
    failed = Signal(object)

    def __init__(self, page: "TradingViewPage", opts: BatchOptions) -> None:
        super().__init__(page)
        self._page = page
        self._opts = opts

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            report = loop.run_until_complete(self._page._phase_b_scan_flow(self._opts))
            self.succeeded.emit(report)
        except BaseException as exc:  # noqa: BLE001
            self.failed.emit(exc)
        finally:
            loop.close()
            asyncio.set_event_loop(None)


_AsyncCoroThread = AsyncCoroThread


class TradingViewPage(QWidget):
    """Main TradingView helper page（批次 GEX 與手動檢視／複製 TV code）。"""

    _marshal_log = Signal(str)
    _marshal_event = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._marshal_log.connect(self._exec_log_main_thread)
        self._marshal_event.connect(self._log_event_main_thread)
        db.init_db()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(15, 15, 15, 15)

        tabs = QTabWidget()
        outer.addWidget(tabs, 1)

        # ----- Tab: 批次（版面／子圖） -----
        tab_batch = QWidget()
        batch_root = QVBoxLayout(tab_batch)
        batch_root.setContentsMargins(8, 8, 8, 8)

        grp_opts = QGroupBox("批次範圍與選項")
        go = QVBoxLayout(grp_opts)
        row_weeks = QHBoxLayout()
        row_weeks.addWidget(QLabel("週期："))
        self.cb_phase_weeks = QComboBox()
        self.cb_phase_weeks.addItem("本週", "this_week")
        self.cb_phase_weeks.addItem("最近 4 週", "last_4_weeks")
        self.cb_phase_weeks.setToolTip("要寫入 DB 有資料的週別")
        self.cb_phase_weeks.currentIndexChanged.connect(self._save_tv_prefs)
        row_weeks.addWidget(self.cb_phase_weeks)
        row_weeks.addStretch(1)
        go.addLayout(row_weeks)

        row_layout = QHBoxLayout()
        row_layout.addWidget(QLabel("版面："))
        self.cb_layout_scope = QComboBox()
        self.cb_layout_scope.addItem("全部 layouts", "all")
        self.cb_layout_scope.addItem("僅目前版面", "active")
        self.cb_layout_scope.currentIndexChanged.connect(self._save_tv_prefs)
        row_layout.addWidget(self.cb_layout_scope)
        row_layout.addStretch(1)
        go.addLayout(row_layout)

        row_tscope = QHBoxLayout()
        row_tscope.addWidget(QLabel("Ticker："))
        self.cb_ticker_scope = QComboBox()
        self.cb_ticker_scope.addItem("所有（由各子圖辨識）", "all")
        self.cb_ticker_scope.addItem("僅指定 ticker", "ticker")
        self.cb_ticker_scope.currentIndexChanged.connect(self._on_ticker_scope_changed)
        self.cb_ticker_scope.currentIndexChanged.connect(self._save_tv_prefs)
        row_tscope.addWidget(self.cb_ticker_scope)
        row_tscope.addStretch(1)
        go.addLayout(row_tscope)

        self.chk_skip_if_has_values = QCheckBox("已有值的天略過（不覆蓋）")
        self.chk_skip_if_has_values.setChecked(True)
        self.chk_skip_if_has_values.stateChanged.connect(self._save_tv_prefs)
        go.addWidget(self.chk_skip_if_has_values)

        self.chk_visibility_preset = QCheckBox("套用 Visibility 預設（關閉日／週／月線）")
        self.chk_visibility_preset.setChecked(True)
        self.chk_visibility_preset.stateChanged.connect(self._save_tv_prefs)
        go.addWidget(self.chk_visibility_preset)

        self.chk_organize_indicators = QCheckBox("寫入前先刪除過期 GEX 指標（近四週視窗外）並修正週期不符")
        self.chk_organize_indicators.setToolTip(
            "刪除週起始早於近四週視窗的 Daily & Weekly GEX、同週重複的指標；\n"
            "既有指標起始日與目前規則不符（例：期貨應為週日卻是週一）時，"
            "原地改成正確起始日再補缺的天（保留已填值與 TO FUTURE）。"
        )
        self.chk_organize_indicators.setChecked(False)
        self.chk_organize_indicators.stateChanged.connect(self._save_tv_prefs)
        go.addWidget(self.chk_organize_indicators)

        row_quote = QHBoxLayout()
        row_quote.addWidget(QLabel("期貨 Ratio/Offset 報價源："))
        self.cb_futures_quote_source = QComboBox()
        self.cb_futures_quote_source.addItem("yfinance（US RTH 內準確；盤外會 skip）", "yfinance")
        self.cb_futures_quote_source.addItem("tv_legend（24/5；盤外用，會短暫開 tab）", "tv_legend")
        self.cb_futures_quote_source.setToolTip(
            "ES1!/NQ1!/RTY1! 子圖的 TO FUTURE 欄位用哪個來源算 ratio/offset。\n"
            "yfinance：直接 Python 抓 Yahoo；^GSPC/QQQ/IWM 只在 US RTH 更新，盤外會 freshness 失敗。\n"
            "tv_legend：在 CDP 內開暫存 tab 讀 FOREXCOM:SPX500 等 24/5 即時價，盤外也準。"
        )
        self.cb_futures_quote_source.currentIndexChanged.connect(self._save_tv_prefs)
        row_quote.addWidget(self.cb_futures_quote_source)
        row_quote.addStretch(1)
        go.addLayout(row_quote)

        batch_root.addWidget(grp_opts)

        row_launch = QHBoxLayout()
        row_launch.addWidget(QLabel("瀏覽器："))
        self.radio_chrome = QRadioButton("Chrome")
        self.radio_brave = QRadioButton("Brave")
        self.radio_chrome.setChecked(True)
        self._browser_group = QButtonGroup(self)
        self._browser_group.addButton(self.radio_chrome)
        self._browser_group.addButton(self.radio_brave)
        self.radio_chrome.toggled.connect(self._save_tv_prefs)
        self.radio_brave.toggled.connect(self._save_tv_prefs)
        row_launch.addWidget(self.radio_chrome)
        row_launch.addWidget(self.radio_brave)
        self.b_launch_tv = QPushButton("啟動 Chrome／Brave（9222）")
        self.b_launch_tv.setToolTip("以 --remote-debugging-port=9222 啟動並開啟 TradingView")
        self.b_launch_tv.clicked.connect(self._on_launch_browser_9222)
        row_launch.addWidget(self.b_launch_tv)
        row_launch.addStretch(1)
        batch_root.addLayout(row_launch)

        grp_run = QGroupBox("動作")
        gr = QVBoxLayout(grp_run)
        row_btn1 = QHBoxLayout()
        self.b_phase_b = QPushButton("開始執行")
        self.b_phase_b.setToolTip("依「版面」與其他選項掃描並寫入 Daily & Weekly GEX（背景執行，可停止）")
        self.b_phase_b.clicked.connect(self._on_phase_b_scan)
        self.b_phase_b.setStyleSheet(
            "QPushButton { background-color: #238636; color: #ffffff; padding: 8px 14px; "
            "font-weight: 600; border-radius: 4px; border: 1px solid #2ea043; }"
            "QPushButton:hover:!disabled { background-color: #2ea043; }"
            "QPushButton:disabled { background-color: #3d444d; color: #8b949e; border-color: #444c56; }"
        )
        row_btn1.addWidget(self.b_phase_b, 1)

        self.b_stop = QPushButton("Stop")
        self.b_stop.setToolTip("中止目前的批次掃描（在下一個可中斷點停止）")
        self.b_stop.setEnabled(False)
        self.b_stop.clicked.connect(self._on_stop_batch_scan)
        self.b_stop.setStyleSheet(
            "QPushButton { background-color: #a02929; color: #ffffff; padding: 8px 14px; "
            "font-weight: 600; border-radius: 4px; border: 1px solid #c93c37; }"
            "QPushButton:hover:!disabled { background-color: #c93c37; }"
            "QPushButton:disabled { background-color: #3d444d; color: #8b949e; border-color: #444c56; }"
        )
        row_btn1.addWidget(self.b_stop)
        gr.addLayout(row_btn1)

        row_btn2 = QHBoxLayout()
        self.b_phase_b_preview = QPushButton("預覽將變更項目")
        self.b_phase_b_preview.setToolTip(
            "與「開始執行」相同流程掃描子圖與指標，但不寫入欄位、不刪過期指標、不儲存版面；結果顯示於下方表格"
        )
        self.b_phase_b_preview.clicked.connect(self._on_phase_b_preview)
        row_btn2.addWidget(self.b_phase_b_preview)

        self.b_phase_b_cleanup = QPushButton("整理：刪除過期 GEX 指標")
        self.b_phase_b_cleanup.setToolTip("刪除週起始早於近四週視窗的 Daily & Weekly GEX（不新增、不重填）")
        self.b_phase_b_cleanup.clicked.connect(self._on_phase_b_cleanup)
        row_btn2.addWidget(self.b_phase_b_cleanup)

        self.b_open_log = QPushButton("🔍 開啟最新 log")
        self.b_open_log.setToolTip("用瀏覽器開啟本次（或最近一次）執行的完整 HTML log")
        self.b_open_log.setEnabled(False)
        self.b_open_log.clicked.connect(self._on_open_latest_log)
        row_btn2.addWidget(self.b_open_log)
        row_btn2.addStretch(1)
        gr.addLayout(row_btn2)
        batch_root.addWidget(grp_run)

        self.preview_table = QTableWidget(0, 7)
        self.preview_table.setHorizontalHeaderLabels(
            ["版面", "圖表 URL", "子圖#", "圖上商品", "DB ticker", "週一起", "將填入／缺資料"]
        )
        self.preview_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.preview_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.preview_table.setTextElideMode(Qt.ElideNone)
        self.preview_table.setWordWrap(False)
        self.preview_table.setMaximumHeight(220)
        self.preview_table.setToolTip("「預覽將變更項目」執行後更新；圖表 URL 欄為尾端省略，滑鼠懸停可看完整網址。")
        preview_bar = QHBoxLayout()
        preview_bar.addWidget(QLabel("預覽表（僅預覽按鈕會填入）"))
        preview_bar.addStretch(1)
        self.b_open_preview_chart_url = QPushButton("開啟選取列之圖表 URL")
        self.b_open_preview_chart_url.setToolTip(
            "在已連線的 CDP（預設 127.0.0.1:9222）瀏覽器中開啟選取列的圖表網址；"
            "首個網址用目前分頁，其餘各開新分頁（可按住 Ctrl 多選）"
        )
        self.b_open_preview_chart_url.clicked.connect(self._on_open_preview_selected_chart_urls)
        preview_bar.addWidget(self.b_open_preview_chart_url)
        batch_root.addLayout(preview_bar)
        batch_root.addWidget(self.preview_table)

        tabs.addTab(tab_batch, "批次與整理")

        # ----- Tab: 手動 -----
        tab_manual = QWidget()
        man = QVBoxLayout(tab_manual)
        man.setContentsMargins(8, 8, 8, 8)

        top = QHBoxLayout()
        top.addWidget(QLabel("Ticker："))
        self.cb_ticker = QComboBox()
        self.cb_ticker.setEditable(True)
        self.cb_ticker.currentTextChanged.connect(self._on_ticker_changed)
        top.addWidget(self.cb_ticker, 1)
        b_reload = QPushButton("從 DB 重新載入 ticker")
        b_reload.clicked.connect(self._reload_tickers)
        top.addWidget(b_reload)
        man.addLayout(top)

        split = QSplitter(Qt.Horizontal)
        left = QGroupBox("歷史 TV Codes（同一 ticker）")
        l = QVBoxLayout(left)
        self.list_history = QListWidget()
        self.list_history.itemSelectionChanged.connect(self._on_history_selected)
        l.addWidget(self.list_history, 1)
        split.addWidget(left)

        right = QGroupBox("TV Code（可編輯）")
        r = QVBoxLayout(right)
        self.editor = QPlainTextEdit()
        self.editor.setFont(QFont("Consolas", 11))
        r.addWidget(self.editor, 1)
        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([320, 720])
        man.addWidget(split, 1)

        man_ar = QHBoxLayout()
        b_copy = QPushButton("複製到剪貼簿")
        b_copy.clicked.connect(self._copy_to_clipboard)
        man_ar.addWidget(b_copy)
        man_ar.addStretch(1)
        man.addLayout(man_ar)

        hint = QLabel(
            "請以已登入帳號啟動瀏覽器（遠端除錯埠 9222，見「批次與整理」分頁）。"
            "此分頁可檢視／複製 DB 內的 TV code；寫入圖表請使用「批次與整理」。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#888; font-size:11px;")
        man.addWidget(hint)

        tabs.addTab(tab_manual, "手動貼上")

        # ----- Tab: 版面分組 -----
        self.tab_groups = LayoutGroupsTab(log_fn=self._exec_log, parent=self)
        tabs.addTab(self.tab_groups, "版面分組")

        # ----- Shared status / progress / log -----
        self.lbl_status = QLabel(
            "請先以 --remote-debugging-port=9222 啟動已登入的 TradingView 瀏覽器。"
        )
        self.lbl_status.setStyleSheet("color:#7FB3FF;")
        self.lbl_status.setWordWrap(True)
        outer.addWidget(self.lbl_status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        outer.addWidget(self.progress)

        outer.addWidget(QLabel("執行紀錄（精簡）"))
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(160)
        self.log_box.setAcceptRichText(True)
        self.log_box.setPlaceholderText("每次執行會清空並只保留版面、URL、ticker、更新／新增／刪除等摘要…")
        # 暗主題等寬字 + 防止累積過慢
        self.log_box.setStyleSheet(
            "QTextEdit { background-color: #0d1117; color: #e6edf3; "
            "font-family: 'SF Mono', 'Menlo', monospace; font-size: 12px; }"
        )
        self.log_box.document().setMaximumBlockCount(2000)
        outer.addWidget(self.log_box)

        self._reload_tickers()
        self._last_phase_b_symbols: list[str] = []
        self._last_phase_b_matched_subcharts: int = 0
        self._last_phase_b_layouts: list[str] = []
        self._last_phase_b_layout_list_degraded: bool = False
        self.cb_ticker.currentTextChanged.connect(self._save_tv_prefs)
        self._load_tv_prefs()
        self._on_ticker_scope_changed()

        # 無人值守（CLI）專用的瀏覽器 watchdog hooks。GUI 不設定 → 行為不變。
        # _browser_kill：砍掉 CDP port 上的瀏覽器行程（半死時讓阻塞中的
        # playwright 呼叫立刻拋錯解除阻塞）；_browser_respawn：砍掉＋冷啟＋等
        # ws 可用（回 bool）。兩者都是同步函式，流程內用 asyncio.to_thread 呼叫。
        self._browser_kill = None
        self._browser_respawn = None
        self._watchdog_stall_seconds = 300
        self._phase_b_respawn_count = 0

        self._cancel_batch_scan = False
        self._scan_thread: _PhaseBScanThread | None = None
        self._preview_thread: _AsyncCoroThread | None = None
        self._cleanup_thread: _AsyncCoroThread | None = None
        self._open_urls_thread: _AsyncCoroThread | None = None

        # Run-log state
        self._run_log_writer: TVRunLogWriter | None = None
        self._latest_log_path: Path | None = None
        # Pre-populate "open latest" pointer from prior session if available
        existing = latest_log_path(TRADINGVIEW_LOG_DIR)
        if existing is not None:
            self._latest_log_path = existing
            if hasattr(self, "b_open_log"):
                self.b_open_log.setEnabled(True)

    # ---------- 執行紀錄（產品向精簡） ----------
    _SEVERITY_BY_TAG_PREFIX: tuple[tuple[str, str], ...] = (
        # Order matters: longer / more specific prefixes first.
        ("【完成】", "done"),
        ("【摘要】", "summary"),
        ("【預覽", "preview"),
        ("【已停止】", "stop"),
        ("【中止】", "stop"),
        ("【Stop】", "stop"),
        ("【略過", "skip"),
        ("【失敗", "error"),
        ("【整理失敗", "error"),
        ("【清理失敗", "error"),
        ("【批次失敗】", "error"),
        ("【警告】", "warn"),
        ("【注意", "warn"),
        ("【遮罩", "warn"),
        ("【重試後成功】", "done"),
        ("【已儲存版面】", "done"),
        ("【刪除過期指標】", "info"),
        ("【清理｜寫入前】", "info"),
    )

    def _exec_log_clear(self) -> None:
        self.log_box.clear()

    def _exec_log(self, message: str) -> None:
        if QThread.currentThread() is not self.thread():
            self._marshal_log.emit(message)
            return
        self._exec_log_main_thread(message)

    def _exec_log_main_thread(self, message: str) -> None:
        """Free-form fallback. Routes through the structured dispatcher.

        Used by existing call sites that pass a complete multi-line string.
        Detects the leading `【…】` sentinel to colour the UI line and writes
        the full original text to the disk log as detail.
        """
        text = (message or "").rstrip()
        if not text:
            QApplication.processEvents()
            return
        self._dispatch_freeform(text)
        QApplication.processEvents()

    def _infer_severity(self, first_line: str) -> tuple[str, str]:
        """Return ``(severity, tag)`` from a leading `【…】` sentinel.

        ``tag`` is the bracket content (without the `【】`); empty if no sentinel.
        """
        m = re.match(r"^【([^】]+)】", first_line)
        tag = m.group(1) if m else ""
        for prefix, sev in self._SEVERITY_BY_TAG_PREFIX:
            if first_line.startswith(prefix):
                return sev, tag
        return ("info", tag)

    def _dispatch_freeform(self, text: str) -> None:
        """Render a free-form message (potentially multi-line) as one UI line
        + write the full text as a disk event."""
        lines = text.splitlines()
        first = lines[0] if lines else ""
        rest = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        severity, tag = self._infer_severity(first)

        # UI: collapse to one line — keep first line as-is (it already carries
        # the 【…】sentinel); reason / detail goes only to disk.
        ui_line = first.strip()
        self._append_ui_line(severity, ui_line, is_raw=True)

        # Disk: write the full original text so detail is preserved.
        if self._run_log_writer is not None:
            try:
                # If there is a 【…】 prefix, strip it from msg to avoid double-prefix.
                if tag and first.startswith(f"【{tag}】"):
                    msg = first[len(f"【{tag}】"):].lstrip()
                else:
                    msg = first
                self._run_log_writer.event(
                    severity=severity,
                    tag=tag or "info",
                    text=msg,
                    detail=rest or None,
                )
            except Exception:
                pass  # never let logging break the batch

    def _append_ui_line(
        self,
        severity: str,
        body: str,
        *,
        is_raw: bool = False,
    ) -> None:
        """Append one HTML-coloured line to log_box.

        ``is_raw=True`` means *body* already contains the 【…】 prefix; the
        method splits it off so the tag can be coloured independently. When
        ``is_raw=False`` the caller is the structured API and supplies the
        tag separately via ``_append_ui_structured``.
        """
        color = SEVERITY_CSS.get(severity, SEVERITY_CSS["info"])
        body_esc = html_lib.escape(body, quote=False)
        if is_raw:
            m = re.match(r"^【([^】]+)】\s*(.*)$", body)
            if m:
                tag = html_lib.escape(m.group(1), quote=False)
                msg = html_lib.escape(m.group(2), quote=False)
                line = (
                    f"<span style=\"color:#6e7681\">[{datetime_now_hms()}]</span> "
                    f"<span style=\"color:{color};font-weight:600\">【{tag}】</span> "
                    f"<span>{msg}</span>"
                )
            else:
                line = (
                    f"<span style=\"color:#6e7681\">[{datetime_now_hms()}]</span> "
                    f"<span>{body_esc}</span>"
                )
        else:
            # body is already pre-formatted by caller
            line = body
        self.log_box.append(line)

    def _log_event(
        self,
        severity: str,
        tag: str,
        text: str,
        *,
        layout: str | None = None,
        subchart: int | None = None,
        ticker: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Structured log event. Single coloured line in UI + full disk write.

        Thread-safe: from a worker thread, marshals the payload (preserving
        all structured fields) via ``_marshal_event``.
        """
        payload = {
            "severity": severity,
            "tag": tag,
            "text": text,
            "layout": layout,
            "subchart": subchart,
            "ticker": ticker,
            "detail": detail,
        }
        if QThread.currentThread() is not self.thread():
            self._marshal_event.emit(payload)
            return
        self._log_event_main_thread(payload)

    def _log_event_main_thread(self, payload: dict) -> None:
        if payload.get("tag") == "__begin_layout__":
            self._handle_begin_layout(payload)
            return
        if payload.get("tag") == "__layout_header__":
            self._emit_layout_header(
                name=payload.get("layout") or payload.get("text") or "",
                mode=payload.get("_layout_mode"),
                url=payload.get("_layout_url"),
                subchart_count=payload.get("_layout_subchart_count"),
            )
            return
        if payload.get("tag") == "__set_layout_total__":
            self._handle_set_layout_total(payload)
            return
        severity = payload.get("severity") or "info"
        tag = payload.get("tag") or "info"
        text = payload.get("text") or ""
        subchart = payload.get("subchart")
        ticker = payload.get("ticker")
        detail = payload.get("detail")

        color = SEVERITY_CSS.get(severity, SEVERITY_CSS["info"])
        sub_html = ""
        if subchart is not None or ticker:
            bits = []
            if subchart is not None:
                bits.append(f"#{subchart}")
            if ticker:
                bits.append(html_lib.escape(str(ticker), quote=False))
            sub_html = f" <span style=\"color:#8b949e\">{' '.join(bits)}</span>"
        line = (
            f"<span style=\"color:#6e7681\">[{datetime_now_hms()}]</span> "
            f"<span style=\"color:{color};font-weight:600\">"
            f"【{html_lib.escape(tag, quote=False)}】</span>"
            f"{sub_html} "
            f"<span>{html_lib.escape(text, quote=False)}</span>"
        )
        self.log_box.append(line)
        QApplication.processEvents()

        if self._run_log_writer is not None:
            try:
                self._run_log_writer.event(
                    severity=severity,
                    tag=tag,
                    text=text,
                    subchart=subchart,
                    ticker=ticker,
                    detail=detail,
                )
            except Exception:
                pass

    # ---------- run-log lifecycle ----------
    def _begin_run_log(self, kind: str, *, title_suffix: str = "") -> None:
        """Open a new disk log file and enable the open-latest button."""
        try:
            TRADINGVIEW_LOG_DIR.mkdir(parents=True, exist_ok=True)
            path = new_log_path(TRADINGVIEW_LOG_DIR, kind)
            title = f"TradingView Run Log — {kind}"
            if title_suffix:
                title = f"{title} ({title_suffix})"
            writer = TVRunLogWriter(path, title)
            writer.open()
            self._run_log_writer = writer
            self._latest_log_path = path
            if hasattr(self, "b_open_log"):
                self.b_open_log.setEnabled(True)
        except Exception:
            self._run_log_writer = None  # disk log is best-effort

    def _end_run_log(self, summary: dict | None = None) -> None:
        """Close current writer (no-op if not open)."""
        writer = self._run_log_writer
        self._run_log_writer = None
        if writer is None:
            return
        try:
            writer.close(summary)
        except Exception:
            pass

    def _set_layout_total_in_log(self, total: int) -> None:
        """Record total layouts intended to scan; rendered in top summary."""
        payload = {
            "severity": "info",
            "tag": "__set_layout_total__",
            "text": "",
            "layout": None,
            "subchart": None,
            "ticker": None,
            "detail": None,
            "_layout_total": int(total),
        }
        if QThread.currentThread() is not self.thread():
            self._marshal_event.emit(payload)
            return
        self._handle_set_layout_total(payload)

    def _handle_set_layout_total(self, payload: dict) -> None:
        if self._run_log_writer is None:
            return
        try:
            self._run_log_writer.set_layout_total(int(payload.get("_layout_total") or 0))
        except Exception:
            pass

    def _emit_layout_header(
        self,
        *,
        name: str,
        mode: str | None = None,
        url: str | None = None,
        subchart_count: int | None = None,
    ) -> None:
        """One-line UI header + open a new <details> block in disk log."""
        if QThread.currentThread() is not self.thread():
            payload = {
                "severity": "info",
                "tag": "__layout_header__",
                "text": name or "",
                "layout": name,
                "subchart": None,
                "ticker": None,
                "detail": None,
                "_layout_mode": mode,
                "_layout_url": url,
                "_layout_subchart_count": subchart_count,
            }
            self._marshal_event.emit(payload)
            return
        # UI line
        parts = [f"▸ 版面「{html_lib.escape(name or '', quote=False)}」"]
        if mode:
            parts.append(html_lib.escape(mode, quote=False))
        if url:
            parts.append(f"<span style=\"color:#6e7681\">{html_lib.escape(url, quote=False)}</span>")
        if subchart_count is not None:
            parts.append(f"子圖 {int(subchart_count)}")
        line = (
            f"<span style=\"color:#6e7681\">[{datetime_now_hms()}]</span> "
            f"<span style=\"color:#79c0ff;font-weight:600\">{parts[0]}</span>"
            + ("　" + "　".join(parts[1:]) if len(parts) > 1 else "")
        )
        self.log_box.append(line)
        QApplication.processEvents()
        # Disk: open a new <details> block
        if self._run_log_writer is not None:
            try:
                self._run_log_writer.begin_layout(
                    name, mode=mode, url=url, subchart_count=subchart_count
                )
            except Exception:
                pass

    def _begin_layout_in_log(
        self,
        name: str,
        *,
        mode: str | None = None,
        url: str | None = None,
        subchart_count: int | None = None,
    ) -> None:
        # Marshalled through the same channel as events to avoid touching the
        # writer from a worker thread.
        payload = {
            "severity": "info",
            "tag": "__begin_layout__",
            "text": name or "",
            "layout": name,
            "subchart": None,
            "ticker": None,
            "detail": None,
            "_layout_mode": mode,
            "_layout_url": url,
            "_layout_subchart_count": subchart_count,
        }
        if QThread.currentThread() is not self.thread():
            self._marshal_event.emit(payload)
            return
        self._handle_begin_layout(payload)

    def _handle_begin_layout(self, payload: dict) -> None:
        if self._run_log_writer is None:
            return
        try:
            self._run_log_writer.begin_layout(
                payload.get("layout") or payload.get("text") or "",
                mode=payload.get("_layout_mode"),
                url=payload.get("_layout_url"),
                subchart_count=payload.get("_layout_subchart_count"),
            )
        except Exception:
            pass

    # ---------- open-latest-log handler ----------
    def _on_open_latest_log(self) -> None:
        path = self._latest_log_path
        if path is None or not Path(path).exists():
            # Try a fresh scan in case the writer dir gained a file from another run.
            path = latest_log_path(TRADINGVIEW_LOG_DIR)
            if path is None:
                QMessageBox.information(
                    self,
                    "尚無 log",
                    "目前還沒有任何執行紀錄。\n跑一次「開始執行」、「預覽」或「整理」後再試。",
                )
                return
            self._latest_log_path = path
        try:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        except Exception:
            try:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(path)])
            except Exception as exc:
                QMessageBox.warning(self, "無法開啟 log", f"{exc}")

    def _batch_should_stop(self) -> bool:
        return bool(self._cancel_batch_scan)

    @staticmethod
    def _abbr_weekday_labels(days: list[str]) -> str:
        if not days:
            return "—"
        return "、".join(_DAY_ABBR.get(d, d[:3]) for d in days)

    @staticmethod
    def _missing_weekday_labels(codes: dict[str, str | None]) -> str:
        missing = [d for d in _DAY_ORDER if not (codes.get(d) or "").strip()]
        if not missing:
            return ""
        return "尚缺 DB：" + "、".join(_DAY_ABBR[d] for d in missing)

    @staticmethod
    def _preview_item_is_actionable(item: WorkItem) -> bool:
        ps = (item.preview_status or "").strip()
        if not ps:
            return True
        if ps.startswith("略過"):
            return False
        return True

    @staticmethod
    def _format_url_cell_elide_tail(url: str, max_len: int = _PREVIEW_URL_DISPLAY_MAX) -> str:
        """Prefer keeping '/chart/<id>' tail visible in narrow table cells."""
        u = (url or "").strip()
        if not u:
            return "—"
        marker = "/chart/"
        pos = u.lower().rfind(marker)
        if pos >= 0:
            tail = u[pos:]
            if len(tail) + 3 <= max_len:
                return "..." + tail
        if len(u) <= max_len:
            return u
        keep = max(12, max_len - 3)
        return "..." + u[-keep:]

    def _on_open_preview_selected_chart_urls(self) -> None:
        sel = self.preview_table.selectionModel()
        if sel is None or not sel.hasSelection():
            QMessageBox.information(self, "未選取", "請先在預覽表中選取一列或多列。")
            return
        rows = sorted({ix.row() for ix in sel.selectedIndexes()})
        seen: set[str] = set()
        urls: list[str] = []
        for r in rows:
            item = self.preview_table.item(r, _PREVIEW_COL_CHART_URL)
            if item is None:
                continue
            raw = str(item.data(Qt.UserRole) or "").strip()
            low = raw.lower()
            if not raw or not (low.startswith("http://") or low.startswith("https://")):
                continue
            if raw in seen:
                continue
            seen.add(raw)
            urls.append(raw)
        if not urls:
            QMessageBox.information(self, "無 URL", "選取列沒有可開啟的 http(s) 圖表網址。")
            return
        cfg = shared_config.load_tradingview_config()
        cdp_url = str(cfg.get("cdp_url") or "http://127.0.0.1:9222").strip()
        thread = _AsyncCoroThread(
            self,
            lambda: self._open_preview_chart_urls_via_cdp(cdp_url, urls),
        )
        thread.failed.connect(lambda exc, u=cdp_url: self._on_open_preview_failed(u, exc))
        thread.finished.connect(thread.deleteLater)
        self._open_urls_thread = thread
        thread.start()

    def _on_open_preview_failed(self, cdp_url: str, exc: BaseException) -> None:
        QMessageBox.warning(
            self,
            "CDP 開啟失敗",
            f"無法透過 {cdp_url} 在已啟動的瀏覽器中開啟網址。\n"
            f"請確認已用遠端除錯埠啟動 TradingView，且設定檔 cdp_url 正確。\n\n錯誤：{exc}",
        )

    async def _open_preview_chart_urls_via_cdp(self, cdp_url: str, urls: list[str]) -> None:
        automator = PlaywrightCDPAutomator(cdp_url=cdp_url)
        try:
            await automator.open_chart_urls_via_cdp(urls)
        finally:
            await automator.close()

    def _populate_preview_table(self, items: list[WorkItem]) -> None:
        self.preview_table.setRowCount(0)
        for it in items:
            row = self.preview_table.rowCount()
            self.preview_table.insertRow(row)
            ps = (it.preview_status or "").strip()
            if ps.startswith(("略過", "失敗")):
                fill_cell = ps
            elif ps.startswith("預覽："):
                # Do not prefix ``available_days`` here: that lists every DB-backed day for the
                # week, while log / preview_status use chart-vs-DB (e.g. cache) to show only
                # days that would actually be written — prefixing both misled users (e.g. 一~五
                # vs 執行將填 四、五).
                miss_txt = self._missing_weekday_labels(it.codes)
                fill_cell = f"{ps}　{miss_txt}".strip() if miss_txt else ps
            else:
                fill_txt = self._abbr_weekday_labels(it.available_days)
                miss_txt = self._missing_weekday_labels(it.codes)
                fill_cell = f"{fill_txt}　{miss_txt}".strip() if miss_txt else fill_txt
                if ps:
                    fill_cell = f"{fill_cell}　{ps}".strip()

            self.preview_table.setItem(
                row, 0, QTableWidgetItem(it.layout_name or it.layout_id or "—")
            )
            url_full = (it.chart_url or "").strip()
            if url_full:
                url_item = QTableWidgetItem(self._format_url_cell_elide_tail(url_full))
                url_item.setData(Qt.UserRole, url_full)
                url_item.setToolTip(url_full)
                url_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            else:
                url_item = QTableWidgetItem("—")
            self.preview_table.setItem(row, _PREVIEW_COL_CHART_URL, url_item)

            self.preview_table.setItem(
                row, 2, QTableWidgetItem(str(it.subchart_index) if it.subchart_index is not None else "—")
            )
            self.preview_table.setItem(row, 3, QTableWidgetItem(it.subchart_symbol or "—"))
            self.preview_table.setItem(row, 4, QTableWidgetItem(it.ticker))
            self.preview_table.setItem(row, 5, QTableWidgetItem(it.monday.isoformat()))
            self.preview_table.setItem(row, 6, QTableWidgetItem(fill_cell))

    @staticmethod
    def _format_batch_report_exec(report: BatchReport) -> str:
        if report.total == 0:
            return "【摘要】沒有執行任何子項目（0 筆）。"
        lines = [
            f"【摘要】成功 {report.done}／略過 {report.skipped}／失敗 {report.failed}（合計 {report.total} 筆）"
        ]
        shown = 0
        for ri in report.items:
            if ri.status != "failed":
                continue
            it = ri.item
            layout = it.layout_name or it.layout_id or "—"
            url = it.chart_url or "—"
            msg = (ri.message or "").strip().replace("\n", " ")
            if len(msg) > 160:
                msg = msg[:157] + "…"
            sub_n = it.subchart_index if it.subchart_index is not None else "—"
            lines.append(
                f"  失敗｜版面={layout} URL={url} 子圖#={sub_n} "
                f"ticker={it.ticker} 週一起={it.monday}：{msg}"
            )
            shown += 1
            if shown >= 8:
                rest = sum(1 for x in report.items if x.status == "failed") - shown
                if rest > 0:
                    lines.append(f"  …其餘失敗 {rest} 筆（請看狀態列或重跑單筆）")
                break
        return "\n".join(lines)

    # ---------- DB <-> UI ----------
    def _reload_tickers(self) -> None:
        current = self.cb_ticker.currentText().strip()
        rows = db.fetch_tv_codes()  # (ticker, date, code)
        tickers = sorted({r[0] for r in rows})
        self.cb_ticker.blockSignals(True)
        self.cb_ticker.clear()
        self.cb_ticker.addItems(tickers)
        self.cb_ticker.blockSignals(False)
        if current:
            idx = self.cb_ticker.findText(current)
            if idx >= 0:
                self.cb_ticker.setCurrentIndex(idx)
        self._on_ticker_changed(self.cb_ticker.currentText())

    def _on_ticker_changed(self, ticker: str) -> None:
        self.list_history.clear()
        if not ticker:
            self.editor.clear()
            return
        rows = db.fetch_tv_codes(ticker.strip())
        for _t, date, code in rows:
            item = QListWidgetItem(date)
            item.setData(Qt.UserRole, code)
            self.list_history.addItem(item)
        if self.list_history.count():
            self.list_history.setCurrentRow(0)

    def _load_tv_prefs(self) -> None:
        cfg = shared_config.load_tradingview_config()
        weeks_mode = str(cfg.get("weeks_mode") or "this_week")
        idx = self.cb_phase_weeks.findData(weeks_mode)
        if idx >= 0:
            self.cb_phase_weeks.setCurrentIndex(idx)
        layout_scope = str(cfg.get("layout_scope") or "all")
        layout_idx = self.cb_layout_scope.findData(layout_scope)
        if layout_idx >= 0:
            self.cb_layout_scope.setCurrentIndex(layout_idx)
        ticker_scope = str(cfg.get("ticker_scope") or "all")
        ticker_idx = self.cb_ticker_scope.findData(ticker_scope)
        if ticker_idx >= 0:
            self.cb_ticker_scope.setCurrentIndex(ticker_idx)
        self.chk_skip_if_has_values.setChecked(bool(cfg.get("skip_filled_days", True)))
        self.chk_visibility_preset.setChecked(bool(cfg.get("apply_visibility_preset", True)))
        self.chk_organize_indicators.setChecked(bool(cfg.get("organize_indicators", False)))
        quote_src = str(cfg.get("futures_quote_source") or "yfinance").strip() or "yfinance"
        q_idx = self.cb_futures_quote_source.findData(quote_src)
        if q_idx >= 0:
            self.cb_futures_quote_source.setCurrentIndex(q_idx)
        if str(cfg.get("browser") or "chrome").strip().lower() == "brave":
            self.radio_brave.setChecked(True)
        else:
            self.radio_chrome.setChecked(True)
        pref_ticker = str(cfg.get("ticker") or "").strip().upper()
        if pref_ticker:
            i = self.cb_ticker.findText(pref_ticker)
            if i >= 0:
                self.cb_ticker.setCurrentIndex(i)
            else:
                self.cb_ticker.setEditText(pref_ticker)

    def _ui_tv_settings(self) -> dict:
        """The GUI controls as auto_paste_config.json keys — what gets saved, and
        what a GUI run overlays on the saved config (same keys the CLI reads)."""
        return {
            "weeks_mode": str(self.cb_phase_weeks.currentData() or "this_week"),
            "layout_scope": str(self.cb_layout_scope.currentData() or "all"),
            "ticker_scope": str(self.cb_ticker_scope.currentData() or "all"),
            "skip_filled_days": self.chk_skip_if_has_values.isChecked(),
            "apply_visibility_preset": self.chk_visibility_preset.isChecked(),
            "organize_indicators": self.chk_organize_indicators.isChecked(),
            "browser": "brave" if self.radio_brave.isChecked() else "chrome",
            "ticker": self.cb_ticker.currentText().strip().upper(),
            "futures_quote_source": str(
                self.cb_futures_quote_source.currentData() or "yfinance"
            ),
        }

    def _save_tv_prefs(self, *_args) -> None:
        shared_config.save_tradingview_config(self._ui_tv_settings())

    def _is_specific_ticker_mode(self) -> bool:
        return str(self.cb_ticker_scope.currentData() or "all") == "ticker"

    def _on_ticker_scope_changed(self, *_args) -> None:
        self.cb_ticker.setEnabled(self._is_specific_ticker_mode())

    def _on_history_selected(self) -> None:
        items = self.list_history.selectedItems()
        if not items:
            return
        code = items[0].data(Qt.UserRole) or ""
        self.editor.setPlainText(str(code))

    # ---------- Actions ----------
    def _on_launch_browser_9222(self) -> None:
        browser_type = "brave" if self.radio_brave.isChecked() else "chrome"
        app_name = "Brave" if browser_type == "brave" else "Chrome"
        target_url = "https://tw.tradingview.com/chart/"
        browser_path = find_browser(browser_type)
        if not browser_path:
            manual_cmd = (
                'open -na "Brave Browser" --args --remote-debugging-port=9222 '
                '"https://tw.tradingview.com/chart/"'
                if sys.platform == "darwin" and browser_type == "brave"
                else (
                    'open -na "Google Chrome" --args --remote-debugging-port=9222 '
                    '"https://tw.tradingview.com/chart/"'
                    if sys.platform == "darwin"
                    else f'{browser_type} --remote-debugging-port=9222 "{target_url}"'
                )
            )
            QMessageBox.warning(
                self,
                "找不到瀏覽器",
                f"找不到 {app_name} 可執行檔。\n"
                "請手動啟動：\n"
                f"{manual_cmd}",
            )
            return

        try:
            launch_cdp_browser(browser_type, urls=[target_url])
        except Exception as exc:
            QMessageBox.critical(self, "啟動失敗", f"無法啟動瀏覽器：{exc}")
            self.lbl_status.setText(f"啟動 {app_name} 失敗。")
            self.lbl_status.setStyleSheet("color:#FF6B6B;")
            return

        if wait_cdp_ready(timeout_sec=6.0):
            self.lbl_status.setText(f"已啟動 {app_name}（9222）並開啟 TradingView chart。")
            self.lbl_status.setStyleSheet("color:#2CC985;")
            return

        self.lbl_status.setText(f"{app_name} 已啟動，但 9222 尚未可連線。")
        self.lbl_status.setStyleSheet("color:#FF6B6B;")
        QMessageBox.warning(
            self,
            "9222 未就緒",
            "偵測到瀏覽器啟動，但 CDP 9222 尚未可連線。\n"
            "請先完全關閉所有 Chrome/Brave 視窗後，再按一次本按鈕。",
        )

    def _copy_to_clipboard(self) -> None:
        from PySide6.QtWidgets import QApplication
        text = self.editor.toPlainText()
        QApplication.clipboard().setText(text)
        self.lbl_status.setText("已複製到剪貼簿。")
        self.lbl_status.setStyleSheet("color:#2CC985;")

    def _on_stop_batch_scan(self) -> None:
        self._cancel_batch_scan = True
        self._exec_log("【Stop】已送出停止請求，將在目前步驟完成後結束批次。")

    def _on_phase_b_scan(self) -> None:
        opts = self._build_batch_options()
        if opts is None:
            QMessageBox.warning(self, "缺少 ticker", "請先選擇或輸入 ticker。")
            return
        if self._scan_thread is not None and self._scan_thread.isRunning():
            QMessageBox.information(self, "執行中", "已有批次在背景執行，請等待完成或先按 Stop。")
            return

        self._cancel_batch_scan = False
        self.b_phase_b.setEnabled(False)
        self.b_phase_b_preview.setEnabled(False)
        self.b_phase_b_cleanup.setEnabled(False)
        self.b_stop.setEnabled(True)
        self.progress.setValue(0)
        self._exec_log_clear()
        ticker_for_title = (opts.ticker or "all") if opts.ticker_scope == "ticker" else "all"
        self._begin_run_log("scan", title_suffix=f"ticker={ticker_for_title}")
        if opts.ticker_scope == "all":
            self._exec_log(
                "── 批次執行 ──\n"
                f"  ticker 範圍：{opts.ticker_scope}（由各子圖辨識）\n"
                f"  版面範圍：{opts.layout_scope}｜寫入前先整理過期／週期不符指標："
                f"{'是' if opts.organize_indicators else '否'}"
            )
            self.lbl_status.setText("批次執行中：各子圖辨識 ticker（版面／子圖）…")
        else:
            ticker_label = (opts.ticker or "").strip() or "（未指定）"
            self._exec_log(
                "── 批次執行 ──\n"
                f"  ticker 範圍：{opts.ticker_scope}（目標：{ticker_label}）\n"
                f"  版面範圍：{opts.layout_scope}｜寫入前先整理過期／週期不符指標："
                f"{'是' if opts.organize_indicators else '否'}"
            )
            self.lbl_status.setText(f"批次執行中：{ticker_label}（版面／子圖）…")
        self.lbl_status.setStyleSheet("color:#FFA500;")

        self._scan_thread = _PhaseBScanThread(self, opts)
        self._scan_thread.succeeded.connect(self._on_phase_b_scan_succeeded)
        self._scan_thread.failed.connect(self._on_phase_b_scan_failed)
        self._scan_thread.finished.connect(self._on_phase_b_scan_thread_finished)
        self._scan_thread.start()

    def _on_phase_b_scan_succeeded(self, report: BatchReport) -> None:
        was_cancelled = self._cancel_batch_scan
        if was_cancelled:
            self._exec_log("【已停止】批次已由使用者中止（以下為已執行部分的摘要）。")
        if report.total == 0:
            sample = ", ".join(self._last_phase_b_symbols[:8]) if self._last_phase_b_symbols else "(無)"
            if self._last_phase_b_matched_subcharts > 0:
                self.lbl_status.setText(
                    "批次結束：symbol 已匹配，但所選週期無可用 TV code。"
                    f"（子圖約 {self._last_phase_b_matched_subcharts}）範例：{sample}"
                )
            else:
                self.lbl_status.setText(
                    f"批次結束：0 筆匹配（未更新）。掃描到的 symbol：{sample}"
                )
        else:
            self.lbl_status.setText(
                f"批次結束：成功 {report.done}／略過 {report.skipped}／失敗 {report.failed}（合計 {report.total}）"
            )
        self.lbl_status.setStyleSheet("color:#2CC985;" if report.failed == 0 else "color:#FFA500;")
        self.progress.setValue(100 if report.total > 0 else 0)
        self._exec_log(self._format_batch_report_exec(report))

    def _on_phase_b_scan_failed(self, exc: BaseException) -> None:
        QMessageBox.critical(self, "批次執行失敗", f"錯誤：{exc}")
        self.lbl_status.setText("批次執行失敗。")
        self.lbl_status.setStyleSheet("color:#FF6B6B;")
        self._exec_log(f"【批次失敗】{exc}")

    def _on_phase_b_scan_thread_finished(self) -> None:
        self.b_stop.setEnabled(False)
        self.b_phase_b.setEnabled(True)
        self.b_phase_b_preview.setEnabled(True)
        self.b_phase_b_cleanup.setEnabled(True)
        self._cancel_batch_scan = False
        self._scan_thread = None
        self._end_run_log()

    def _on_phase_b_preview(self) -> None:
        opts = self._build_batch_options()
        if opts is None:
            QMessageBox.warning(self, "缺少 ticker", "請先選擇或輸入 ticker。")
            return
        self.b_phase_b_preview.setEnabled(False)
        self._cancel_batch_scan = False
        self.b_stop.setEnabled(True)
        self._last_phase_b_layout_list_degraded = False
        self._exec_log_clear()
        ticker_for_title = (opts.ticker or "all") if opts.ticker_scope == "ticker" else "all"
        self._begin_run_log("preview", title_suffix=f"ticker={ticker_for_title}")
        if opts.ticker_scope == "all":
            self._exec_log(
                f"── 預覽（不寫入）── ticker 範圍={opts.ticker_scope} 版面={opts.layout_scope}"
            )
        else:
            ticker_label = (opts.ticker or "").strip() or "（未指定）"
            self._exec_log(
                f"── 預覽（不寫入）── ticker 範圍={opts.ticker_scope} 目標={ticker_label} 版面={opts.layout_scope}"
            )
        thread = _AsyncCoroThread(self, lambda: self._phase_b_preview_flow(opts=opts))
        thread.succeeded.connect(lambda items, o=opts: self._on_phase_b_preview_succeeded(o, items))
        thread.failed.connect(self._on_phase_b_preview_failed)
        thread.finished.connect(self._on_phase_b_preview_finished)
        thread.finished.connect(thread.deleteLater)
        self._preview_thread = thread
        thread.start()

    def _on_phase_b_preview_succeeded(self, opts: BatchOptions, items) -> None:
        all_items = items
        view_items = [it for it in all_items if self._preview_item_is_actionable(it)]
        if not view_items:
            self.preview_table.setRowCount(0)
            if all_items:
                self._exec_log(
                    f"【預覽】表格顯示 0 列（已隱藏 {len(all_items)} 列略過）。"
                )
            else:
                self._exec_log("【預覽】沒有符合條件的可執行項目（0 筆）。")
            self._warn_if_layout_list_degraded(opts)
            self.lbl_status.setText("預覽掃描完成：0 列。")
            self.lbl_status.setStyleSheet("color:#7FB3FF;")
        else:
            self._populate_preview_table(view_items)
            hidden = len(all_items) - len(view_items)
            base = (
                f"【預覽】表格顯示 {len(view_items)} 列（掃描共 {len(all_items)} 列；"
                f"與「開始執行」相同流程，僅不寫入、不刪過期、不儲存版面）。"
                f"掃描到 {len(self._last_phase_b_layouts)} 個版面。"
            )
            if hidden > 0:
                base += f" 已隱藏 {hidden} 列略過。"
            self._exec_log(base)
            self._warn_if_layout_list_degraded(opts)
            self.lbl_status.setText(f"預覽掃描完成：{len(view_items)} 列。")
            self.lbl_status.setStyleSheet("color:#2CC985;")

    def _on_phase_b_preview_failed(self, exc: BaseException) -> None:
        QMessageBox.critical(self, "預覽掃描失敗", f"錯誤：{exc}")
        self._exec_log(f"【預覽失敗】{exc}")

    def _on_phase_b_preview_finished(self) -> None:
        self.b_stop.setEnabled(False)
        self._cancel_batch_scan = False
        self.b_phase_b_preview.setEnabled(True)
        self._preview_thread = None
        self._end_run_log()

    def _on_phase_b_cleanup(self) -> None:
        opts = self._build_batch_options()
        if opts is None:
            QMessageBox.warning(self, "缺少 ticker", "請先選擇或輸入 ticker。")
            return
        self.b_phase_b_cleanup.setEnabled(False)
        self.b_phase_b.setEnabled(False)
        self.progress.setValue(0)
        self._last_phase_b_layout_list_degraded = False
        self._exec_log_clear()
        ticker_for_title = (opts.ticker or "all") if opts.ticker_scope == "ticker" else "all"
        self._begin_run_log("cleanup", title_suffix=f"ticker={ticker_for_title}")
        if opts.ticker_scope == "all":
            self._exec_log(
                f"── 整理過期 GEX 指標 ──\n"
                f"  ticker 範圍：{opts.ticker_scope}（由各子圖辨識）｜版面：{opts.layout_scope}"
            )
            self.lbl_status.setText("Cleanup 進行中：各子圖辨識（layouts/subcharts）")
        else:
            ticker_label = (opts.ticker or "").strip() or "（未指定）"
            self._exec_log(
                f"── 整理過期 GEX 指標 ──\n"
                f"  ticker：{ticker_label}（{opts.ticker_scope}）｜版面：{opts.layout_scope}"
            )
            self.lbl_status.setText(f"Cleanup 進行中：{ticker_label}（layouts/subcharts）")
        self.lbl_status.setStyleSheet("color:#FFA500;")
        thread = _AsyncCoroThread(self, lambda: self._phase_b_cleanup_flow(opts=opts))
        thread.succeeded.connect(self._on_phase_b_cleanup_succeeded)
        thread.failed.connect(self._on_phase_b_cleanup_failed)
        thread.finished.connect(self._on_phase_b_cleanup_finished)
        thread.finished.connect(thread.deleteLater)
        self._cleanup_thread = thread
        thread.start()

    def _on_phase_b_cleanup_succeeded(self, report) -> None:
        if report.total == 0:
            self.lbl_status.setText("Cleanup 完成：0 筆目標。")
        else:
            self.lbl_status.setText(
                f"Cleanup 完成：done={report.done} / skipped={report.skipped} / failed={report.failed}（total={report.total}）"
            )
        self.lbl_status.setStyleSheet("color:#2CC985;" if report.failed == 0 else "color:#FFA500;")
        self.progress.setValue(100 if report.total > 0 else 0)
        self._exec_log(self._format_batch_report_exec(report))

    def _on_phase_b_cleanup_failed(self, exc: BaseException) -> None:
        QMessageBox.critical(self, "Cleanup 執行失敗", f"錯誤：{exc}")
        self.lbl_status.setText("Cleanup 失敗。")
        self.lbl_status.setStyleSheet("color:#FF6B6B;")

    def _on_phase_b_cleanup_finished(self) -> None:
        self.b_phase_b_cleanup.setEnabled(True)
        self.b_phase_b.setEnabled(True)
        self._cleanup_thread = None
        self._end_run_log()

    async def _apply_work_item_with_automator(
        self,
        automator: PlaywrightCDPAutomator,
        item: WorkItem,
        *,
        skip_if_has_values: bool,
        subchart_cache: WeeklyGexSubchartCache | None = None,
        dry_run: bool = False,
    ) -> BatchResultItem:
        ticker = item.ticker
        monday = item.monday
        codes = item.codes
        # DB lookup still uses ``item.monday`` (the trading-week Monday); only
        # the TV-side indicator start (date, time) is resolved per ticker.
        indicator_date, indicator_start_time = self._resolve_indicator_start(
            ticker, monday, item.is_futures
        )
        start_time = indicator_start_time
        layout_label = item.layout_name or item.layout_id or "（目前圖表）"
        sub_txt = str(item.subchart_index) if item.subchart_index is not None else "—"
        sym_txt = item.subchart_symbol or "—"

        async def _page_url() -> str:
            if item.chart_url:
                return str(item.chart_url)
            snap = await automator.get_runtime_snapshot()
            return str(snap.get("url") or "—")

        target_subchart = item.subchart_index
        if target_subchart is None:
            target_subchart = await self._infer_subchart_index_for_ticker(automator, ticker)

        automator.set_indicator_scope_subchart(target_subchart)
        if target_subchart is not None:
            expected_symbol = item.subchart_symbol or ticker
            locked = await self._lock_target_subchart_context(
                automator,
                subchart_index=target_subchart,
                expected_symbol=expected_symbol,
            )
            if not locked:
                u = await _page_url()
                self._exec_log(
                    f"【失敗｜子圖對位】版面={layout_label} URL={u} 子圖#{sub_txt} "
                    f"圖上={sym_txt} ticker={ticker}\n  原因：無法對準預期 symbol（漂移）"
                )
                rit = replace(item, preview_status="失敗：無法鎖定子圖 symbol") if dry_run else item
                return BatchResultItem(item=rit, status="failed", message="無法鎖定目標子圖（symbol 漂移）")
            pinned = await automator.pin_indicator_scope_to_subchart(target_subchart)
            if not pinned:
                u = await _page_url()
                self._exec_log(
                    f"【失敗｜scope】版面={layout_label} URL={u} 子圖#{sub_txt} ticker={ticker}\n"
                    "  原因：無法在圖表區標定該子圖（scope pin 失敗）"
                )
                rit = replace(item, preview_status="失敗：scope pin") if dry_run else item
                return BatchResultItem(item=rit, status="failed", message="無法鎖定目標子圖（scope pin 失敗）")

        try:
            target_iso = indicator_date.isoformat()
            if (
                subchart_cache is not None
                and subchart_cache.probe_complete
                and skip_if_has_values
            ):
                snaps = [r for r in subchart_cache.rows if r.start_iso == target_iso]
                if snaps:
                    def _snap_fill_score(s) -> int:
                        return sum(
                            1
                            for d in (
                                "Monday",
                                "Tuesday",
                                "Wednesday",
                                "Thursday",
                                "Friday",
                            )
                            if (s.levels.get(d) or "").strip()
                        )

                    snap = max(snaps, key=_snap_fill_score)
                    missing_only_codes = {
                        day: (
                            None
                            if (snap.levels.get(day) or "").strip()
                            else code
                        )
                        for day, code in codes.items()
                    }
                    if all(code is None for code in missing_only_codes.values()):
                        u = await _page_url()
                        self._log_event(
                            "skip",
                            "略過｜快取",
                            f"週一起={monday}",
                            layout=layout_label,
                            subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                            ticker=ticker,
                            detail=(
                                f"URL={u}\n圖上={sym_txt}\nticker={ticker}\n"
                                f"週一起={monday}\n原因：該週可填欄位皆已有值（子圖載入前掃描）"
                            ),
                        )
                        rit = (
                            replace(item, preview_status="略過：子圖快取顯示該週欄位已有值")
                            if dry_run
                            else item
                        )
                        return BatchResultItem(
                            item=rit,
                            status="skipped",
                            message="該週可用天皆已有值",
                        )
                    if dry_run:
                        planned = [d for d in _DAY_ORDER if missing_only_codes.get(d)]
                        fills = self._abbr_weekday_labels(planned)
                        u = await _page_url()
                        self._log_event(
                            "preview",
                            "預覽｜快取",
                            f"週一起={monday} 將填 {fills}",
                            layout=layout_label,
                            subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                            ticker=ticker,
                            detail=(
                                f"URL={u}\n圖上={sym_txt}\nticker={ticker}\n"
                                f"週一起={monday}\n執行時將填：{fills}"
                            ),
                        )
                        return BatchResultItem(
                            item=replace(item, preview_status=f"預覽：執行將填 {fills}"),
                            status="skipped",
                            message="preview_would_fill_from_cache",
                        )

            state = await automator.open_or_create_indicator_for_week(
                monday=indicator_date,
                subchart_cache=subchart_cache,
                dry_run=dry_run,
            )
            if state == "would_create":
                u = await _page_url()
                planned = [d for d in _DAY_ORDER if (codes.get(d) or "").strip()]
                fills = self._abbr_weekday_labels(planned)
                self._log_event(
                    "preview",
                    "預覽",
                    f"週一起={monday} 新增指標並填 {fills}",
                    layout=layout_label,
                    subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                    ticker=ticker,
                    detail=(
                        f"URL={u}\n圖上={sym_txt}\nticker={ticker}\n"
                        f"週一起={monday}\n將新增指標並填：{fills}"
                    ),
                )
                return BatchResultItem(
                    item=replace(
                        item,
                        preview_status=f"預覽：尚無該週指標，執行將新增並填 {fills}",
                    ),
                    status="skipped",
                    message="preview_would_create",
                )
            if state == "existing":
                opened_date, _opened_time = await automator.read_weekly_start_datetime()
                opened_start = (opened_date or "").strip()
                expected_start = indicator_date.isoformat()
                if opened_start and opened_start != expected_start:
                    await automator.close_settings(save=False)
                    msg = (
                        "existing 指標週期不符，已中止以避免誤判 skip: "
                        f"expected={expected_start}, opened={opened_start}"
                    )
                    u = await _page_url()
                    self._log_event(
                        "error",
                        "失敗｜週期不符",
                        f"週一起={monday} expected={expected_start} opened={opened_start}",
                        layout=layout_label,
                        subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                        ticker=ticker,
                        detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n原因：{msg}",
                    )
                    rit = replace(item, preview_status=f"失敗：{msg}") if dry_run else item
                    return BatchResultItem(item=rit, status="failed", message=msg)
            if state == "existing":
                existing_levels = await automator.read_weekly_levels()
                missing_only_codes = {
                    day: (
                        None
                        if (existing_levels.get(day) or "").strip()
                        else code
                    )
                    for day, code in codes.items()
                }
                if skip_if_has_values:
                    codes = missing_only_codes
                else:
                    codes = dict(codes)
                if all(code is None for code in missing_only_codes.values()):
                    await automator.close_settings(save=False)
                    u = await _page_url()
                    self._exec_log(
                        f"【略過】版面={layout_label} URL={u} 子圖#{sub_txt} 圖上={sym_txt} "
                        f"ticker={ticker} 週一起={monday}\n  原因：該週可填欄位皆已有值"
                    )
                    rit = replace(item, preview_status="略過：圖上該週欄位已有值") if dry_run else item
                    return BatchResultItem(item=rit, status="skipped", message="該週可用天皆已有值")
                if dry_run:
                    planned = [d for d in _DAY_ORDER if missing_only_codes.get(d)]
                    fills = self._abbr_weekday_labels(planned)
                    date_val, time_val = await automator.read_weekly_start_datetime()
                    got_date = (date_val or "").strip()
                    got_time = (time_val or "").strip()
                    expected_date = indicator_date.isoformat()
                    expected_time = indicator_start_time.strip()
                    if got_date != expected_date or got_time != expected_time:
                        await automator.close_settings(save=False)
                        msg = (
                            "開始時間驗證失敗(預覽): "
                            f"expected={expected_date} {expected_time}, got={got_date or '-'} {got_time or '-'}"
                        )
                        u = await _page_url()
                        self._log_event(
                            "error",
                            "失敗｜起始時間",
                            f"預覽 週一起={monday} expected={expected_date} {expected_time} got={got_date or '-'} {got_time or '-'}",
                            layout=layout_label,
                            subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                            ticker=ticker,
                            detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n原因：{msg}",
                        )
                        rit = replace(item, preview_status=f"失敗：{msg}")
                        return BatchResultItem(item=rit, status="failed", message=msg)
                    await automator.close_settings(save=False)
                    u = await _page_url()
                    self._log_event(
                        "preview",
                        "預覽",
                        f"週一起={monday} 將填 {fills}",
                        layout=layout_label,
                        subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                        ticker=ticker,
                        detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n執行時將填：{fills}",
                    )
                    return BatchResultItem(
                        item=replace(
                            item,
                            preview_status=f"預覽：執行將填 {fills}",
                        ),
                        status="skipped",
                        message="preview_would_fill",
                    )

            await automator.set_weekly_start_date(monday=indicator_date, time_str=indicator_start_time)
            date_val, time_val = await automator.read_weekly_start_datetime()
            got_date = (date_val or "").strip()
            got_time = (time_val or "").strip()
            expected_date = indicator_date.isoformat()
            expected_time = indicator_start_time.strip()
            if got_date != expected_date or got_time != expected_time:
                await automator.close_settings(save=False)
                msg = (
                    "開始時間驗證失敗: "
                    f"expected={expected_date} {expected_time}, got={got_date or '-'} {got_time or '-'}"
                )
                u = await _page_url()
                self._log_event(
                    "error",
                    "失敗｜起始時間",
                    f"週一起={monday} expected={expected_date} {expected_time} got={got_date or '-'} {got_time or '-'}",
                    layout=layout_label,
                    subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                    ticker=ticker,
                    detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n原因：{msg}",
                )
                rit = replace(item, preview_status=f"失敗：{msg}") if dry_run else item
                return BatchResultItem(item=rit, status="failed", message=msg)
            filled_days = await automator.fill_weekly_levels(
                codes,
                clear_missing=(state == "created"),
            )
            await automator.close_settings(save=True)
            u = await _page_url()
            verb = "新增 GEX 指標並填欄位" if state == "created" else "更新 GEX 指標欄位"
            fills = self._abbr_weekday_labels(filled_days) if filled_days else "—"
            if item.is_futures:
                start_line = (
                    f"  週一起：{monday}  指標起始：{indicator_date} {indicator_start_time}"
                    f"（期貨：{sym_txt}）  已寫入：{fills}"
                )
            else:
                start_line = f"  週一起：{monday}  開盤時間：{indicator_start_time}  已寫入：{fills}"
            self._log_event(
                "done",
                verb,
                f"週一起={monday} 已寫入 {fills}",
                layout=layout_label,
                subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                ticker=ticker,
                detail=(
                    f"URL={u}\n圖上商品：{sym_txt}  DB ticker：{ticker}\n{start_line.strip()}"
                ),
            )
            return BatchResultItem(item=item, status="done")
        except IndicatorQuotaExceededError as exc:
            u = await _page_url()
            self._log_event(
                "skip",
                "略過｜指標配額",
                f"週一起={monday}",
                layout=layout_label,
                subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                ticker=ticker,
                detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n原因：{exc}",
            )
            rit = replace(item, preview_status=f"略過：{exc}") if dry_run else item
            return BatchResultItem(item=rit, status="skipped", message=f"skip_quota: {exc}")
        except IndicatorLegendOverflowError as exc:
            u = await _page_url()
            self._log_event(
                "error",
                "失敗｜指標清單溢出",
                f"週一起={monday}",
                layout=layout_label,
                subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                ticker=ticker,
                detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n原因：{exc}",
            )
            rit = replace(item, preview_status=f"失敗：{exc}") if dry_run else item
            return BatchResultItem(item=rit, status="failed", message=str(exc))
        except Exception as exc:  # noqa: BLE001
            u = await _page_url()
            err = str(exc).replace("\n", " ")
            if len(err) > 200:
                err = err[:197] + "…"
            self._log_event(
                "error",
                "失敗",
                f"週一起={monday} {err}",
                layout=layout_label,
                subchart=int(sub_txt) if str(sub_txt).isdigit() else None,
                ticker=ticker,
                detail=f"URL={u}\nticker={ticker}\n週一起={monday}\n錯誤：{err}",
            )
            rit = replace(item, preview_status=f"失敗：{err}") if dry_run else item
            return BatchResultItem(item=rit, status="failed", message=str(exc))
        finally:
            automator.set_indicator_scope_subchart(None)
            await automator.clear_indicator_scope_marker()

    async def _infer_subchart_index_for_ticker(
        self,
        automator: PlaywrightCDPAutomator,
        ticker: str,
    ) -> int | None:
        """Best-effort infer subchart index by matching symbol to ticker."""
        try:
            subcharts = await automator.enumerate_subcharts()
        except Exception:
            return None
        for sub in subcharts:
            if self._symbol_matches_ticker(sub.symbol, ticker):
                return sub.index
        return None

    async def _lock_target_subchart_context(
        self,
        automator: PlaywrightCDPAutomator,
        *,
        subchart_index: int,
        expected_symbol: str,
        retries: int = 5,
    ) -> bool:
        """Ensure active subchart remains the intended one before editing.

        Comparison is strict (``_symbols_compatible`` = tail equality), so a
        late-landing activation click needs enough retries to register before
        we declare drift — hence 5 (~4s worst case; healthy panes pass on the
        first attempt).
        """
        expected = (expected_symbol or "").strip()
        for attempt in range(retries + 1):
            await automator.activate_subchart(subchart_index)
            actual = (await automator.get_symbol_search_value() or "").strip()
            if not expected:
                if actual:
                    return True
            elif self._symbols_compatible(expected, actual):
                return True
            if attempt < retries:
                await asyncio.sleep(0.25)
        return False

    @staticmethod
    def _symbols_compatible(expected: str, actual: str) -> bool:
        exp = expected.strip().upper()
        act = actual.strip().upper()
        if not exp or not act:
            return False
        if exp == act:
            return True
        # Exchange-prefix-insensitive equality ONLY ("NASDAQ:SOXX" ≡ "SOXX").
        # Substring matching is forbidden here: "SOX" ⊂ "SOXX" made this drift
        # guard pass while the active pane was a *different* instrument, and
        # SOXX data was silently pasted onto the SOX chart (2026-08-12).
        return exp.split(":")[-1].strip() == act.split(":")[-1].strip()

    async def _apply_work_item_with_retry(
        self,
        automator: PlaywrightCDPAutomator,
        item: WorkItem,
        *,
        skip_if_has_values: bool,
        max_retry: int = 2,
        subchart_cache: WeeklyGexSubchartCache | None = None,
        dry_run: bool = False,
    ) -> BatchResultItem:
        """Apply one item with bounded retries for transient TV UI failures."""
        result = await self._apply_work_item_with_automator(
            automator,
            item,
            skip_if_has_values=skip_if_has_values,
            subchart_cache=subchart_cache,
            dry_run=dry_run,
        )
        if dry_run or result.status != "failed":
            return result
        msg = (result.message or "").strip().lower()
        if "could not deterministically open newly added indicator settings" in msg:
            self._exec_log(
                f"【略過重試】ticker={item.ticker} 週一起={item.monday}：指標設定視窗無法穩定開啟（非暫態）。"
            )
            return result
        if "新建 indicator 欄位非空白" in (result.message or "") or "opened a pre-existing indicator after add" in msg:
            self._exec_log(
                f"【略過重試】ticker={item.ticker} 週一起={item.monday}：新增指標對位失敗（非暫態）。"
            )
            return result
        if "週期不符" in (result.message or ""):
            # Existing on-chart indicator is anchored to a different week than
            # expected — a stable chart-state condition (safety abort), not a
            # transient UI hiccup. Retrying re-reads the same date and fails
            # identically, so skip the retry and surface it for manual fix.
            self._exec_log(
                f"【略過重試】ticker={item.ticker} 週一起={item.monday}：既有指標週期不符（需手動處理，非暫態）。"
            )
            return result
        if "指標清單溢出" in (result.message or ""):
            # Pane legend folds rows into "+N" — chart state, not a UI hiccup;
            # retrying re-hits the same guard. Needs manual legend cleanup.
            self._exec_log(
                f"【略過重試】ticker={item.ticker} 週一起={item.monday}：指標清單溢出（需手動整理，非暫態）。"
            )
            return result

        for _attempt in range(1, max_retry + 1):
            await asyncio.sleep(0.9)
            result = await self._apply_work_item_with_automator(
                automator,
                item,
                skip_if_has_values=skip_if_has_values,
                subchart_cache=subchart_cache,
                dry_run=dry_run,
            )
            if result.status != "failed":
                self._exec_log(
                    f"【重試後成功】ticker={item.ticker} 週一起={item.monday}（版面={item.layout_name or item.layout_id or '—'}）"
                )
                return result
        return result

    async def _stall_watchdog(self, progress: dict, kill_hook) -> None:
        """半死瀏覽器偵測（CLI 無人值守專用；GUI 沒有 kill hook 不會啟動）。

        Chrome 151 的 wedge：HTTP /json 活著、ws 握手成功、指令永遠沒人回，
        流程就阻塞在某個 playwright await 上（2026-08-07 實測凍 2 小時零 CPU）。
        任何 await 都醒不來，所以只能由旁路把瀏覽器行程砍掉——連線斷掉會讓
        阻塞中的呼叫立刻拋 TargetClosed（crash 類例外），交回版面迴圈既有的
        crash guard → 重啟瀏覽器 → 續跑。"""
        limit = max(60, int(self._watchdog_stall_seconds or 300))
        while True:
            await asyncio.sleep(15)
            stalled = time.monotonic() - progress["t"]
            if stalled < limit:
                continue
            self._exec_log(
                f"【CDP｜watchdog】流程 {int(stalled)}s 無進展——瀏覽器疑似半死"
                "（指令無人回應），強制結束瀏覽器行程以解除阻塞"
            )
            progress["t"] = time.monotonic()  # 避免 kill 後未解除阻塞前連環觸發
            try:
                await asyncio.to_thread(kill_hook)
            except Exception as exc:
                self._exec_log(f"【CDP｜watchdog】強制結束瀏覽器失敗：{exc}")

    async def _try_respawn_browser(self, automator: PlaywrightCDPAutomator) -> bool:
        """砍掉＋重啟瀏覽器並重連 automator。成功回 True，呼叫端歸零 crash 計數
        後續跑；沒有 respawn hook（GUI）或超過重啟上限一律回 False，走既有的
        中止路徑。上限防的是「重啟後立刻又 wedge」的無限輪迴。"""
        hook = self._browser_respawn
        if hook is None:
            return False
        if self._phase_b_respawn_count >= 3:
            self._exec_log("【CDP｜watchdog】本輪已重啟瀏覽器 3 次仍不穩，放棄續跑")
            return False
        self._phase_b_respawn_count += 1
        self._exec_log(
            f"【CDP｜watchdog】重啟瀏覽器並重連（第 {self._phase_b_respawn_count} 次）…"
        )
        try:
            await automator.close()
        except Exception:
            pass
        try:
            ok = await asyncio.to_thread(hook)
        except Exception as exc:
            self._exec_log(f"【CDP｜watchdog】瀏覽器重啟失敗：{exc}")
            return False
        if not ok:
            self._exec_log("【CDP｜watchdog】瀏覽器重啟後 CDP 仍不可用")
            return False
        try:
            await automator.connect()
            await self._preflight_clear_overlay(automator)
        except Exception as exc:
            self._exec_log(f"【CDP｜watchdog】重連 automator 失敗：{exc}")
            return False
        self._exec_log("【CDP｜watchdog】瀏覽器已重啟並重連，續跑剩餘版面")
        return True

    async def _recover_page_if_crashed(
        self,
        automator: PlaywrightCDPAutomator,
        *,
        layout_name: str,
        fallback_url: str | None,
    ) -> bool:
        """If the CDP tab is Aw Snap, reload chart URL once.

        Returns False when recovery fails — caller should skip this layout.
        """
        if not await automator.page_looks_crashed():
            return True
        ok = await automator.recover_crashed_page(fallback_url)
        if ok:
            return True
        self._exec_log(
            f"【CDP｜renderer 崩潰】恢復失敗，略過版面={layout_name}"
        )
        return False

    async def _enumerate_subcharts_with_retry(
        self,
        automator: PlaywrightCDPAutomator,
        *,
        label: str,
        retries: int = 1,
        fallback_url: str | None = None,
    ) -> list:
        last_exc: Exception | None = None
        recovered_once = False
        for attempt in range(retries + 1):
            try:
                if await automator.page_looks_crashed():
                    if recovered_once:
                        self._exec_log(
                            f"【CDP｜renderer 崩潰】恢復失敗，略過版面={label}"
                        )
                        return []
                    ok = await automator.recover_crashed_page(fallback_url)
                    recovered_once = True
                    if not ok:
                        self._exec_log(
                            f"【CDP｜renderer 崩潰】恢復失敗，略過版面={label}"
                        )
                        return []
                await self._clear_overlay_before_enumerate(automator, label)
                return await automator.enumerate_subcharts()
            except Exception as exc:  # noqa: BLE001 - keep batch resilient
                last_exc = exc
                crashed = (
                    PlaywrightCDPAutomator._is_crash_exc(exc)
                    or await automator.page_looks_crashed()
                )
                if crashed and not recovered_once:
                    ok = await automator.recover_crashed_page(fallback_url)
                    recovered_once = True
                    if ok:
                        continue
                    self._exec_log(
                        f"【CDP｜renderer 崩潰】恢復失敗，略過版面={label}"
                    )
                    return []
                if attempt >= retries:
                    break
                await asyncio.sleep(1.2)
        if last_exc is not None:
            self._exec_log(f"【警告】{label} 無法取得子圖清單：{last_exc}")
        return []

    async def _maybe_fill_to_future(
        self,
        *,
        automator: PlaywrightCDPAutomator,
        chosen: str | None,
        layout_mode: str,
        row_monday: date,
        layout_name: str,
        sub_index: int,
        target_ticker: str,
        url_for_log: str,
        opts: BatchOptions,
    ) -> bool:
        """Fill TO FUTURE Ratio/Offset for today's column when rule matches.

        Returns True iff a DOM write was attempted on TO FUTURE (so the caller
        knows to save=True even when the WEEKLY GEX LEVELS section was already
        full). Returns False for all skip/preview/error paths (no write).

        Strict guards (all must hold before any DOM read/write):
          1. (futures_root, layout_mode) is in quote_source.RULES
          2. row_monday equals the current local week's Monday
          3. today is Mon~Fri (weekend → skip with log)
          4. Daily <kind> and today's <kind> are both at TV default

        Assumes the indicator-properties-dialog is currently open (called from
        on_target_row, after fill_weekly_levels and before close_settings).
        """
        futures_root = self._futures_root_from_symbol(chosen)
        if not futures_root:
            return False
        rule_entry = _quote_source.RULES.get((futures_root, layout_mode))
        if rule_entry is None:
            return False
        rule, kind = rule_entry

        now = datetime.now()
        weekday = now.weekday()
        if weekday >= 5:
            self._log_event(
                "skip",
                "略過｜週末",
                f"{futures_root} [{layout_mode}] {kind} 不填（今日週末）",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"原因：今日為週末，TO FUTURE 不自動填入"
                ),
            )
            return False
        current_monday = now.date() - timedelta(days=weekday)
        if row_monday != current_monday:
            # 非當週的 row：靜默 skip（避免每個 row 都刷一條 log）
            return False

        day_name = _DAY_ORDER[weekday]

        # Dry-run preview: skip DOM read, just announce and exit.
        if opts.dry_run:
            self._log_event(
                "preview",
                "預覽｜TO FUTURE",
                f"{futures_root} [{layout_mode}] {day_name} {kind} 將以 {opts.futures_quote_source} 報價填入",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"規則：{rule.futures_tv} vs {rule.compare_tv}（op={rule.op}）"
                ),
            )
            return False

        # Skip if Daily or today's field is already non-default.
        try:
            daily_val = await automator.read_to_future_value("Daily", kind)
            day_val = await automator.read_to_future_value(day_name, kind)
        except Exception as exc:  # noqa: BLE001 - 讀取失敗就 skip，不影響 WEEKLY GEX LEVELS
            self._log_event(
                "error",
                "略過｜TO FUTURE 讀取失敗",
                f"{futures_root} [{layout_mode}] {kind}: {exc}",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"錯誤：{exc}"
                ),
            )
            return False

        if _quote_source.is_nondefault(daily_val, kind) or _quote_source.is_nondefault(day_val, kind):
            self._log_event(
                "skip",
                "略過｜TO FUTURE 已有值",
                f"{futures_root} [{layout_mode}] {day_name} {kind} 已被改過（Daily={daily_val!r} / {day_name}={day_val!r}）",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"原因：Daily 或 {day_name} {kind} 已偏離 default（Ratio=1 / Offset=0），不覆蓋"
                ),
            )
            return False

        # Fetch quote.
        try:
            result = await _quote_source.fetch_value(
                rule,
                opts.futures_quote_source,  # type: ignore[arg-type]
                automator=automator,
            )
        except Exception as exc:  # noqa: BLE001
            self._log_event(
                "error",
                "略過｜TO FUTURE 報價失敗",
                f"{futures_root} [{layout_mode}] {kind}: {exc}",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"來源={opts.futures_quote_source}\n錯誤：{exc}"
                ),
            )
            return False

        if result.value is None:
            self._log_event(
                "error",
                "略過｜TO FUTURE 報價失敗",
                f"{futures_root} [{layout_mode}] {kind}: {result.reason or '無報價'}",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"來源={opts.futures_quote_source}\n原因：{result.reason or '無報價'}"
                ),
            )
            return False
        value = result.value

        # If computed value rounds to default, skip writing (avoid trivial diffs).
        default_val = 1.0 if kind == "Ratio" else 0.0
        if abs(value - default_val) < 1e-6:
            self._log_event(
                "info",
                "略過｜TO FUTURE 等於 default",
                f"{futures_root} [{layout_mode}] {day_name} {kind}={value:.6f} ≈ default",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"原因：當下值與 default 差距 <1e-6，無須寫入"
                ),
            )
            return False

        formatted = _quote_source.format_value(value, kind)
        try:
            ok = await automator.fill_to_future_value(day_name, kind, formatted)
        except Exception as exc:  # noqa: BLE001
            self._log_event(
                "error",
                "失敗｜TO FUTURE 寫入",
                f"{futures_root} [{layout_mode}] {day_name} {kind}={formatted}: {exc}",
                layout=layout_name,
                subchart=sub_index,
                ticker=target_ticker,
                detail=(
                    f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                    f"錯誤：{exc}"
                ),
            )
            return False

        status_tag = "done" if ok else "warn"
        msg_extra = "" if ok else "（讀回值不符，但已寫入）"
        self._log_event(
            status_tag,
            "更新 TO FUTURE",
            f"{futures_root} [{layout_mode}] {day_name} {kind}={formatted}{msg_extra}",
            layout=layout_name,
            subchart=sub_index,
            ticker=target_ticker,
            detail=(
                f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                f"來源={opts.futures_quote_source}  {rule.futures_yf} vs {rule.compare_yf}（op={rule.op}）"
            ),
        )
        return True

    def _build_batch_options(self) -> BatchOptions | None:
        ui = self._ui_tv_settings()
        if ui["ticker_scope"] == "ticker" and not ui["ticker"]:
            return None
        # Controls over the saved config, then the mapping the CLI uses too —
        # non-GUI keys (start_time_rules default open time …) come from the file.
        cfg = shared_config.load_tradingview_config()
        cfg.update(ui)
        return batch_options_from_config(cfg)

    async def _resolve_target_layouts(
        self,
        automator: PlaywrightCDPAutomator,
        opts: BatchOptions,
    ) -> list[LayoutInfo]:
        if opts.layout_scope == "urls" or opts.layout_urls:
            # Targeted re-scan: only the explicitly given chart URLs. Navigation
            # happens in the scan loop via automator.load_layout() (page.goto);
            # the real layout name is read off-page after load, so the
            # placeholder name here just needs to be human-recognisable.
            return [
                LayoutInfo(id=f"url::{u}", name=self._label_from_chart_url(u), url=u)
                for u in opts.layout_urls
            ]
        if opts.layout_scope == "active":
            active_name = (await automator.get_current_layout_name() or "Current Layout").strip()
            return [LayoutInfo(id="active", name=active_name)]
        return await automator.list_layouts()

    @staticmethod
    def _label_from_chart_url(url: str) -> str:
        """Short, recognisable label for a chart URL — the '/chart/<id>' tail."""
        marker = "/chart/"
        idx = url.find(marker)
        if idx == -1:
            return url.strip() or "URL"
        chart_id = url[idx + len(marker):].strip("/").split("/")[0]
        return f"URL:{chart_id}" if chart_id else url.strip()

    @staticmethod
    def _with_page_layout_name(
        layout: LayoutInfo,
        opts: BatchOptions,
        page_name: str,
    ) -> LayoutInfo:
        """scope=urls 的 LayoutInfo.name 是合成的 URL:xxx 標籤 — 模式標記
        （[future] 等）解析與 log 都必須用頁面上讀到的真實版面名稱，否則
        marker 永遠找不到而 fallback 到預設模式。scope=all 沿用清單裡的
        名稱（權威來源）。"""
        if opts.layout_scope == "all" or not page_name or page_name == layout.name:
            return layout
        return replace(layout, name=page_name)

    def _sync_last_phase_b_layout_snap(self, layouts: list[LayoutInfo]) -> None:
        self._last_phase_b_layouts = [
            f"{layout.name}{f' | {layout.subtitle}' if layout.subtitle else ''}"
            for layout in layouts
        ]
        self._last_phase_b_layout_list_degraded = (
            len(layouts) == 1 and layouts[0].id == "current"
        )

    async def _preflight_clear_overlay(self, automator: PlaywrightCDPAutomator) -> None:
        """Clear a leftover blocking modal (e.g. TradingView's 'connection
        closed / plan limit' overlay) before reading layouts — otherwise it
        would silently degrade the run to total=0. Best-effort; never raises."""
        try:
            res = await automator.clear_blocking_overlay()
        except Exception as exc:
            self._exec_log(f"【Preflight】清除遮罩時發生例外（略過）：{exc!r}")
            return
        self._log_promo_popup(res.get("promo"), where="開場")
        if not res.get("was_blocked"):
            return
        snippet = (res.get("snippet") or "").strip()
        if res.get("cleared"):
            how = "（已重新整理圖表）" if res.get("reloaded") else "（已關閉對話框）"
            self._exec_log(f"【Preflight】偵測到 TradingView 阻擋遮罩並已清除{how}：{snippet}")
        else:
            self._exec_log(
                "【Preflight｜未清除】TradingView 遮罩在重新整理後仍存在，"
                f"版面清單可能讀不到。請手動處理該分頁：{snippet}"
            )

    def _log_promo_popup(self, promo: dict | None, *, where: str) -> None:
        """TV 促銷彈窗（Black Friday 等）處理結果；沒彈窗不印。"""
        if not promo or not promo.get("found"):
            return
        snippet = (promo.get("snippet") or "").strip()
        if promo.get("closed"):
            self._exec_log(f"【遮罩｜促銷彈窗】{where}偵測到 TradingView 促銷彈窗，已按 Close 關閉：{snippet}")
        else:
            self._exec_log(
                f"【遮罩｜未清除】{where}的 TradingView 促銷彈窗關不掉，後續點擊可能被擋"
                f"（DOM 已存 debug/promo_popup_stuck）：{snippet}"
            )

    async def _clear_overlay_before_enumerate(
        self, automator: PlaywrightCDPAutomator, label: str
    ) -> None:
        """每個版面讀子圖前（每次嘗試）清一次遮罩：促銷彈窗每次載入圖表頁都會
        再跳，只在開場清一次不夠（2026-11-27 Black Friday 整輪全滅）。不 reload
        ——彈窗是伺服器 flag，reload 只會再跳＋重跑 hydration。永不 raise。"""
        try:
            res = await automator.clear_blocking_overlay(allow_reload=False)
        except Exception as exc:  # noqa: BLE001 - best effort
            self._exec_log(f"【遮罩｜未清除】版面={label} 檢查遮罩時發生例外（略過）：{exc!r}")
            return
        self._log_promo_popup(res.get("promo"), where=f"版面={label} ")
        if res.get("was_blocked"):
            snippet = (res.get("snippet") or "").strip()
            if res.get("cleared"):
                self._exec_log(f"【遮罩｜連線】版面={label} 偵測到 TradingView 阻擋遮罩並已關閉：{snippet}")
            else:
                self._exec_log(f"【遮罩｜未清除】版面={label} TradingView 阻擋遮罩關不掉：{snippet}")

    def _warn_if_layout_list_degraded(self, opts: BatchOptions) -> None:
        if opts.layout_scope != "all":
            return
        if not self._last_phase_b_layout_list_degraded:
            return
        self._exec_log(
            "【注意｜版面清單】無法從 TradingView 讀取已存版面列表（對話框未開啟或列為空），"
            "已降級為僅「目前頁面／Current」。請點圖表區、關閉其他選單；程式會依序試「.」、"
            "管理選單內「Open layout…／開啟版面」、以及標題列版面名稱按鈕，不會去點圖表屬性類的「版面設定」。"
        )

    def _resolve_target_ticker_for_subchart(
        self,
        symbol: str | None,
        opts: BatchOptions,
        layout_mode: str = _FUTURES_DEFAULT_MODE,
    ) -> tuple[str | None, bool]:
        """Resolve subchart symbol → (DB ticker, is_futures_alias)；規則正本見 symbol_resolve.py。"""
        return _symbol_resolve.resolve_target_ticker(
            symbol,
            layout_mode=layout_mode,
            ticker_scope=opts.ticker_scope,
            ticker=opts.ticker,
        )

    @staticmethod
    def _futures_alias_lookup(symbol: str | None) -> dict[str, str | None] | None:
        """Alias entry（明確表或「1!」尾碼隱含）或 None；要分辨來源用 symbol_resolve.alias_lookup。"""
        return _symbol_resolve.alias_lookup(symbol)[0]

    @classmethod
    def _futures_alias_for_symbol(
        cls,
        symbol: str | None,
        mode: str = _FUTURES_DEFAULT_MODE,
    ) -> str | None:
        """Strict: return DB ticker for symbol+mode, or None if no mapping."""
        return _symbol_resolve.alias_for_symbol(symbol, mode)

    @staticmethod
    def _parse_layout_marker_sequence(name: str | None) -> list[str]:
        """Return the ordered list of mode markers found in ``name`` (case-insensitive).

        Multiple occurrences of the same or different markers preserve order of
        appearance. e.g. ``"ES1! [equity] + ES1! [index] + ES1! [fut]"`` →
        ``["equity", "index", "futures"]``.
        """
        if not name:
            return []
        upper = name.upper()
        found: list[tuple[int, str]] = []
        for mode, markers in _LAYOUT_MODE_MARKERS.items():
            for marker in markers:
                mu = marker.upper()
                start = 0
                while True:
                    idx = upper.find(mu, start)
                    if idx < 0:
                        break
                    found.append((idx, mode))
                    start = idx + len(mu)
        found.sort(key=lambda x: x[0])
        return [m for _pos, m in found]

    @classmethod
    def _resolve_layout_mode_for_subchart(
        cls,
        name: str | None,
        subchart_index: int | None,
        default_mode: str = _FUTURES_DEFAULT_MODE,
    ) -> str:
        """Resolve the mode for a given subchart based on layout-name markers.

        - 0 markers: ``default_mode`` for every subchart.
        - 1 marker／2+ 個全部相同：layout-level — that mode applies to every
          subchart（含超出標記數的格子；2026-12-01 FDBJmrgA 加第 5 格 ZN1!，
          名稱 4 個 [future] → 第 5 格掉回 equity 對到 IEF，三週沒貼）。
        - 2+ markers 且不全相同：positional — subchart i ↔ markers[i]；超出標記數
          的格子回 ``default_mode``（照舊——Dn5Z0RCM #2 NQ1! 就是靠這條貼 QQQ＋
          TO FUTURE，改成失敗會打壞它）；版面層級由 ``_layout_marker_count_note``
          印【警告｜模式數不符】，不再默默。
        """
        markers = cls._parse_layout_marker_sequence(name)
        if not markers:
            return default_mode
        if len(set(markers)) == 1:
            return markers[0]
        idx = int(subchart_index) if subchart_index is not None else 0
        if 0 <= idx < len(markers):
            return markers[idx]
        return default_mode

    @classmethod
    def _layout_marker_count_note(cls, name: str | None, subchart_count: int) -> str | None:
        """版面名稱標記數 ≠ 子圖數時印一行（純函式，可測）；不用提示回 None.

        只有 ≥2 個標記（逐格對應）才比數量；0／1 個標記本來就套全部子圖。
        """
        markers = cls._parse_layout_marker_sequence(name)
        n = len(markers)
        if n < 2 or subchart_count <= 0 or n == subchart_count:
            return None
        head = f"版面名稱有 {n} 個模式標記、實際 {subchart_count} 格"
        if len(set(markers)) == 1:
            return (
                f"【注意｜模式數不符】{head}；標記全為 {markers[0]} → 全部子圖沿用 {markers[0]}"
                f"（建議版面名稱只留一個標記）"
            )
        if n < subchart_count:
            missing = "、".join(f"#{i}" for i in range(n, subchart_count))
            return (
                f"【警告｜模式數不符】{head}；{missing} 沒有對應標記 → 沿用預設 {_FUTURES_DEFAULT_MODE}。"
                f"要別的模式：版面名稱的標記依子圖順序補到 {subchart_count} 個"
            )
        return (
            f"【注意｜模式數不符】{head}；多出的標記用不到——若是刪過子圖，"
            f"請確認標記順序仍對得上子圖順序"
        )

    @staticmethod
    def _extract_ticker_from_symbol(symbol: str | None) -> str | None:
        return _symbol_resolve.extract_ticker_from_symbol(symbol)

    @staticmethod
    def _futures_root_from_symbol(symbol: str | None) -> str | None:
        """Return the futures root (tail after ':'), preserving '!' suffix.

        E.g. ``CME_MINI:NQ1!`` → ``NQ1!``. Used to key into ``quote_source.RULES``.
        """
        if not symbol:
            return None
        tail = str(symbol).split(":", 1)[-1].strip().upper()
        return tail or None

    @staticmethod
    def _is_formula_symbol(symbol: str | None) -> bool:
        """True if symbol looks like a TradingView formula（規則見 symbol_resolve.is_formula_symbol）。"""
        return _symbol_resolve.is_formula_symbol(symbol)

    @staticmethod
    def _resolve_start_time_for_ticker(ticker: str) -> str:
        return shared_config.get_tradingview_start_time(ticker)

    def _resolve_indicator_start(
        self, ticker: str, monday: date, is_futures: bool
    ) -> tuple[date, str]:
        """指標起始 (date, "HH:MM")，優先序：

        1. ``start_time_tz_rules``（當地時區定義 → 換算紐約時間；亞洲商品
           如 NK2251!／KOSPI200，date 可能因換日提前到週日）
        2. futures alias → 週日 + ``_FUTURES_START_TIME``（CME globex 開盤）
        3. ``start_time_rules`` 的每-ticker 固定時間（週一當天）
        """
        tz_start = shared_config.get_tradingview_tz_start(ticker, monday)
        if tz_start is not None:
            return tz_start
        if is_futures:
            return monday - timedelta(days=1), _FUTURES_START_TIME
        return monday, self._resolve_start_time_for_ticker(ticker)

    @staticmethod
    def _compute_cleanup_keep_mondays(weeks: int = 4, today: date | None = None) -> list[date]:
        """Compute keep-window Mondays using Sunday as week start."""
        d = today or date.today()
        # Monday=0..Sunday=6 -> Sunday offset should be 0 on Sunday.
        days_from_sunday = (d.weekday() + 1) % 7
        this_sunday = d - timedelta(days=days_from_sunday)
        keep: list[date] = []
        for i in range(max(1, weeks)):
            sunday = this_sunday - timedelta(days=7 * i)
            keep.append(sunday + timedelta(days=1))
        keep.sort()
        return keep

    async def _run_cleanup_for_subchart(
        self,
        automator: PlaywrightCDPAutomator,
        *,
        layout_label: str,
        subchart_index: int,
        subchart_symbol: str | None,
        ticker: str,
    ) -> BatchResultItem:
        keep_mondays = self._compute_cleanup_keep_mondays(weeks=4)
        pivot = keep_mondays[-1]
        item = WorkItem(
            ticker=ticker,
            monday=pivot,
            codes={},
            available_days=[],
            layout_id=layout_label,
            layout_name=layout_label,
            subchart_index=subchart_index,
            subchart_symbol=subchart_symbol,
            note="cleanup_only",
        )
        automator.set_indicator_scope_subchart(subchart_index)
        try:
            locked = await self._lock_target_subchart_context(
                automator,
                subchart_index=subchart_index,
                expected_symbol=subchart_symbol or ticker,
            )
            if not locked:
                msg = "cleanup 無法鎖定目標子圖（symbol 漂移）"
                u = str((await automator.get_runtime_snapshot()).get("url") or "—")
                self._exec_log(
                    f"【整理失敗｜子圖】版面={layout_label} URL={u} 子圖#{subchart_index} "
                    f"ticker={ticker} 圖上={subchart_symbol or '—'}\n  原因：{msg}"
                )
                return BatchResultItem(item=item, status="failed", message=msg)
            pinned = await automator.pin_indicator_scope_to_subchart(subchart_index)
            if not pinned:
                msg = "cleanup 無法鎖定目標子圖（scope pin 失敗）"
                u = str((await automator.get_runtime_snapshot()).get("url") or "—")
                self._exec_log(
                    f"【整理失敗｜scope】版面={layout_label} URL={u} 子圖#{subchart_index} ticker={ticker}\n  原因：{msg}"
                )
                return BatchResultItem(item=item, status="failed", message=msg)

            stats = await automator.remove_expired_weekly_gex_indicators(
                keep_mondays=keep_mondays,
            )
            u = str((await automator.get_runtime_snapshot()).get("url") or "—")
            self._log_event(
                "done",
                "刪除過期指標",
                f"已移除 {stats.get('removed', 0)} 個（之前 {stats.get('before', 0)} 個）",
                layout=layout_label,
                subchart=subchart_index,
                ticker=ticker,
                detail=(
                    f"URL={u}\n圖上={subchart_symbol or '—'}\nticker={ticker}\n"
                    f"刪除前 {stats.get('before', 0)} 個｜已移除 {stats.get('removed', 0)} 個｜"
                    f"其他 {stats.get('recreated', 0)} 筆調整"
                ),
            )
            return BatchResultItem(item=item, status="done")
        except IndicatorQuotaExceededError as exc:
            u = str((await automator.get_runtime_snapshot()).get("url") or "—")
            self._log_event(
                "skip",
                "略過｜指標配額",
                f"{exc}",
                layout=layout_label,
                subchart=subchart_index,
                ticker=ticker,
                detail=f"URL={u}\nticker={ticker}\n原因：{exc}",
            )
            return BatchResultItem(item=item, status="skipped", message=f"skip_quota: {exc}")
        except Exception as exc:  # noqa: BLE001
            u = str((await automator.get_runtime_snapshot()).get("url") or "—")
            self._log_event(
                "error",
                "整理失敗",
                f"{exc}",
                layout=layout_label,
                subchart=subchart_index,
                ticker=ticker,
                detail=f"URL={u}\nticker={ticker}\n錯誤：{exc}",
            )
            return BatchResultItem(item=item, status="failed", message=str(exc))
        finally:
            automator.set_indicator_scope_subchart(None)
            await automator.clear_indicator_scope_marker()

    async def _phase_b_cleanup_flow(self, opts: BatchOptions) -> BatchReport:
        automator = PlaywrightCDPAutomator()
        automator.set_apply_visibility_preset(opts.apply_visibility_preset)
        results: list[BatchResultItem] = []
        try:
            await automator.connect()
            layouts = await self._resolve_target_layouts(automator, opts)
            self._sync_last_phase_b_layout_snap(layouts)
            self._set_layout_total_in_log(len(layouts))
            self._warn_if_layout_list_degraded(opts)
            seen_subchart_keys: set[tuple[str, int, str]] = set()
            for layout_idx, layout in enumerate(layouts):
                layout_url = (layout.url or "").strip() or None
                if not await self._recover_page_if_crashed(
                    automator,
                    layout_name=layout.name,
                    fallback_url=layout_url,
                ):
                    continue
                if opts.layout_scope == "active":
                    switched = True
                else:
                    switched = await automator.load_layout(layout)
                if not switched:
                    if layout_idx == 0:
                        self._exec_log(
                            f"【注意】無法切換至「{layout.name}」，改以目前瀏覽器頁面執行整理。"
                        )
                    else:
                        self._exec_log(f"【略過版面】無法載入：{layout.name}")
                        continue
                if opts.layout_scope != "all":
                    layout = self._with_page_layout_name(
                        layout,
                        opts,
                        (await automator.get_current_layout_name() or "").strip(),
                    )
                subcharts = await self._enumerate_subcharts_with_retry(
                    automator,
                    label=layout.name,
                    retries=1,
                    fallback_url=layout_url,
                )
                self._begin_layout_in_log(
                    layout.name, mode="cleanup", subchart_count=len(subcharts)
                )
                if not subcharts:
                    self._exec_log(f"【警告】版面「{layout.name}」無法取得子圖清單，已略過。")
                    continue

                for sub in subcharts:
                    await automator.activate_subchart(sub.index)
                    search_symbol = await self._read_subchart_symbol_with_retry(
                        automator,
                        expected_symbol=sub.symbol,
                        subchart_index=sub.index,
                    )
                    if self._is_formula_symbol(search_symbol):
                        continue
                    layout_mode = self._resolve_layout_mode_for_subchart(layout.name, sub.index)
                    target_ticker, _is_futures_unused = self._resolve_target_ticker_for_subchart(
                        search_symbol, opts, layout_mode=layout_mode
                    )
                    if not target_ticker:
                        continue
                    target_key = (
                        (layout.name or layout.id or "current").upper(),
                        int(sub.index),
                        target_ticker.upper(),
                    )
                    if target_key in seen_subchart_keys:
                        continue
                    seen_subchart_keys.add(target_key)
                    results.append(
                        await self._run_cleanup_for_subchart(
                            automator,
                            layout_label=layout.name or layout.id or "current",
                            subchart_index=sub.index,
                            subchart_symbol=search_symbol or sub.symbol,
                            ticker=target_ticker,
                        )
                    )
            done = sum(1 for r in results if r.status == "done")
            skipped = sum(1 for r in results if r.status == "skipped")
            failed = sum(1 for r in results if r.status == "failed")
            return BatchReport(
                total=len(results),
                done=done,
                skipped=skipped,
                failed=failed,
                items=results,
            )
        finally:
            await automator.close()

    async def _phase_b_scan_flow(
        self,
        opts: BatchOptions,
    ):
        automator = PlaywrightCDPAutomator()
        automator.set_apply_visibility_preset(opts.apply_visibility_preset)
        # 半死 watchdog 心跳：流程每前進一步就打一次；watchdog 發現太久沒進展
        # 就砍瀏覽器解除阻塞（只在 CLI 設了 _browser_kill 時啟動）。
        self._phase_b_respawn_count = 0
        progress = {"t": time.monotonic()}

        def _beat() -> None:
            progress["t"] = time.monotonic()

        watchdog_task: asyncio.Task | None = None
        try:
            await automator.connect()
            if self._browser_kill is not None:
                watchdog_task = asyncio.create_task(
                    self._stall_watchdog(progress, self._browser_kill)
                )
            await self._preflight_clear_overlay(automator)
            mondays = sorted(compute_target_mondays(opts.weeks))
            layouts = await self._resolve_target_layouts(automator, opts)
            _beat()
            self._sync_last_phase_b_layout_snap(layouts)
            self._set_layout_total_in_log(len(layouts))
            self._warn_if_layout_list_degraded(opts)

            try:
                known_tickers: set[str] = {t.upper() for t in db.get_all_tickers()}
            except Exception:
                known_tickers = set()

            seen_symbols: set[str] = set()
            matched_subcharts = 0
            results: list[BatchResultItem] = []
            prev_layout_label: str | None = None
            prev_layout_modified = False
            stop_all = False
            # 連續「renderer 崩潰且救不回來」的版面數；連續 3 個即視為瀏覽器
            # 已死，中止整輪（避免對死瀏覽器逐版面空轉）。任一版面恢復成功歸零。
            consecutive_crash_skips = 0
            # crash 略過的版面：首次排到本輪尾端重試一次（enumerate 會迭代到
            # append 的項目；隔一段時間再試比原地 reload 勝率高——實測 crash
            # 當下連 goto 都會再 crash，數十分鐘後即正常）。二度 crash 記入
            # crash_failed_layouts，由 CLI 寫進 last_scan_failed.json 供
            # /paste retry-failed 補掃，並讓整輪以失敗計。
            crash_requeued: set[str] = set()
            crash_failed_layouts: list[dict] = []
            # 因瀏覽器死亡（連 respawn 都救不回）而中止＝True；收尾把沒掃到的
            # 版面全部記入 crash_failed_layouts（使用者手動停止不算）。
            aborted_by_crash = False
            layout_idx = -1

            def _note_crash_skip(layout: LayoutInfo) -> None:
                key = (layout.id or "").strip() or (layout.url or "").strip() or layout.name
                if key not in crash_requeued:
                    crash_requeued.add(key)
                    layouts.append(layout)
                    self._exec_log(
                        f"【CDP｜renderer 崩潰】版面「{layout.name}」已排入本輪尾端重試一次"
                    )
                else:
                    crash_failed_layouts.append(
                        {
                            "url": layout.url or "",
                            "layout_name": layout.name,
                            "message": "renderer 崩潰，本輪尾端重試仍失敗（版面未掃）",
                        }
                    )

            # 版面分組快取：url -> {name, subcharts, complete}，流程結尾 flush。
            cache_entries: dict[str, dict] = {}
            # 上次掃描的子圖清單（layout_list.json）：子圖讀取重複時的裁判（2026-10-19）
            cached_subcharts_by_url = self._load_cached_subcharts()

            for layout_idx, layout in enumerate(layouts):
                try:
                    _beat()
                    if self._batch_should_stop():
                        self._exec_log("【已停止】使用者中止批次。")
                        stop_all = True
                        break
                    layout_url = (layout.url or "").strip() or None
                    if not await self._recover_page_if_crashed(
                        automator,
                        layout_name=layout.name,
                        fallback_url=layout_url,
                    ):
                        self._cache_layout_entry(
                            cache_entries,
                            layout,
                            runtime_url="",
                            name=(layout.name if opts.layout_scope == "all" else ""),
                        )
                        _note_crash_skip(layout)
                        consecutive_crash_skips += 1
                        if (
                            consecutive_crash_skips >= 3
                            or not automator.browser_connected()
                        ) and await self._try_respawn_browser(automator):
                            consecutive_crash_skips = 0
                            continue
                        if consecutive_crash_skips >= 3:
                            self._exec_log(
                                f"【CDP｜renderer 崩潰】連續 {consecutive_crash_skips} 個版面"
                                "救不回來——瀏覽器可能已死，中止整輪（其餘版面未掃）。"
                            )
                            aborted_by_crash = True
                            stop_all = True
                            break
                        continue
                    consecutive_crash_skips = 0
                    if not opts.dry_run and layout_idx > 0 and prev_layout_modified:
                        self._exec_log(
                            f"【已儲存版面】{prev_layout_label or '—'}（切換至下一個版面之前）"
                        )
                        await automator.save_current_layout()
                    if opts.layout_scope == "active":
                        switched = True
                    else:
                        switched = await automator.load_layout(layout)
                    post = await automator.get_runtime_snapshot()
                    degraded_current_layout = False
                    if not switched:
                        if layout_idx == 0:
                            degraded_current_layout = True
                            self._exec_log(
                                f"【注意】無法切換至「{layout.name}」，改以目前瀏覽器頁面執行批次。"
                            )
                        else:
                            self._exec_log(f"【略過版面】無法載入：{layout.name}")
                            # 版面存在但載入失敗 → 仍登記（避免 full 同步誤刪），子圖沿用舊快取。
                            self._cache_layout_entry(
                                cache_entries,
                                layout,
                                runtime_url="",
                                name=(layout.name if opts.layout_scope == "all" else ""),
                            )
                            continue
                    current_layout_display_name = (
                        await automator.get_current_layout_name() or ""
                    ).strip()
                    layout = self._with_page_layout_name(
                        layout, opts, current_layout_display_name
                    )
                    if degraded_current_layout:
                        mode_annotation = None
                    else:
                        layout_marker_seq = self._parse_layout_marker_sequence(layout.name)
                        if not layout_marker_seq:
                            mode_annotation = f"模式：{_FUTURES_DEFAULT_MODE}（預設）"
                        elif len(layout_marker_seq) == 1:
                            mode_annotation = f"模式：{layout_marker_seq[0]}"
                        else:
                            mode_annotation = f"模式（依子圖序）：{', '.join(layout_marker_seq)}"
                    locked_layout_name = current_layout_display_name.upper()
                    if not locked_layout_name:
                        locked_layout_name = layout.name.upper()
                    cache_entry: dict | None = None
                    if not degraded_current_layout:
                        # scope=all 用清單裡的真實名稱；urls/active 用頁面上讀到的名稱
                        #（LayoutInfo.name 是合成的 URL:xxx 標籤，不能進快取）。
                        cache_entry = self._cache_layout_entry(
                            cache_entries,
                            layout,
                            runtime_url=str(post.get("url") or ""),
                            name=(
                                layout.name
                                if opts.layout_scope == "all"
                                else current_layout_display_name
                            ),
                        )
                    matched_keys_in_layout: set[tuple[str, str]] = set()
                    read_keys_in_layout: set[tuple[str, str]] = set()
                    cached_list = cached_subcharts_by_url.get(
                        layout_groups_mod.normalize_chart_url(
                            layout.url or str(post.get("url") or "") or ""
                        )
                        or "",
                        [],
                    )
                    subcharts = await self._enumerate_subcharts_with_retry(
                        automator,
                        label=layout.name,
                        retries=1,
                        fallback_url=layout_url,
                    )
                    # Header emitted AFTER enumeration so the summary can carry the
                    # subchart count. Skipped on the degraded (load-failed) path,
                    # which has no mode annotation — matches prior behaviour.
                    if mode_annotation is not None:
                        # UI gets a one-line header; HTML gets a <details> summary instead of a duplicate event
                        self._emit_layout_header(
                            name=layout.name,
                            mode=mode_annotation,
                            url=str(post.get("url") or "—"),
                            subchart_count=len(subcharts),
                        )
                    if subcharts:
                        # 列舉結果直接進 log：下次出事能分辨是列舉錯還是貼圖時讀錯（2026-10-19）
                        self._exec_log(self._subchart_roster_text(subcharts, cached_list))
                        # 版面加／刪子圖後名稱標記數沒跟著改＝多出的格子模式不明（2026-12-01）
                        marker_note = self._layout_marker_count_note(layout.name, len(subcharts))
                        if marker_note:
                            self._exec_log(marker_note)
                    if not subcharts:
                        self._exec_log(
                            f"【警告】版面「{layout.name}」無法取得子圖清單"
                            f"{'（目前為降級頁面）' if degraded_current_layout else ''}。"
                        )
                        prev_layout_label = layout.name
                        prev_layout_modified = False
                        continue
                    layout_modified = False
                    for sub in subcharts:
                        _beat()
                        if self._batch_should_stop():
                            self._exec_log("【已停止】使用者中止批次。")
                            stop_all = True
                            break
                        current_layout_name = (await automator.get_current_layout_name() or "").upper()
                        if locked_layout_name and current_layout_name and current_layout_name != locked_layout_name:
                            self._exec_log(
                                "【中止】偵測到版面已變更（預期與實際不符），停止此版面後續子圖。"
                            )
                            break
                        layout_mode = self._resolve_layout_mode_for_subchart(
                            layout.name, sub.index
                        )
                        await automator.activate_subchart(sub.index)
                        search_symbol = await self._read_subchart_symbol_with_retry(
                            automator,
                            expected_symbol=sub.symbol,
                            subchart_index=sub.index,
                        )
                        # 同版面同模式已讀過同一 symbol＝多半 activation 沒落在這格（2026-10-19
                        # FDBJmrgA #2 讀成 #0 的 ZN1!）。真實點擊重讀最多 3 次；仍重複 → 由上次掃描
                        # 的快取裁判：快取說這格本來就是同一個 → 走後面【略過｜重複】；快取說不同
                        #（或沒快取）→ 記【失敗｜子圖讀取】進失敗清單（chain 會補掃）、不寫快取。
                        read_key = (search_symbol.upper(), layout_mode) if search_symbol else None
                        if read_key and read_key in read_keys_in_layout:
                            reread = await automator.reactivate_and_read(
                                sub.index, baseline=search_symbol, attempts=3
                            )
                            if reread and reread.upper() != search_symbol.upper():
                                self._exec_log(
                                    f"【子圖｜重讀】#{sub.index} 原讀 {search_symbol} → {reread}"
                                    "（真實點擊重新 activate 後工具列已變）"
                                )
                                search_symbol = reread
                                read_key = (search_symbol.upper(), layout_mode)
                        if read_key and read_key in read_keys_in_layout:
                            cached_sym = cached_list[sub.index] if sub.index < len(cached_list) else ""
                            if not (cached_sym and self._symbols_compatible(cached_sym, search_symbol)):
                                u = str(post.get("url") or "—")
                                reason = f"快取記錄此格為 {cached_sym}" if cached_sym else "無快取可比對"
                                self._log_event(
                                    "error",
                                    "失敗｜子圖讀取",
                                    f"#{sub.index} 讀到 {search_symbol}，與同版面前面子圖重複（{reason}）",
                                    layout=layout.name,
                                    subchart=sub.index,
                                    ticker=search_symbol,
                                    detail=(
                                        f"URL={u}\n圖上={search_symbol}\n模式={layout_mode}\n"
                                        f"列舉={sub.symbol or '—'}\n快取={cached_sym or '—'}\n"
                                        "原因：真實點擊重讀 3 次，工具列仍是同版面已處理過的 symbol——"
                                        "activation 沒落在這格或列舉錯格；此版面子圖清單不寫入快取，"
                                        "整輪以失敗計（chain auto-retry 會補掃此版面）"
                                    ),
                                )
                                results.append(
                                    BatchResultItem(
                                        item=WorkItem(
                                            ticker=search_symbol,
                                            monday=mondays[0],
                                            codes={},
                                            available_days=[],
                                            layout_id=layout.id,
                                            layout_name=layout.name,
                                            subchart_index=sub.index,
                                            subchart_symbol=search_symbol,
                                            chart_url=str(post.get("url") or "") or None,
                                        ),
                                        status="failed",
                                        message=(
                                            f"失敗｜子圖讀取：#{sub.index} 重複讀到 {search_symbol}（{reason}）"
                                        ),
                                    )
                                )
                                if cache_entry is not None:
                                    cache_entry["suspect"] = True
                                continue
                        if read_key:
                            read_keys_in_layout.add(read_key)
                        if search_symbol:
                            seen_symbols.add(search_symbol)
                        if cache_entry is not None:
                            title = self._subchart_title(search_symbol, sub.symbol)
                            if title:
                                cache_entry["subcharts"].append(title)
                        if self._is_formula_symbol(search_symbol):
                            u = str(post.get("url") or "—")
                            self._log_event(
                                "skip",
                                "略過｜公式圖",
                                f"{search_symbol}",
                                layout=layout.name,
                                subchart=sub.index,
                                ticker=search_symbol,
                                detail=(
                                    f"URL={u}\n圖上={search_symbol}\n"
                                    f"原因：圖表上的 symbol 為公式（多商品以算術運算子組合），非單一商品，略過此子圖"
                                ),
                            )
                            continue
                        target_ticker, is_futures_alias = self._resolve_target_ticker_for_subchart(
                            search_symbol, opts, layout_mode=layout_mode
                        )
                        chosen = search_symbol if target_ticker else None
                        if chosen and _symbol_resolve.alias_lookup(search_symbol)[1] == "implicit":
                            self._exec_log(
                                f"【alias｜隱含】 {search_symbol} 未登錄 alias map，依「1!」尾碼視為期貨連續合約"
                                f" → DB ticker {target_ticker}（{layout_mode} 模式）"
                            )
                        if not chosen:
                            alias_entry, alias_source = _symbol_resolve.alias_lookup(search_symbol)
                            u = str(post.get("url") or "—")
                            if alias_entry is not None:
                                available = sorted(k for k, v in alias_entry.items() if v)
                                if opts.ticker_scope == "ticker":
                                    mapped = alias_entry.get(layout_mode)
                                    reason = (
                                        f"alias[{layout_mode}]={mapped or '—'}, "
                                        f"與目標 ticker={opts.ticker or '—'} 不符"
                                    )
                                elif alias_source == "implicit":
                                    reason = (
                                        f"「1!」尾碼視為期貨連續合約（隱含 alias，未登錄 FUTURES_ALIAS_MAP）；"
                                        f"{layout_mode} 模式的 DB ticker 從 symbol 推不出來，請在 symbol_resolve.py 的"
                                        f" FUTURES_ALIAS_MAP 補 equity／index 對應"
                                        f"（futures 模式可直接貼 {alias_entry.get('futures') or '—'}）"
                                    )
                                else:
                                    reason = (
                                        f"alias map 中此 symbol 在 {layout_mode} 模式下無對應 ticker"
                                        + (f"（可用模式：{', '.join(available)}）" if available else "（此 root 三種模式皆無對應，需先匯入相關資料）")
                                    )
                                self._log_event(
                                    "skip",
                                    "略過｜alias 缺項",
                                    f"{search_symbol or '—'} ({layout_mode} 無映射)",
                                    layout=layout.name,
                                    subchart=sub.index,
                                    ticker=search_symbol,
                                    detail=f"URL={u}\n模式={layout_mode}\n原因：{reason}",
                                )
                                continue
                            parsed = self._extract_ticker_from_symbol(search_symbol)
                            if opts.ticker_scope == "ticker":
                                reason = (
                                    f"圖上 symbol 與目標 ticker 不符（解析={parsed or '—'}, "
                                    f"目標={opts.ticker or '—'}）"
                                )
                            else:
                                reason = f"無法從 symbol 解析出 ticker（圖上={search_symbol or '—'}）"
                            self._log_event(
                                "skip",
                                "略過｜未匹配",
                                f"{search_symbol or '—'}",
                                layout=layout.name,
                                subchart=sub.index,
                                ticker=search_symbol,
                                detail=f"URL={u}\n原因：{reason}",
                            )
                            continue
                        chosen_key = (chosen.upper(), layout_mode)
                        if chosen_key in matched_keys_in_layout:
                            u = str(post.get("url") or "—")
                            self._log_event(
                                "skip",
                                "略過｜重複",
                                f"{chosen} ({layout_mode} 同版面已處理)",
                                layout=layout.name,
                                subchart=sub.index,
                                ticker=target_ticker,
                                detail=(
                                    f"URL={u}\n圖上={chosen}\nticker={target_ticker}\n"
                                    f"模式={layout_mode}\n原因：同版面前面子圖在相同模式下已處理過此 symbol"
                                ),
                            )
                            continue
                        matched_keys_in_layout.add(chosen_key)
                        matched_subcharts += 1

                        if self._batch_should_stop():
                            self._exec_log("【已停止】使用者中止批次。")
                            stop_all = True
                            break
                        # Pin legend/indicator scope to this pane only; otherwise collection
                        # falls back to document and scans every subchart on the layout.
                        automator.set_indicator_scope_subchart(sub.index)
                        try:
                            locked_sc = await self._lock_target_subchart_context(
                                automator,
                                subchart_index=sub.index,
                                expected_symbol=sub.symbol or target_ticker,
                            )
                            if not locked_sc:
                                self._exec_log(
                                    f"【警告】子圖#{sub.index} 無法鎖定 symbol（{sub.symbol or '—'}），"
                                    "略過該子圖之 GEX 掃描與寫入。"
                                )
                                continue
                            if not await automator.pin_indicator_scope_to_subchart(sub.index):
                                self._exec_log(
                                    f"【警告】子圖#{sub.index} scope pin 失敗，略過該子圖之 GEX 掃描與寫入。"
                                )
                                continue
                            org_cleanup = opts.organize_indicators and not opts.dry_run
                            keep_mondays = (
                                self._compute_cleanup_keep_mondays(4) if org_cleanup else None
                            )

                            # Pre-fetch every target week's codes once so the sweep
                            # callback never hits the DB while the Properties
                            # dialog is open (keeps the dialog lifetime tight).
                            codes_by_monday: dict[date, dict[str, str | None]] = {
                                m: db.fetch_tv_codes_for_week(ticker=target_ticker, monday=m)
                                for m in mondays
                            }
                            url_for_log = str(post.get("url") or "—")
                            chart_url_for_item = str(post.get("url") or "") or None

                            def _db_skip_reason(target_monday: date) -> str:
                                if target_ticker.upper() not in known_tickers:
                                    return f"資料庫中無 ticker={target_ticker} 的資料"
                                return (
                                    f"資料庫有 ticker={target_ticker}，但此週（{target_monday}~"
                                    f"{(target_monday + timedelta(days=4))}）皆無 TV Code"
                                )

                            def _build_item(target_monday: date) -> WorkItem:
                                codes_ = codes_by_monday.get(target_monday) or {}
                                return WorkItem(
                                    ticker=target_ticker,
                                    monday=target_monday,
                                    codes=codes_,
                                    available_days=[
                                        d for d, c in codes_.items() if c
                                    ],
                                    layout_id=layout.id,
                                    layout_name=layout.name,
                                    subchart_index=sub.index,
                                    subchart_symbol=chosen,
                                    chart_url=chart_url_for_item,
                                    is_futures=is_futures_alias,
                                )

                            async def on_target_row(
                                row_monday: date,
                                levels: dict[str, str | None],
                            ) -> bool:
                                """Sweep callback: existing row at ``row_monday`` matches a target week.

                                Dialog is **already open** by the sweep. We must close it
                                (save=True if we fill, save=False otherwise) before returning.
                                """
                                codes = codes_by_monday.get(row_monday) or {}
                                available = [day for day, code in codes.items() if code]
                                if not available:
                                    await automator.close_settings(save=False)
                                    self._log_event(
                                        "skip",
                                        "略過｜資料庫",
                                        f"{target_ticker} 週一起={row_monday}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n原因：{_db_skip_reason(row_monday)}"
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=_build_item(row_monday),
                                            status="skipped",
                                            message="略過｜資料庫",
                                        )
                                    )
                                    return False

                                indicator_date, indicator_start_time = (
                                    self._resolve_indicator_start(
                                        target_ticker, row_monday, is_futures_alias
                                    )
                                )
                                expected_date_iso = indicator_date.isoformat()
                                try:
                                    got_date_raw, _got_time = await automator.read_weekly_start_datetime()
                                except Exception:
                                    got_date_raw = None
                                got_date = (got_date_raw or "").strip()
                                # 起始日被修正時記下原值（之後即使滿格也要 save）。
                                reanchored_from: str | None = None
                                fix_err: str | None = None
                                if (
                                    got_date
                                    and got_date != expected_date_iso
                                    and opts.organize_indicators
                                    and opts.dry_run
                                ):
                                    await automator.close_settings(save=False)
                                    self._log_event(
                                        "preview",
                                        "預覽｜週期不符",
                                        f"週一起={row_monday} 起始 {got_date} → 將修正為 "
                                        f"{expected_date_iso} {indicator_start_time}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n既有指標起始={got_date}\n"
                                            f"執行時將改為：{expected_date_iso} {indicator_start_time}，再補缺的天"
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=replace(
                                                _build_item(row_monday),
                                                preview_status=(
                                                    f"預覽：週期不符，執行將修正起始為 "
                                                    f"{expected_date_iso} {indicator_start_time}"
                                                ),
                                            ),
                                            status="skipped",
                                            message="preview_would_reanchor",
                                        )
                                    )
                                    return False
                                if got_date and got_date != expected_date_iso and org_cleanup:
                                    # 「寫入前整理」勾選：把既有指標的起始日原地改成規則值
                                    # （對話框已開著），保留已填的各天值與 TO FUTURE。
                                    # 讀回不符才退回下面的「失敗｜週期不符」。
                                    try:
                                        await automator.set_weekly_start_date(
                                            monday=indicator_date,
                                            time_str=indicator_start_time,
                                        )
                                        fixed_date_raw, fixed_time_raw = (
                                            await automator.read_weekly_start_datetime()
                                        )
                                        fixed_date = (fixed_date_raw or "").strip()
                                        fixed_time = (fixed_time_raw or "").strip()
                                        if (
                                            fixed_date == expected_date_iso
                                            and fixed_time == indicator_start_time.strip()
                                        ):
                                            reanchored_from = got_date
                                        else:
                                            fix_err = (
                                                f"修正後讀回 {fixed_date or '-'} {fixed_time or '-'}"
                                            )
                                    except Exception as _fix_exc:  # noqa: BLE001
                                        fix_err = str(_fix_exc).replace("\n", " ")[:200]
                                    if reanchored_from is not None:
                                        self._log_event(
                                            "info",
                                            "修正｜週期不符",
                                            f"週一起={row_monday} 起始 {got_date} → "
                                            f"{expected_date_iso} {indicator_start_time}",
                                            layout=layout.name,
                                            subchart=sub.index,
                                            ticker=target_ticker,
                                            detail=(
                                                f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                                f"週一起={row_monday}\n原起始={got_date}\n"
                                                f"已改為：{expected_date_iso} {indicator_start_time}"
                                                "（保留既有各天值，接著補缺的天）"
                                            ),
                                        )
                                        got_date = expected_date_iso
                                if got_date and got_date != expected_date_iso:
                                    await automator.close_settings(save=False)
                                    msg = (
                                        "existing 指標週期不符，已中止以避免誤判 skip: "
                                        f"expected={expected_date_iso}, opened={got_date}"
                                    )
                                    if fix_err:
                                        msg += f"；自動修正失敗：{fix_err}"
                                    self._log_event(
                                        "error",
                                        "失敗｜週期不符",
                                        f"週一起={row_monday} expected={expected_date_iso} opened={got_date}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n原因：{msg}"
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=_build_item(row_monday),
                                            status="failed",
                                            message=msg,
                                        )
                                    )
                                    return False

                                missing_only_codes = {
                                    day: (
                                        None
                                        if (levels.get(day) or "").strip()
                                        else code
                                    )
                                    for day, code in codes.items()
                                }
                                codes_to_fill = (
                                    missing_only_codes
                                    if opts.skip_filled_days
                                    else dict(codes)
                                )
                                item = _build_item(row_monday)
                                if all(c is None for c in missing_only_codes.values()):
                                    # WEEKLY GEX LEVELS already fully populated, but the
                                    # TO FUTURE Ratio/Offset still needs to be (re-)written
                                    # for today's column on futures-alias subcharts —
                                    # don't let "weekly cache hit" mask that.
                                    to_future_wrote = False
                                    try:
                                        to_future_wrote = await self._maybe_fill_to_future(
                                            automator=automator,
                                            chosen=chosen,
                                            layout_mode=layout_mode,
                                            row_monday=row_monday,
                                            layout_name=layout.name,
                                            sub_index=sub.index,
                                            target_ticker=target_ticker,
                                            url_for_log=url_for_log,
                                            opts=opts,
                                        )
                                    except Exception as _tof_exc:  # noqa: BLE001
                                        self._log_event(
                                            "error",
                                            "失敗｜TO FUTURE",
                                            f"{chosen} {row_monday}: {_tof_exc}",
                                            layout=layout.name,
                                            subchart=sub.index,
                                            ticker=target_ticker,
                                            detail=(
                                                f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                                f"錯誤（WEEKLY GEX LEVELS 已是滿格）：{_tof_exc}"
                                            ),
                                        )
                                    saved_any = to_future_wrote or reanchored_from is not None
                                    await automator.close_settings(save=saved_any)
                                    self._log_event(
                                        "skip",
                                        "略過｜快取",
                                        f"週一起={row_monday}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n原因：該週可填欄位皆已有值（單次掃描內偵測）"
                                            + ("\nTO FUTURE：已同步寫入今日欄位" if to_future_wrote else "")
                                            + (
                                                f"\n起始日：已由 {reanchored_from} 修正為 {expected_date_iso}"
                                                if reanchored_from is not None
                                                else ""
                                            )
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=item,
                                            status="done" if reanchored_from is not None else "skipped",
                                            message=(
                                                "起始日已修正（各天欄位已滿）"
                                                if reanchored_from is not None
                                                else "該週可用天皆已有值"
                                            ),
                                        )
                                    )
                                    return saved_any

                                if opts.dry_run:
                                    planned = [
                                        d for d in _DAY_ORDER if missing_only_codes.get(d)
                                    ]
                                    fills = self._abbr_weekday_labels(planned)
                                    # TO FUTURE preview while dialog still open.
                                    try:
                                        await self._maybe_fill_to_future(
                                            automator=automator,
                                            chosen=chosen,
                                            layout_mode=layout_mode,
                                            row_monday=row_monday,
                                            layout_name=layout.name,
                                            sub_index=sub.index,
                                            target_ticker=target_ticker,
                                            url_for_log=url_for_log,
                                            opts=opts,
                                        )
                                    except Exception:
                                        # Preview must never break the main scan.
                                        pass
                                    await automator.close_settings(save=False)
                                    self._log_event(
                                        "preview",
                                        "預覽",
                                        f"週一起={row_monday} 將填 {fills}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n執行時將填：{fills}"
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=replace(
                                                item,
                                                preview_status=f"預覽：執行將填 {fills}",
                                            ),
                                            status="skipped",
                                            message="preview_would_fill",
                                        )
                                    )
                                    return False

                                try:
                                    filled_days = await automator.fill_weekly_levels(
                                        codes_to_fill,
                                        clear_missing=False,
                                    )
                                    # TO FUTURE auto-fill (futures alias subcharts, current week only).
                                    # Runs while the dialog is still open so the save below persists both.
                                    try:
                                        await self._maybe_fill_to_future(
                                            automator=automator,
                                            chosen=chosen,
                                            layout_mode=layout_mode,
                                            row_monday=row_monday,
                                            layout_name=layout.name,
                                            sub_index=sub.index,
                                            target_ticker=target_ticker,
                                            url_for_log=url_for_log,
                                            opts=opts,
                                        )
                                    except Exception as _tof_exc:  # noqa: BLE001
                                        self._log_event(
                                            "error",
                                            "失敗｜TO FUTURE",
                                            f"{chosen} {row_monday}: {_tof_exc}",
                                            layout=layout.name,
                                            subchart=sub.index,
                                            ticker=target_ticker,
                                            detail=(
                                                f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                                f"錯誤（不影響 WEEKLY GEX LEVELS 寫入）：{_tof_exc}"
                                            ),
                                        )
                                    await automator.close_settings(save=True)
                                except Exception as exc:  # noqa: BLE001
                                    try:
                                        await automator.close_settings(save=False)
                                    except Exception:
                                        pass
                                    err = str(exc).replace("\n", " ")
                                    if len(err) > 200:
                                        err = err[:197] + "…"
                                    self._log_event(
                                        "error",
                                        "失敗",
                                        f"週一起={row_monday} {err}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\nticker={target_ticker}\n"
                                            f"週一起={row_monday}\n錯誤：{err}"
                                        ),
                                    )
                                    results.append(
                                        BatchResultItem(
                                            item=item,
                                            status="failed",
                                            message=str(exc),
                                        )
                                    )
                                    return False

                                fills = (
                                    self._abbr_weekday_labels(filled_days)
                                    if filled_days
                                    else "—"
                                )
                                if is_futures_alias:
                                    start_line = (
                                        f"  週一起：{row_monday}  指標起始：{indicator_date} {indicator_start_time}"
                                        f"（期貨：{chosen}）  已寫入：{fills}"
                                    )
                                else:
                                    start_line = (
                                        f"  週一起：{row_monday}  開盤時間：{indicator_start_time}"
                                        f"  已寫入：{fills}"
                                    )
                                self._log_event(
                                    "done",
                                    "更新 GEX 指標欄位",
                                    f"週一起={row_monday} 已寫入 {fills}",
                                    layout=layout.name,
                                    subchart=sub.index,
                                    ticker=target_ticker,
                                    detail=(
                                        f"URL={url_for_log}\n圖上商品：{chosen}  DB ticker：{target_ticker}\n"
                                        f"{start_line.strip()}"
                                        + (
                                            f"\n起始日：已由 {reanchored_from} 修正為 {expected_date_iso}"
                                            if reanchored_from is not None
                                            else ""
                                        )
                                    ),
                                )
                                results.append(
                                    BatchResultItem(item=item, status="done")
                                )
                                return True

                            subchart_cache = await automator.build_weekly_gex_subchart_cache(
                                keep_mondays=keep_mondays,
                                dedupe_duplicates=org_cleanup,
                                target_mondays=set(mondays),
                                on_target_row=on_target_row,
                            )
                            if subchart_cache.modified_via_callback:
                                layout_modified = True

                            if org_cleanup:
                                removed = subchart_cache.removed_expired
                                pending = subchart_cache.expired_pending
                                dup_removed = subchart_cache.removed_duplicates
                                if removed > 0 or dup_removed > 0:
                                    layout_modified = True
                                if removed > 0 or dup_removed > 0 or pending > 0:
                                    cutoff_iso = (
                                        keep_mondays[0].isoformat()
                                        if keep_mondays
                                        else "—"
                                    )
                                    parts: list[str] = []
                                    if removed > 0:
                                        parts.append(f"過期 {removed}")
                                    if dup_removed > 0:
                                        parts.append(f"重複週 {dup_removed}")
                                    if pending > 0:
                                        parts.append(f"未能刪除 {pending}")
                                    summary = "已清理：" + "、".join(parts)
                                    self._log_event(
                                        "info",
                                        "清理｜寫入前",
                                        summary,
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"cutoff={cutoff_iso}\n{summary}"
                                        ),
                                    )
                                if dup_removed > 0:
                                    self._log_event(
                                        "info",
                                        "清理｜重複週",
                                        f"已移除 {dup_removed} 個重複週指標（保留先掃到的）",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"原因：同一週於 legend 上出現多次，保留第一個出現的 row"
                                        ),
                                    )
                                if pending > 0:
                                    self._log_event(
                                        "error",
                                        "清理失敗｜DOM",
                                        f"{pending} 個過期指標仍在",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"原因：Properties 對話框已開啟但 Delete 按鈕未生效（{pending} 個過期指標仍在）"
                                        ),
                                    )

                            for monday in mondays:
                                if self._batch_should_stop():
                                    self._exec_log("【已停止】使用者中止批次。")
                                    stop_all = True
                                    break
                                if monday in subchart_cache.handled_target_mondays:
                                    # Already processed during the sweep (existing
                                    # row updated, previewed, or skipped). Don't
                                    # double-process via create-new path.
                                    continue
                                codes = codes_by_monday.get(monday) or {}
                                available = [day for day, code in codes.items() if code]
                                if not available:
                                    self._log_event(
                                        "skip",
                                        "略過｜資料庫",
                                        f"{target_ticker} 週一起={monday}",
                                        layout=layout.name,
                                        subchart=sub.index,
                                        ticker=target_ticker,
                                        detail=(
                                            f"URL={url_for_log}\n圖上={chosen}\nticker={target_ticker}\n"
                                            f"週一起={monday}\n原因：{_db_skip_reason(monday)}"
                                        ),
                                    )
                                    continue
                                item = _build_item(monday)
                                result = await self._apply_work_item_with_retry(
                                    automator,
                                    item,
                                    skip_if_has_values=opts.skip_filled_days,
                                    max_retry=2,
                                    subchart_cache=subchart_cache,
                                    dry_run=opts.dry_run,
                                )
                                results.append(result)
                                _beat()  # 每寫完一週打一次心跳，長版面不誤觸 watchdog
                                if not opts.dry_run and result.status == "done":
                                    layout_modified = True
                        finally:
                            automator.set_indicator_scope_subchart(None)
                            await automator.clear_indicator_scope_marker()
                        if stop_all:
                            break
                    else:
                        # 子圖迴圈完整跑完（未 break）→ 子圖標題清單可信，寫入快取。
                        if cache_entry is not None:
                            cache_entry["complete"] = True

                    prev_layout_label = layout.name
                    prev_layout_modified = layout_modified
                    if stop_all:
                        break

                except Exception as exc:  # noqa: BLE001
                    # Aw Snap 中途炸出（例：Locator.count: Target crashed）不能讓整輪
                    # 陪葬：略過此版面，下一版面 loop 頂端會再嘗試恢復頁面；連續救不
                    # 回來由 consecutive_crash_skips 判定瀏覽器已死。非 crash 類例外
                    # 照舊往上拋。
                    is_crash = automator._is_crash_exc(exc)
                    if not is_crash:
                        try:
                            is_crash = await automator.page_looks_crashed()
                        except Exception:
                            is_crash = False
                    if not is_crash:
                        raise
                    self._exec_log(
                        f"【CDP｜renderer 崩潰】版面「{layout.name}」處理中斷，"
                        f"略過此版面（{type(exc).__name__}: {exc}）"
                    )
                    prev_layout_label = layout.name
                    prev_layout_modified = False
                    _note_crash_skip(layout)
                    consecutive_crash_skips += 1
                    if (
                        consecutive_crash_skips >= 3
                        or not automator.browser_connected()
                    ) and await self._try_respawn_browser(automator):
                        consecutive_crash_skips = 0
                        continue
                    if consecutive_crash_skips >= 3:
                        self._exec_log(
                            f"【CDP｜renderer 崩潰】連續 {consecutive_crash_skips} 個版面"
                            "救不回來——瀏覽器可能已死，中止整輪（其餘版面未掃）。"
                        )
                        aborted_by_crash = True
                        stop_all = True
                        break
                    continue
            if (
                not opts.dry_run
                and prev_layout_modified
                and automator.browser_connected()
            ):
                self._exec_log(f"【已儲存版面】{prev_layout_label or '—'}（批次結束）")
                await automator.save_current_layout()

            if aborted_by_crash:
                # 中止＝尾端重試沒機會跑、後面的版面沒掃——全部記入失敗清單，
                # 讓 last_scan_failed.json／`/paste retry-failed` 看得到（2026-08-07
                # 踩坑：中止後帳面 failed=1 只剩指標失敗，20+ 個未掃版面隱形）。
                seen_keys = {
                    (c.get("url") or "").strip() or c.get("layout_name")
                    for c in crash_failed_layouts
                }
                for lay in layouts[layout_idx + 1:]:
                    key = (lay.url or "").strip() or lay.name
                    if not key or key in seen_keys:
                        continue
                    seen_keys.add(key)
                    crash_failed_layouts.append(
                        {
                            "url": lay.url or "",
                            "layout_name": lay.name,
                            "message": "瀏覽器死亡中止整輪，此版面未掃",
                        }
                    )

            self._flush_layout_groups_cache(opts, layouts, cache_entries, stop_all)

            self._last_phase_b_symbols = sorted(seen_symbols)
            self._last_phase_b_matched_subcharts = matched_subcharts
            self._last_phase_b_crash_layouts = crash_failed_layouts
            done = sum(1 for r in results if r.status == "done")
            skipped = sum(1 for r in results if r.status == "skipped")
            failed = sum(1 for r in results if r.status == "failed")
            return BatchReport(
                total=len(results),
                done=done,
                skipped=skipped,
                failed=failed,
                items=results,
            )
        finally:
            if watchdog_task is not None:
                watchdog_task.cancel()
            try:
                await automator.close()
            except Exception:
                # 瀏覽器被 watchdog 砍掉後 close 可能拋錯——不能讓它蓋掉 report。
                pass

    # ---------- 版面分組快取同步（掃圖流程附帶更新；GUI 與每日 CLI 共用此 flow） ----------

    @staticmethod
    def _cache_layout_entry(
        cache_entries: dict[str, dict],
        layout: LayoutInfo,
        runtime_url: str,
        name: str,
    ) -> dict | None:
        """登記本次掃描看到的版面；回傳 entry 供子圖標題累積（無法定位 URL 時回 None）."""
        url = layout_groups_mod.normalize_chart_url(layout.url or runtime_url or "")
        if not url:
            return None
        entry = cache_entries.setdefault(url, {"name": "", "subcharts": [], "complete": False})
        # 空名（例：urls scope 的合成 URL:xxx 標籤）留空，讓快取沿用既有名稱。
        if name.strip():
            entry["name"] = name.strip()
        return entry

    @staticmethod
    def _load_cached_subcharts() -> dict[str, list[str]]:
        """layout_list.json 的 url → 子圖標題清單（讀失敗回空 dict，不擋流程）."""
        try:
            state = layout_groups_mod.load_layout_groups()
        except Exception:
            return {}
        return {l.url: list(l.subcharts or []) for l in state.scanned_layouts if l.url}

    @classmethod
    def _subchart_roster_text(cls, subcharts: list, cached: list[str]) -> str:
        """【子圖清單】一行：本輪列舉結果＋與上次快取的比對（純函式，可測）."""
        parts = [
            f"#{s.index} {s.symbol or '—'}"
            + ("（可疑重複）" if getattr(s, "suspect_duplicate", False) else "")
            for s in subcharts
        ]
        if not cached:
            verdict = "無快取可比對"
        else:
            mism = [
                f"#{i} 快取={c}"
                for i, (s, c) in enumerate(zip(subcharts, cached))
                if s.symbol and c and not cls._symbols_compatible(c, s.symbol)
            ]
            if mism:
                verdict = "與快取不一致（" + "；".join(mism) + "）"
            elif len(cached) == len(subcharts):
                verdict = "與快取一致"
            else:
                verdict = f"與快取數量不同（快取 {len(cached)}、本輪 {len(subcharts)}）"
        return "【子圖清單】" + "  ".join(parts) + f"｜{verdict}"

    @staticmethod
    def _subchart_title(search_symbol: str | None, fallback: str | None) -> str:
        return layout_groups_mod.subchart_title(search_symbol or fallback or "")

    def _flush_layout_groups_cache(
        self,
        opts: BatchOptions,
        layouts: list[LayoutInfo],
        cache_entries: dict[str, dict],
        stop_all: bool,
    ) -> None:
        """掃圖流程收尾：把看到的版面（含子圖標題）同步進版面清單檔.

        scope=all 且完整跑完 → full 同步（清單整批替換，手動新增項目保留）。
        中止／局部 scope／版面清單降級 → 只 upsert 不刪。只寫清單檔，
        不動使用者的群組檔——群組內解析不到的 id 由 UI 顯示「已過期」。
        """
        try:
            results = [
                layout_groups_mod.GroupLayout(
                    name=entry["name"],
                    url=url,
                    layout_id=layout_groups_mod.chart_id_from_url(url),
                    source="scan",
                    # 子圖迴圈沒跑完、或有子圖讀取可疑（重複且與快取不符）的版面，不覆蓋
                    # 舊子圖清單（留空 → 沿用快取）。
                    subcharts=(
                        list(entry["subcharts"])
                        if entry["complete"] and not entry.get("suspect")
                        else []
                    ),
                )
                for url, entry in cache_entries.items()
            ]
            if not results:
                return
            degraded = len(layouts) == 1 and layouts[0].id in ("current", "active")
            full = opts.layout_scope == "all" and not stop_all and not degraded
            summary = layout_groups_mod.apply_scan_results_to_disk(
                results,
                full=full,
                scanned_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            msg = (
                f"【版面分組｜同步】版面快取已更新（{'全量' if full else '局部'}）："
                f"{summary['cache']} 個版面"
            )
            if summary["expired"]:
                msg += (
                    f"\n  {summary['expired']} 個群組項目已過期（版面已不存在），"
                    "請至版面分組手動移除"
                )
            self._exec_log(msg)
        except Exception as exc:
            self._exec_log(f"【版面分組｜同步】快取更新失敗：{exc}")

    def _work_items_from_dry_run_report(self, report: BatchReport) -> list[WorkItem]:
        """Turn batch dry-run results into preview table rows (with ``preview_status``)."""
        out: list[WorkItem] = []
        for r in report.items:
            it = r.item
            if r.status == "failed":
                msg = (r.message or "").strip().replace("\n", " ")
                if len(msg) > 120:
                    msg = msg[:117] + "…"
                ps = it.preview_status or f"失敗：{msg}"
                out.append(replace(it, preview_status=ps))
                continue
            if r.status == "skipped":
                if it.preview_status:
                    out.append(it)
                    continue
                m = (r.message or "").strip()
                if m == "該週可用天皆已有值":
                    out.append(replace(it, preview_status="略過：圖上該週欄位已有值"))
                elif m.startswith("skip_quota"):
                    out.append(replace(it, preview_status="略過：指標配額"))
                else:
                    out.append(replace(it, preview_status=f"略過：{m[:96]}"))
                continue
            if r.status == "done":
                out.append(replace(it, preview_status="（預覽不應標記為完成）"))
        return out

    async def _phase_b_preview_flow(self, opts: BatchOptions) -> list[WorkItem]:
        dry = replace(
            opts,
            dry_run=True,
            apply_visibility_preset=False,
        )
        report = await self._phase_b_scan_flow(dry)
        return self._dedupe_phase_b_items(self._work_items_from_dry_run_report(report))

    async def _build_phase_b_items(
        self,
        automator: PlaywrightCDPAutomator,
        opts: BatchOptions,
    ) -> list[WorkItem]:
        mondays = sorted(compute_target_mondays(opts.weeks))
        layouts = await self._resolve_target_layouts(automator, opts)
        self._sync_last_phase_b_layout_snap(layouts)
        items: list[WorkItem] = []
        seen_symbols: set[str] = set()
        matched_subcharts = 0
        for layout_idx, layout in enumerate(layouts):
            layout_url = (layout.url or "").strip() or None
            if not await self._recover_page_if_crashed(
                automator,
                layout_name=layout.name,
                fallback_url=layout_url,
            ):
                continue
            if opts.layout_scope == "active":
                switched = True
            else:
                switched = await automator.load_layout(layout)
            if not switched and layout_idx > 0:
                continue
            current_layout_display_name = (
                await automator.get_current_layout_name() or ""
            ).strip()
            layout = self._with_page_layout_name(
                layout, opts, current_layout_display_name
            )
            locked_layout_name = current_layout_display_name.upper()
            if not locked_layout_name:
                locked_layout_name = layout.name.upper()
            matched_keys_in_layout: set[tuple[str, str]] = set()
            subcharts = await self._enumerate_subcharts_with_retry(
                automator,
                label=layout.name,
                retries=1,
                fallback_url=layout_url,
            )
            if not subcharts:
                continue
            for sub in subcharts:
                current_layout_name = (await automator.get_current_layout_name() or "").upper()
                if locked_layout_name and current_layout_name and current_layout_name != locked_layout_name:
                    break
                await automator.activate_subchart(sub.index)
                search_symbol = await self._read_subchart_symbol_with_retry(
                    automator,
                    expected_symbol=sub.symbol,
                    subchart_index=sub.index,
                )
                if search_symbol:
                    seen_symbols.add(search_symbol)
                if self._is_formula_symbol(search_symbol):
                    continue
                layout_mode = self._resolve_layout_mode_for_subchart(layout.name, sub.index)
                target_ticker, is_futures_alias = self._resolve_target_ticker_for_subchart(
                    search_symbol, opts, layout_mode=layout_mode
                )
                chosen = search_symbol if target_ticker else None
                if not chosen:
                    continue
                chosen_key = (chosen.upper(), layout_mode)
                if chosen_key in matched_keys_in_layout:
                    continue
                matched_keys_in_layout.add(chosen_key)
                matched_subcharts += 1
                snap = await automator.get_runtime_snapshot()
                chart_url = str(snap.get("url") or "") or None
                for monday in mondays:
                    codes = db.fetch_tv_codes_for_week(ticker=target_ticker, monday=monday)
                    available = [day for day, code in codes.items() if code]
                    if not available:
                        continue
                    items.append(
                        WorkItem(
                            ticker=target_ticker,
                            monday=monday,
                            codes=codes,
                            available_days=available,
                            layout_id=layout.id,
                            layout_name=layout.name,
                            subchart_index=sub.index,
                            subchart_symbol=chosen,
                            chart_url=chart_url,
                            is_futures=is_futures_alias,
                        )
                    )
        self._last_phase_b_symbols = sorted(seen_symbols)
        self._last_phase_b_matched_subcharts = matched_subcharts
        return items

    @staticmethod
    def _symbol_matches_ticker(symbol: str | None, ticker: str) -> bool:
        return _symbol_resolve.symbol_matches_ticker(symbol, ticker)

    @staticmethod
    def _dedupe_phase_b_items(items: list[WorkItem]) -> list[WorkItem]:
        """Remove accidental duplicate execution targets from scan results."""
        seen: set[tuple] = set()
        out: list[WorkItem] = []
        for it in items:
            key = (
                it.layout_name or it.layout_id or "current",
                it.subchart_index if it.subchart_index is not None else -1,
                it.monday.isoformat(),
                it.ticker,
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        return out

    async def _read_subchart_symbol_with_retry(
        self,
        automator: PlaywrightCDPAutomator,
        *,
        expected_symbol: str | None,
        retries: int = 3,
        delay_sec: float = 0.18,
        subchart_index: int | None = None,
    ) -> str | None:
        """Read symbol after subchart activation with hydration retries.

        工具列值跟列舉值（``expected_symbol``）相容 → 回工具列值。
        工具列穩定顯示另一個 symbol（每次都一樣）→ 不再直接相信列舉值（舊版會回列舉值，
        等於把指標貼到別格還以為是對的，2026-10-19）：有 ``subchart_index`` 就真實點擊
        重新 activate 一次再讀，仍穩定不同 → 相信工具列（它才代表 active chart），並印
        【子圖｜與列舉不符】。工具列空白／跳動 → 退回列舉值（原行為）。
        """
        fallback = (expected_symbol or "").strip()
        reads: list[str] = []
        for _ in range(retries + 1):
            current = (await automator.get_symbol_search_value() or "").strip()
            if current:
                if not fallback or self._symbols_compatible(fallback, current):
                    return current
                reads.append(current)
            await asyncio.sleep(delay_sec)
        if len(reads) >= max(2, retries) and len(set(reads)) == 1:
            stable = reads[0]
            final = stable
            if subchart_index is not None:
                reread = await automator.reactivate_and_read(
                    subchart_index, baseline=stable, attempts=1
                )
                if reread and self._symbols_compatible(fallback, reread):
                    return reread
                final = reread or stable
            self._exec_log(
                f"【子圖｜與列舉不符】#{subchart_index if subchart_index is not None else '?'} "
                f"列舉={fallback} 工具列={final}，以工具列（active chart）為準"
            )
            return final
        # If header symbol is still unstable/blank, trust subchart enumeration value.
        if fallback:
            return fallback
        return reads[-1] if reads else None

