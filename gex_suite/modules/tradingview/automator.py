"""TradingView automator implementations.

This module exposes an abstract contract plus a Playwright/CDP-backed
implementation that can attach to a user-launched Chrome/Brave instance
(``--remote-debugging-port=9222``), then drive TradingView UI actions.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit
import asyncio
import secrets
import re

from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from gex_suite.shared import db
from gex_suite.shared.paths import DATA_DIR

from .browser_paths import cdp_page_count, ensure_cdp_browser, revive_windowless_cdp
from . import session_backup

# Chrome Aw Snap / renderer kill (error code 5 = RESULT_CODE_KILLED_BAD_MESSAGE).
_CRASH_URL_NEEDLES = ("chrome-error://", "chromewebdata")
_CRASH_TEXT_NEEDLES = (
    "糟糕",
    "aw, snap",
    "aw snap",
    "錯誤代碼",
    "error code",
    "顯示這個網頁時發生錯誤",
    "something went wrong while displaying",
)
_CRASH_EXC_NEEDLES = (
    "targetclosed",
    "page crashed",
    "target crashed",
    "has been closed",
    "most likely because of a crash",
)


def _q(s: str) -> str:
    """Escape a string for embedding inside a Playwright text selector
    single-quoted literal, e.g. ``:text('...')`` / ``:has-text('...')``."""
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


@dataclass(frozen=True)
class IndicatorInfo:
    title: str
    start_date: date | None = None


@dataclass(frozen=True)
class LayoutInfo:
    id: str
    name: str
    subtitle: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class SubChartInfo:
    index: int
    symbol: str | None = None
    # 列舉時與前面子圖讀到同一 symbol、真實點擊重讀仍不變（2026-10-19）：widget 貼圖前
    # 會再重讀並由版面快取裁判是真重複（GLD 兩格）還是 activation 沒落在這格。
    suspect_duplicate: bool = False


@dataclass
class WeeklyGexRowSnapshot:
    """One legend row worth of state collected in a single settings open."""

    row_signature: str
    start_iso: str
    levels: dict[str, str | None]


@dataclass
class WeeklyGexSubchartCache:
    """Per-subchart scan: each matched row opened once (date + Mon..Fri levels).

    Optional ``keep_mondays`` window removes expired rows during the same pass
    so batch flows do not run a separate cleanup sweep before each week.
    """

    rows: list[WeeklyGexRowSnapshot]
    probe_complete: bool
    removed_expired: int = 0
    # Expired rows that were detected but could not be deleted via the
    # Properties-dialog Delete button on the final pass. Surfaced separately
    # so the inline cleanup path can warn the user instead of failing silently.
    expired_pending: int = 0
    # Duplicate-canonical-Monday rows removed during the same pass (when
    # ``dedupe_duplicates`` is enabled). The first occurrence is kept.
    removed_duplicates: int = 0
    # Canonical Mondays whose existing row was visited by ``on_target_row``
    # during the sweep — the caller should skip "create new" for these.
    handled_target_mondays: set[date] = field(default_factory=set)
    # True if any ``on_target_row`` callback returned True (i.e. saved settings
    # while the sweep was running) — the parent flow uses this to mark the
    # layout as modified for the trailing layout-save.
    modified_via_callback: bool = False

    @property
    def signature_set(self) -> frozenset[str]:
        return frozenset(r.row_signature for r in self.rows if r.row_signature)


class FavoriteNotFoundError(RuntimeError):
    """Raised when the expected TradingView favorite indicator is missing."""


class IndicatorQuotaExceededError(RuntimeError):
    """Raised when TradingView refuses a new indicator (plan / max indicators)."""


class IndicatorLegendOverflowError(RuntimeError):
    """Raised before an add when the scoped pane's legend shows TV's ``+N`` overflow.

    Rows folded into ``+N`` are ``display:none`` (no bounding box), so every
    visible/scoped collector misses them: existing weeks look absent and a fresh
    row lands hidden too → strict-delta fails and the stray indicator piles up
    run after run (LITE 2026-10-05/06). Abort instead of adding.
    """


class TVAutomator(ABC):
    """Contract every TradingView automator must implement."""

    @abstractmethod
    async def connect(self) -> None:
        """Attach to the running browser (e.g. via CDP)."""

    @abstractmethod
    async def open_ticker(self, symbol: str) -> None:
        """Switch the active chart to ``symbol``."""

    @abstractmethod
    async def open_pine_editor(self) -> None:
        """Open the Pine Script editor pane."""

    @abstractmethod
    async def paste_code(self, code: str) -> None:
        """Replace editor contents with ``code``."""

    @abstractmethod
    async def save_indicator(self, name: str) -> None:
        """Save the currently-edited indicator with ``name``."""

    @abstractmethod
    async def close(self) -> None:
        """Detach (without closing the user's browser)."""


class NotImplementedAutomator(TVAutomator):
    """Placeholder automator that raises ``NotImplementedError``.

    Replace at a later iteration with a Playwright/CDP-backed implementation.
    """

    async def connect(self) -> None:
        raise NotImplementedError("TradingView automator not implemented yet")

    async def open_ticker(self, symbol: str) -> None:
        raise NotImplementedError

    async def open_pine_editor(self) -> None:
        raise NotImplementedError

    async def paste_code(self, code: str) -> None:
        raise NotImplementedError

    async def save_indicator(self, name: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return


class PlaywrightCDPAutomator(TVAutomator):
    """TradingView automator implemented with Playwright CDP attach."""

    def __init__(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        chart_url: str = "https://www.tradingview.com/chart/",
        layout_settle_ms: int = 1200,
    ) -> None:
        self.cdp_url = cdp_url
        self.chart_url = chart_url
        self.layout_settle_ms = max(300, int(layout_settle_ms))
        self._pw = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._debug_dir = DATA_DIR / "tradingview" / "debug"
        self.apply_visibility_preset = True
        self._logger = None  # type: ignore[assignment]
        self._scoped_subchart_index: int | None = None
        self._scope_attr = "data-gex-scope-target"
        self._chart_settings_misopen_count = 0
        self._chart_settings_misopen_limit = 3
        self._primary_modifier_cache: str | None = None
        # Aw Snap / renderer crash (Chrome error code 5): page target usually
        # survives; recover by goto of the last known chart URL.
        self._page_crashed = False
        self._last_chart_url: str | None = None

    def set_logger(self, logger) -> None:
        """Inject an optional callable(str) used for verbose runtime logs."""
        self._logger = logger

    def set_indicator_scope_subchart(self, idx: int | None) -> None:
        """Optionally pin indicator-locator scope to a specific subchart index."""
        if idx is None:
            self._scoped_subchart_index = None
            return
        self._scoped_subchart_index = max(0, int(idx))

    async def pin_indicator_scope_to_subchart(self, idx: int) -> bool:
        """Mark a visible chart-widget as the exclusive indicator search scope."""
        page = self._require_page()
        self._scoped_subchart_index = max(0, int(idx))
        try:
            pinned = await page.evaluate(
                """
                ({targetIdx, scopeAttr}) => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  nodes.forEach((el) => el.removeAttribute(scopeAttr));
                  if (targetIdx < 0 || targetIdx >= nodes.length) return false;
                  nodes[targetIdx].setAttribute(scopeAttr, "1");
                  return true;
                }
                """,
                {"targetIdx": self._scoped_subchart_index, "scopeAttr": self._scope_attr},
            )
            return bool(pinned)
        except Exception:
            return False

    async def clear_indicator_scope_marker(self) -> None:
        """Clear any temporary chart-widget scope marker."""
        page = self._require_page()
        try:
            await page.evaluate(
                """
                (scopeAttr) => {
                  document.querySelectorAll(`[${scopeAttr}]`).forEach((el) => {
                    el.removeAttribute(scopeAttr);
                  });
                }
                """,
                self._scope_attr,
            )
        except Exception:
            pass

    def _log(self, message: str) -> None:
        if self._logger is None:
            return
        try:
            self._logger(message)
        except Exception:
            pass

    async def connect(self) -> None:
        self._pw = await async_playwright().start()
        await self._revive_windowless_browser()
        launched = await self._ensure_cdp_browser()
        self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
        self._context = self._pick_context(self._browser)
        self._page = await self._pick_or_open_page(self._context)
        if launched:
            # 冷啟後 chart 頁要幾秒 hydration，太早開版面對話框會降級成
            # Current-only（同 _revive_windowless_browser 的等待）。
            await asyncio.sleep(5.0)
        self._attach_crash_listener(self._page)
        self._remember_chart_url(self._page.url)
        await self._assert_logged_in()

    async def _ensure_cdp_browser(self) -> bool:
        """Every connect (GUI batch／preview／cleanup／版面分組／開網址 and CLI)
        goes through the shared :func:`browser_paths.ensure_cdp_browser`: no
        browser on the local port → cold-start the shared persistent profile;
        half-dead → kill + relaunch. Returns True when it cold-started one.
        Remote CDP hosts are left alone (we can't launch there)."""
        try:
            parts = urlsplit(self.cdp_url)
            port = parts.port or 9222
        except ValueError:
            return False
        if (parts.hostname or "127.0.0.1") not in ("127.0.0.1", "localhost"):
            return False
        from gex_suite.shared import config as shared_config

        browser = str(shared_config.load_tradingview_config().get("browser") or "chrome")
        status = await asyncio.to_thread(
            ensure_cdp_browser, browser, port=port, log=self._log_or_print
        )
        if status is None:
            raise RuntimeError(
                f"127.0.0.1:{port} 沒有可用的 CDP 瀏覽器，自動啟動 {browser} 失敗"
                "（找不到執行檔，或 port 被非自動化程式佔用）"
            )
        if status == "launched":
            self._log_or_print(f"【CDP｜自動啟動】{port} 沒有瀏覽器 → 已開啟 {browser}（共用 profile）")
        return status == "launched"

    def _attach_crash_listener(self, page: Page) -> None:
        """Best-effort: Playwright fires ``crash`` when the renderer dies."""
        try:
            page.on("crash", lambda: self._mark_page_crashed())
        except Exception:
            pass

    def _mark_page_crashed(self) -> None:
        self._page_crashed = True
        self._log_or_print("【CDP｜renderer 崩潰】收到 page crash 事件")

    def _remember_chart_url(self, url: str | None) -> None:
        u = (url or "").strip()
        if "tradingview.com/chart" in u and not any(n in u for n in _CRASH_URL_NEEDLES):
            self._last_chart_url = u

    @staticmethod
    def _is_crash_exc(exc: BaseException) -> bool:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        blob = f"{name} {msg}"
        return any(n in blob for n in _CRASH_EXC_NEEDLES)

    def browser_connected(self) -> bool:
        """CDP 連線層是否還活著。瀏覽器行程被 watchdog 砍掉（或自己死掉）後為
        False——此時逐版面 reload 沒有意義，唯一出路是整顆重啟＋重連。"""
        try:
            return bool(self._browser and self._browser.is_connected())
        except Exception:
            return False

    async def page_looks_crashed(self) -> bool:
        """True if the active tab is an Aw Snap / dead renderer (or crash flag)."""
        if self._page_crashed:
            return True
        page = self._page
        if page is None:
            return False
        try:
            url = (page.url or "").lower()
        except Exception as exc:
            return self._is_crash_exc(exc) or True
        if any(n in url for n in _CRASH_URL_NEEDLES):
            return True
        try:
            probe = await page.evaluate(
                """() => {
                  const t = (document.title || '') + ' ' + ((document.body && document.body.innerText) || '');
                  return t.slice(0, 800);
                }"""
            )
        except Exception as exc:
            return self._is_crash_exc(exc) or True
        low = str(probe or "").lower()
        return any(n in low for n in _CRASH_TEXT_NEEDLES)

    async def recover_crashed_page(self, fallback_url: str | None = None) -> bool:
        """Reload a chart URL after Aw Snap. Returns True if page looks healthy."""
        page = self._page
        if page is None:
            return False
        target = (
            (fallback_url or "").strip()
            or (self._last_chart_url or "").strip()
            or (self.chart_url or "").strip()
        )
        if not target:
            return False
        self._log_or_print(f"【CDP｜renderer 崩潰】已自動重新載入 URL={target}")
        try:
            await page.goto(target, wait_until="domcontentloaded", timeout=25000)
        except Exception as exc:
            self._log_or_print(f"【CDP｜renderer 崩潰】恢復失敗，goto err={exc!r}")
            return False
        self._page_crashed = False
        self._attach_crash_listener(page)
        self._remember_chart_url(page.url)
        try:
            await page.wait_for_selector(
                "[data-name='chart-widget'], [class*='chart-widget']",
                state="visible",
                timeout=12000,
            )
        except Exception:
            pass
        if await self.page_looks_crashed():
            self._log_or_print("【CDP｜renderer 崩潰】恢復失敗，重新載入後仍是 sad tab")
            return False
        return True

    async def run_with_crash_recovery(
        self,
        factory: Callable[[], Awaitable],
        *,
        fallback_url: str | None = None,
    ):
        """Run ``factory`` once; on crash / sad tab, recover and retry once."""
        if await self.page_looks_crashed():
            if not await self.recover_crashed_page(fallback_url):
                raise RuntimeError("TradingView page crashed and recovery failed")
        try:
            return await factory()
        except Exception as exc:
            if not (self._is_crash_exc(exc) or await self.page_looks_crashed()):
                raise
            if not await self.recover_crashed_page(fallback_url):
                raise
            return await factory()

    async def is_logged_in(self) -> bool:
        """TradingView 登入檢查：登入後才會有 .tradingview.com 的 sessionid
        cookie（cookie 存在 CDP profile 裡）。不依賴 DOM，改版不受影響。"""
        if self._context is None:
            raise RuntimeError("Automator is not connected. Call connect() first.")
        cookies = await self._context.cookies("https://www.tradingview.com/")
        return any(c.get("name") == "sessionid" and c.get("value") for c in cookies)

    async def _assert_logged_in(self) -> None:
        """未登入就 fail fast，讓 chain/GUI 的失敗訊息直接寫明原因，而不是
        之後版面清單打不開、降級 Current-only、total=0 的難解讀失敗。

        登入成功時覆寫本機 session cookie 備份；缺 sessionid 時先嘗試還原
        （救本機 profile 被清）。伺服器端已撤銷的 session 還原後驗證會失敗，
        仍需人工重登。
        """
        if await self.is_logged_in():
            await self._backup_tv_session(reason="登入有效")
            return
        restored = await self._try_restore_tv_session()
        if restored:
            return
        # 多開瀏覽器時使用者常登入到錯的 instance（例如第二個 Chrome 綁不到
        # 127.0.0.1:9222、默默改綁 [::1] 的假 9222，2026-07-16 踩坑）— 中止前
        # 先在「這個」instance 開一個 TradingView 分頁把正確視窗帶到前面，
        # 登入位置不用猜。
        tab_opened = await self._open_login_tab()
        backup_note = ""
        if session_backup.has_backup():
            backup_note = (
                "；本機有 cookie 備份但還原後仍無效（多半是 TradingView 伺服器"
                "端已撤銷 session，需手動重登）"
            )
        if tab_opened:
            hint = (
                "已在正確視窗開好 TradingView 分頁 — 請在該視窗登入後重跑"
                "（多開瀏覽器時，其他視窗登入無效）"
            )
        else:
            hint = (
                f"請先執行 curl -X PUT '{self.cdp_url}/json/new?"
                "https://tw.tradingview.com/' 讓正確視窗跳出分頁，"
                "在該視窗登入後重跑"
            )
        msg = (
            f"【中止｜未登入】TradingView 未登入（{self.cdp_url} 的 profile 無 "
            f"sessionid cookie）— {hint}{backup_note}"
        )
        self._log_or_print(msg)
        raise RuntimeError(msg)

    async def _backup_tv_session(self, *, reason: str) -> None:
        """Best-effort：把目前 context 的 TV auth cookie 寫到本機備份檔。"""
        if self._context is None:
            return
        try:
            n = await session_backup.backup_from_context(self._context)
        except Exception as exc:
            self._log_or_print(f"【警告｜cookie 備份】失敗（{reason}）：{exc}")
            return
        if n > 0:
            self._log_or_print(
                f"【登入｜cookie 備份】已寫入 {session_backup.backup_path().name}"
                f"（{n} 個，{reason}）"
            )

    async def _try_restore_tv_session(self) -> bool:
        """缺 sessionid 時注入備份並用 chart 頁軟驗證。成功則 True。"""
        if self._context is None or not session_backup.has_backup():
            return False
        try:
            n = await session_backup.restore_into_context(self._context)
        except Exception as exc:
            self._log_or_print(f"【警告｜cookie 還原】注入失敗：{exc}")
            return False
        if n <= 0:
            return False
        self._log_or_print(f"【登入｜cookie 還原】已注入備份（{n} 個），驗證中…")
        ok = await session_backup.validate_session_after_restore(
            self._context, page=self._page
        )
        if not ok:
            self._log_or_print(
                "【登入｜cookie 還原】驗證失敗 — 備份 session 已失效"
                "（伺服器端撤銷或過期），改走手動登入"
            )
            return False
        await self._backup_tv_session(reason="還原成功")
        self._log_or_print("【登入｜cookie 還原】驗證通過，繼續 paste")
        return True

    async def _open_login_tab(self) -> bool:
        """在目前連上的 CDP instance 開一個 TradingView 分頁並帶到最前，
        標示「要登入的是哪個視窗」。best-effort，失敗不擋中止流程。"""
        if self._context is None:
            return False
        try:
            page = await self._context.new_page()
            await page.goto(
                "https://tw.tradingview.com/",
                wait_until="domcontentloaded",
                timeout=15000,
            )
            await page.bring_to_front()
            return True
        except Exception:
            return False

    async def _revive_windowless_browser(self) -> None:
        """視窗全關但行程常駐的 CDP 瀏覽器（macOS Dock 常駐）profile 已卸載：
        /json/version 照常回應，但 connect_over_cdp 一律炸
        「Browser.setDownloadBehavior: Browser context management is not
        supported」。先用 PUT /json/new 開回一個分頁讓 profile 重新載入。"""
        try:
            parts = urlsplit(self.cdp_url)
            port = parts.port or 9222
        except ValueError:
            return
        host = parts.hostname or "127.0.0.1"
        pages = await asyncio.to_thread(cdp_page_count, port, 2.0, host)
        if pages != 0:
            return
        self._log_or_print(
            f"【CDP 自癒】{host}:{port} 瀏覽器無任何視窗（profile 已卸載）→ 開分頁復原"
        )
        ok = await asyncio.to_thread(
            revive_windowless_cdp, port, self.chart_url, 10.0, host
        )
        if not ok:
            self._log_or_print("【CDP 自癒】開分頁失敗 — 請完全關閉該瀏覽器後重試")
            return
        # 開回來的 chart 頁需要幾秒 hydration，太早開版面對話框會降級成
        # Current-only（同 groups_tab 冷啟後的等待）。
        await asyncio.sleep(5.0)

    def _log_or_print(self, message: str) -> None:
        if self._logger is not None:
            self._log(message)
        else:
            print(message)

    async def open_ticker(self, symbol: str) -> None:
        page = self._require_page()
        symbol = symbol.strip().upper()
        if not symbol:
            return
        await page.bring_to_front()
        await page.keyboard.press("Alt+S")
        await page.wait_for_timeout(200)
        await page.keyboard.press(await self._select_all_shortcut())
        await page.keyboard.type(symbol, delay=20)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(800)

    async def open_pine_editor(self) -> None:
        page = self._require_page()
        await page.bring_to_front()
        if await page.locator("text=Pine Editor").count():
            await page.locator("text=Pine Editor").first.click()
            await page.wait_for_timeout(250)
            return
        await page.keyboard.press("Alt+E")
        await page.wait_for_timeout(250)

    async def paste_code(self, code: str) -> None:
        page = self._require_page()
        cleaned_code = code.replace("\r\n", "\n").replace("\r", "\n")

        await page.bring_to_front()
        await page.locator("div.view-lines").first.click()
        await page.keyboard.press(await self._select_all_shortcut())
        await page.keyboard.press("Delete")
        await page.keyboard.type(cleaned_code, delay=0)
        await page.wait_for_timeout(250)

    async def save_indicator(self, name: str) -> None:
        page = self._require_page()
        indicator_name = name.strip()
        await page.bring_to_front()
        await page.keyboard.press(f"{await self._primary_modifier()}+S")
        await page.wait_for_timeout(500)
        if indicator_name:
            if await page.locator("input[type='text']").count():
                await page.locator("input[type='text']").last.fill(indicator_name)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(500)

    async def close(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
        finally:
            if self._pw:
                await self._pw.stop()
            self._browser = None
            self._context = None
            self._page = None
            self._pw = None

    async def open_chart_urls_via_cdp(self, urls: list[str]) -> None:
        """Open chart URLs in the browser attached to ``self.cdp_url`` (e.g. 9222).

        Reuses the current tab for the first URL, then opens one new tab per
        additional URL in the same CDP context.
        """
        cleaned = [str(u).strip() for u in urls if str(u).strip()]
        if not cleaned:
            return
        await self.connect()
        ctx = self._context
        if ctx is None:
            raise RuntimeError("CDP context missing after connect")
        page = self._page
        if page is None:
            page = await self._pick_or_open_page(ctx)
            self._page = page
        for i, url in enumerate(cleaned):
            low = url.lower()
            if not (low.startswith("http://") or low.startswith("https://")):
                continue
            if i > 0:
                page = await ctx.new_page()
                self._page = page
            await page.bring_to_front()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)

    def set_apply_visibility_preset(self, enabled: bool) -> None:
        self.apply_visibility_preset = bool(enabled)

    # ---------- Preflight: clear leftover blocking overlays ----------
    # TradingView occasionally drops a full-page modal over the chart — most
    # notably "We've closed this connection … exceeded your plan's limits"
    # (session bumped because the account is open on too many tabs/devices).
    # If that overlay is sitting on the tab when a batch starts, the Layouts
    # dialog can't open → list_layouts() degrades to Current → total=0 and the
    # whole paste silently no-ops. The chain still sees exit=0. So before
    # reading layouts we detect such an overlay and clear it (dismiss button,
    # else a hard reload of the chart, which drops transient overlays).
    _BLOCKING_MODAL_NEEDLES = (
        "closed this connection",
        "exceeded your plan",
        "plan's limits",
        "restore connection",
        "get more connections",
        "已關閉這個連線",
        "已超過方案",
        "已超過你的方案",
    )

    async def detect_blocking_overlay(self) -> str | None:
        """Return the offending line of text if a known blocking modal is up.

        Detection is text-based against ``document.body.innerText`` — the needle
        phrases are specific enough to the connection/plan-limit modal that they
        won't false-positive on normal chart UI.
        """
        page = self._require_page()
        try:
            text = await page.evaluate(
                "() => (document.body && document.body.innerText) || ''"
            )
        except Exception:
            return None
        low = (text or "").lower()
        for needle in self._BLOCKING_MODAL_NEEDLES:
            if needle in low:
                for line in (text or "").splitlines():
                    if needle in line.lower():
                        return line.strip()[:160] or needle
                return needle
        return None

    async def _try_dismiss_blocking_modal(self) -> bool:
        """Click the modal's close/restore control; fall back to Escape.

        Prefers 'Restore connection' (re-establishes the session) over the X so
        the data feed comes back, and explicitly avoids the 'Get more
        connections' upsell button.
        """
        page = self._require_page()
        selectors = (
            "button:has-text('Restore connection')",
            "button:has-text('Restore')",
            "button:has-text('還原連線')",
            "#overlap-manager-root button[aria-label*='Close']",
            "#overlap-manager-root [data-name='close']",
            "#overlap-manager-root button:has-text('Close')",
            "button[aria-label='Close']",
            "button[aria-label*='關閉']",
        )
        for sel in selectors:
            try:
                btn = page.locator(sel).first
                if await btn.count() and await btn.is_visible():
                    await btn.click(timeout=1500)
                    self._log(f"[preflight] clicked dismiss control: {sel}")
                    return True
            except Exception:
                continue
        try:
            await page.keyboard.press("Escape")
            return True
        except Exception:
            return False

    # ---------- 促銷彈窗（2026-11-27 Black Friday：整晚 paste 全滅） ----------
    # TV 節慶促銷（Black Friday／Cyber Monday…）會在每次載入圖表頁後跳一個
    # ui-lib-PopupDialog 蓋住圖表，攔截所有點擊：版面清單打不開（降級 Current）、
    # 子圖 activation 全點到彈窗（三張都讀成同一個 symbol）、指標設定 Inputs 分頁
    # 30s timeout → 整輪 raise。伺服器 feature flag 控制，reload 只會再跳一次。
    # ⚠️ 只能用結構認，不准用文字：header 的優惠按鈕（"Black Friday" / "Up to 80% OFF"）
    # 每頁都在，文字比對會天天誤判。class 帶 hash 會漂（project_tv_css_hash_selector_drift），
    # 只用 data-qa-id／aria-label／href 這類穩定屬性。
    _PROMO_POPUP_SEL = "[data-qa-id='ui-lib-PopupDialog']"
    _PROMO_POPUP_MARKER_SEL = (
        "a[aria-label='Explore offers'], "
        "a[href^='/black-friday'], "
        "a[href^='/cyber-monday']"
    )

    async def dismiss_promo_popup(self) -> dict:
        """關掉 TV 促銷彈窗（只按該彈窗自己的 Close，絕不點「Explore offers」）。

        回傳 ``{"found", "closed", "snippet"}``；沒彈窗時只花一次 locator count。
        永不 raise。
        """
        result: dict = {"found": False, "closed": False, "snippet": None}
        try:
            page = self._require_page()
            popup = page.locator(self._PROMO_POPUP_SEL).filter(
                has=page.locator(self._PROMO_POPUP_MARKER_SEL)
            ).first
            if not await popup.count():
                return result
            marker = popup.locator(self._PROMO_POPUP_MARKER_SEL).first
            if not await marker.is_visible():
                return result
            result["found"] = True
            try:
                text = await popup.inner_text(timeout=1500)
                lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
                result["snippet"] = " / ".join(lines[:3])[:160] or None
            except Exception:
                pass
            close = popup.locator("button[aria-label='Close']").first
            if await close.count():
                try:
                    await close.click(timeout=2000)
                except Exception:
                    # 正常點不到（被別的層擋）→ 直接觸發該按鈕自己的 click
                    try:
                        await close.evaluate("b => b.click()")
                    except Exception:
                        pass
                await page.wait_for_timeout(500)
            if not await marker.is_visible():
                result["closed"] = True
                self._log(f"[promo] popup closed → {result['snippet']!r}")
            else:
                self._log(f"[promo] popup STILL present → {result['snippet']!r}")
                await self._dump_dom("promo_popup_stuck")
        except Exception as exc:
            self._log(f"[promo] dismiss error {exc!r}")
        return result

    async def clear_blocking_overlay(self, *, allow_reload: bool = True) -> dict:
        """Best-effort clear of a leftover blocking modal before a batch.

        Returns a dict: ``{"was_blocked", "cleared", "snippet", "reloaded",
        "promo"}``. ``promo`` is :meth:`dismiss_promo_popup`'s result (handled
        first, independently of the connection/plan-limit modal below).
        On the happy path (no overlay) this is a single cheap ``evaluate`` and
        returns immediately with ``was_blocked=False``.
        """
        page = self._require_page()
        await page.bring_to_front()
        promo = await self.dismiss_promo_popup()
        snippet = await self.detect_blocking_overlay()
        result = {"was_blocked": snippet is not None, "cleared": True,
                  "snippet": snippet, "reloaded": False, "promo": promo}
        if snippet is None:
            return result
        self._log(f"[preflight] blocking modal detected → {snippet!r}")

        # Strategy 1: dismiss via the modal's own controls.
        for _ in range(2):
            if not await self._try_dismiss_blocking_modal():
                break
            await page.wait_for_timeout(450)
            if await self.detect_blocking_overlay() is None:
                self._log("[preflight] modal dismissed via control/Escape")
                # The dismiss (esp. 'Restore connection') kicks off a reconnect
                # and the page stays sluggish for a moment — settle before the
                # caller opens the Layouts dialog (2026-07-23 no-op paste).
                await page.wait_for_timeout(2200)
                return result

        # Strategy 2: hard reload — a fresh chart load drops transient overlays.
        if allow_reload:
            self._log("[preflight] modal persists → reloading chart")
            try:
                await page.reload(wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:
                self._log(f"[preflight] reload failed {exc!r}")
            result["reloaded"] = True
            await page.wait_for_timeout(2500)
            # It may re-appear after reload (genuine session bump) → dismiss once more.
            if await self.detect_blocking_overlay() is not None:
                await self._try_dismiss_blocking_modal()
                await page.wait_for_timeout(600)

        still = await self.detect_blocking_overlay()
        if still is None:
            self._log("[preflight] chart clear")
            return result
        result["cleared"] = False
        result["snippet"] = still
        self._log(f"[preflight] modal STILL present → {still!r}")
        await self._dump_dom("preflight_modal_stuck")
        return result

    # ---------- Phase B helpers (layouts / sub-charts) ----------
    _LAYOUT_SCROLL_ATTR = "data-gex-layout-scroll"

    async def wait_chart_hydrated(self, max_ms: int = 60_000) -> bool:
        """Wait until the chart UI is usable: a chart widget is visible AND a
        Layouts-dialog trigger exists in the DOM.

        A page still on its loading spinner has neither — every dialog-open
        strategy then "fails" and the batch degrades to Current-only
        (2026-08-19: chart 頁整晚轉圈，paste 兩輪 10s 內判死 → 全滅)。
        Returns False on timeout; caller keeps its existing fallback path.
        """
        page = self._require_page()
        trigger = page.locator(
            "[data-name='save-load-menu'], "
            "[data-name='header-toolbar-save-load'], "
            "#header-toolbar-save-load, "
            "button#header-toolbar-symbol-search"
        ).first
        waited = 0
        step = 500
        while waited < max_ms:
            try:
                widgets = await self._count_visible_chart_widgets()
            except Exception:
                widgets = 0
            if widgets > 0:
                try:
                    if await trigger.is_visible():
                        if waited:
                            self._log(f"[hydration] chart ready after {waited}ms")
                        return True
                except Exception:
                    pass
            if waited and waited % 10_000 < step:
                self._log(f"[hydration] chart not ready yet ({waited}ms, widgets={widgets})")
                if await self.page_looks_crashed():
                    self._log("[hydration] page looks crashed — abort wait")
                    return False
            await page.wait_for_timeout(step)
            waited += step
        self._log(f"[hydration] TIMEOUT after {max_ms}ms — page stuck on loading screen?")
        await self._dump_dom("chart_hydration_timeout")
        return False

    async def list_layouts(self) -> list[LayoutInfo]:
        """List available layouts from '.' Layouts dialog.

        Primary path: stamp the dialog's inner scroll container and step
        ``scrollTop`` in JS, harvesting rows each iteration. Dedup by chart
        URL when available — TradingView allows duplicate (name, subtitle)
        pairs (e.g. user keeps two ``MSFT`` layouts), so name-based dedup
        silently drops real entries.

        Fallback path (when no scroll container can be identified): the
        legacy mouse-wheel scroll loop, kept verbatim for resilience against
        TV DOM reshuffles.
        """
        page = self._require_page()
        await page.bring_to_front()
        # Batch entry point: the page may still be on its loading spinner
        # (e.g. paste starting right as phase2's parallel scrape spikes the
        # machine) — no trigger exists yet, so opening would degrade to
        # Current-only. Wait for hydration first; on timeout fall through to
        # the existing attempt/fallback so behaviour stays fail-safe.
        await self.wait_chart_hydrated()
        # 促銷彈窗在 hydrate 後才跳（開場 preflight 那時還沒出現）→ 開清單前再清
        # （2026-11-27 Black Friday：版面清單降級 Current）。
        await self.dismiss_promo_popup()
        opened = await self._open_layout_dialog()
        if not opened:
            # One retry after a settle: on a page still recovering (e.g. right
            # after preflight cleared an overlay) the dialog can finish
            # rendering after the first attempt already gave up — the retry's
            # opening _is_layout_dialog_open() check picks it up.
            self._log("[list_layouts] dialog not opened → settle + retry once")
            await page.wait_for_timeout(1500)
            await self.dismiss_promo_popup()
            opened = await self._open_layout_dialog()
        if not opened:
            self._log("[list_layouts] fallback=Current reason=dialog_not_opened")
            return [LayoutInfo(id="current", name="Current")]
        dialog = self._layout_dialog_locator()
        await self._ensure_layouts_all_tab(dialog)
        await self._clear_layout_dialog_search(dialog)

        rows = self._layout_rows_locator(dialog)
        if await rows.count() == 0:
            rows = dialog.locator(
                "[data-name*='layout-item'], "
                "[class*='item'], "
                "[class*='row'], "
                "[role='button']"
            )

        out: list[LayoutInfo] = []
        # Dedup tracks both URL and name|subtitle keys: URL is canonical when
        # available (catches same-name duplicates); textual key prevents the
        # same render from being appended twice when URL extraction fails.
        seen_url_keys: set[str] = set()
        seen_text_keys: set[str] = set()
        first_row_dumped_box = [False]

        container_info = await self._stamp_layout_scroll_container(dialog)
        used_js_scroll = False

        if container_info is not None:
            used_js_scroll = True
            sh = int(container_info.get("sh", 0))
            ch = max(1, int(container_info.get("ch", 1)))
            # Reset to top, sweep downward in 75% clientHeight increments.
            await self._js_set_scroll(0)
            await page.wait_for_timeout(180)
            await self._harvest_layout_rows_batched(
                out, seen_url_keys, seen_text_keys
            )

            step = max(60, int(ch * 0.5))
            iters = 0
            max_iters = max(40, (sh // step) + 8)
            stagnant_rounds = 0
            last_total = -1
            while iters < max_iters:
                iters += 1
                moved = await self._js_scroll_by(step)
                await page.wait_for_timeout(110)
                await self._harvest_layout_rows_batched(
                    out, seen_url_keys, seen_text_keys
                )
                if moved is None:
                    used_js_scroll = False
                    break
                total = len(seen_url_keys) + len(seen_text_keys)
                if total == last_total:
                    stagnant_rounds += 1
                else:
                    stagnant_rounds = 0
                    last_total = total
                if moved["after"] + moved["ch"] >= moved["sh"] - 2:
                    break
                if stagnant_rounds >= 6:
                    break

            # Final bottom-pin + double harvest to catch trailing rows that
            # virtualization had not yet rendered when the sweep terminated.
            await self._js_set_scroll(-1)
            await page.wait_for_timeout(280)
            await self._harvest_layout_rows_batched(
                out, seen_url_keys, seen_text_keys
            )
            await page.wait_for_timeout(160)
            await self._harvest_layout_rows_batched(
                out, seen_url_keys, seen_text_keys
            )

        if not used_js_scroll:
            # Legacy wheel-scroll fallback. Slower and incomplete on long
            # lists, but resilient when JS can't identify the inner scroller.
            stagnant_rounds = 0
            last_total = -1
            for _ in range(14):
                await self._harvest_layout_rows(
                    rows, out, seen_url_keys, seen_text_keys, first_row_dumped_box
                )
                total = len(seen_url_keys) + len(seen_text_keys)
                if total == last_total:
                    stagnant_rounds += 1
                else:
                    stagnant_rounds = 0
                    last_total = total
                if stagnant_rounds >= 2:
                    break
                try:
                    await rows.last.scroll_into_view_if_needed(timeout=800)
                except Exception:
                    pass
                try:
                    await dialog.hover(timeout=600)
                except Exception:
                    pass
                try:
                    await page.mouse.wheel(0, 700)
                except Exception:
                    pass
                await page.wait_for_timeout(140)

        await self._clear_layout_scroll_stamp()

        if not out:
            await self._dump_dom("layout_dialog_rows_empty")
            self._log("[list_layouts] fallback=Current reason=rows_empty")
        with_url = sum(1 for layout in out if layout.url)
        path = "js_scroll" if used_js_scroll else "wheel_fallback"
        self._log(f"[list_layouts] total={len(out)} with_url={with_url} path={path}")
        await self._close_layout_dialog_gently()
        return out or [LayoutInfo(id="current", name="Current")]

    async def _harvest_layout_rows(
        self,
        rows,
        out: list[LayoutInfo],
        seen_url_keys: set[str],
        seen_text_keys: set[str],
        first_row_dumped_box: list,
    ) -> None:
        """Read all currently-DOM-present rows and append new ones to ``out``.

        Dedup priority:
          1. URL (chart id) — canonical, distinguishes same-name layouts.
          2. ``name|subtitle`` — used only when URL is missing for this row.
        """
        count = await rows.count()
        for idx in range(count):
            row = rows.nth(idx)
            try:
                text = (await row.inner_text(timeout=1200)).strip()
            except Exception:
                continue
            if not text:
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if not lines:
                continue
            text_key = lines[0]
            if len(lines) > 1:
                text_key = f"{text_key}|{lines[1]}"
            url = await self._extract_layout_row_url(row)
            if url:
                if url in seen_url_keys:
                    continue
            else:
                if text_key in seen_text_keys:
                    continue
            if not first_row_dumped_box[0] and url is None:
                await self._dump_row_outer_html(row, label="layout_row_first")
                first_row_dumped_box[0] = True
            if url:
                seen_url_keys.add(url)
            else:
                seen_text_keys.add(text_key)
            out.append(
                LayoutInfo(
                    id=f"layout::{url or text_key}",
                    name=lines[0],
                    subtitle=lines[1] if len(lines) > 1 else None,
                    url=url,
                )
            )

    async def _harvest_layout_rows_batched(
        self,
        out: list[LayoutInfo],
        seen_url_keys: set[str],
        seen_text_keys: set[str],
    ) -> None:
        """Batched harvest: one ``page.evaluate`` round-trip extracts text +
        href for every DOM-present row, then Python dedups against caller
        sets.

        Roughly 10x faster than :meth:`_harvest_layout_rows` on long lists
        because the per-row Playwright traversal (inner_text, attribute
        lookups, URL fallbacks) all happens inside the page context.
        """
        page = self._require_page()
        try:
            rows_data = await page.evaluate(
                """
                (attr) => {
                  const container = document.querySelector('[' + attr + ']');
                  if (!container) return [];
                  // Match the same row set the Python locator targets. Order
                  // matters: more specific selectors first.
                  const rowSelector = (
                    "[data-name='load-chart-dialog-item'], " +
                    "[data-role='list-item'], " +
                    "[role='listbox'] [role='option'], " +
                    "[role='option'], " +
                    "[role='list'] [role='listitem'], " +
                    "[role='row']"
                  );
                  const rows = Array.from(container.querySelectorAll(rowSelector));
                  const normalizeUrl = (u) => {
                    if (!u) return '';
                    u = u.trim();
                    if (!u) return '';
                    if (u.startsWith('http')) return u;
                    if (u.startsWith('//')) return 'https:' + u;
                    if (u.startsWith('/')) return 'https://www.tradingview.com' + u;
                    return '';
                  };
                  const out = [];
                  for (const r of rows) {
                    const text = (r.innerText || r.textContent || '').trim();
                    if (!text) continue;
                    const lines = text.split('\\n').map(s => s.trim()).filter(Boolean);
                    if (!lines.length) continue;
                    // URL extraction: anchor href → row attribute → data-id.
                    let url = '';
                    const anchor = r.querySelector("a[href*='/chart/'], a[href]");
                    if (anchor) url = normalizeUrl(anchor.getAttribute('href') || '');
                    if (!url) {
                      for (const a of ['data-href','href','data-url','data-target-url']) {
                        const v = r.getAttribute(a);
                        if (v) { url = normalizeUrl(v); if (url) break; }
                      }
                    }
                    if (!url) {
                      for (const a of ['data-layout-id','data-id','data-saved-chart-id']) {
                        const v = r.getAttribute(a);
                        if (v && /^[A-Za-z0-9_-]{4,}$/.test(v)) {
                          url = 'https://www.tradingview.com/chart/' + v + '/';
                          break;
                        }
                      }
                    }
                    out.push({
                      name: lines[0],
                      subtitle: lines[1] || '',
                      url,
                    });
                  }
                  return out;
                }
                """,
                self._LAYOUT_SCROLL_ATTR,
            )
        except Exception:
            rows_data = []
        if not isinstance(rows_data, list):
            return
        for rd in rows_data:
            name = (rd.get("name") or "").strip()
            if not name:
                continue
            subtitle = (rd.get("subtitle") or "").strip() or None
            url = (rd.get("url") or "").strip() or None
            text_key = f"{name}|{subtitle}" if subtitle else name
            if url:
                if url in seen_url_keys:
                    continue
                seen_url_keys.add(url)
            else:
                if text_key in seen_text_keys:
                    continue
                seen_text_keys.add(text_key)
            out.append(
                LayoutInfo(
                    id=f"layout::{url or text_key}",
                    name=name,
                    subtitle=subtitle,
                    url=url,
                )
            )

    async def _stamp_layout_scroll_container(self, dialog) -> dict | None:
        """Identify dialog's inner scrollable element and stamp it.

        Returns ``{sh, ch}`` of the chosen container, or ``None`` if no
        element with ``overflow-y: auto/scroll`` and meaningful scroll depth
        was found (in which case the caller falls back to wheel scrolling).
        """
        page = self._require_page()
        try:
            handle = await dialog.element_handle()
        except Exception:
            handle = None
        if handle is None:
            return None
        try:
            info = await page.evaluate(
                """
                ({root, attr}) => {
                  const candidates = [];
                  const walk = (el) => {
                    if (!el || !el.children) return;
                    const cs = getComputedStyle(el);
                    const oy = cs.overflowY;
                    if ((oy === 'auto' || oy === 'scroll') &&
                        el.scrollHeight > el.clientHeight + 4 &&
                        el.clientHeight > 80) {
                      candidates.push({
                        el,
                        area: el.clientHeight * el.clientWidth,
                        sh: el.scrollHeight,
                        ch: el.clientHeight,
                      });
                    }
                    for (const child of el.children) walk(child);
                  };
                  walk(root);
                  if (!candidates.length) return null;
                  candidates.sort((a, b) => b.area - a.area);
                  const best = candidates[0];
                  document.querySelectorAll('[' + attr + ']').forEach((n) => {
                    n.removeAttribute(attr);
                  });
                  best.el.setAttribute(attr, '1');
                  return { sh: best.sh, ch: best.ch };
                }
                """,
                {"root": handle, "attr": self._LAYOUT_SCROLL_ATTR},
            )
        except Exception:
            info = None
        if not info:
            return None
        return info

    async def _js_set_scroll(self, top: float) -> dict | None:
        page = self._require_page()
        try:
            return await page.evaluate(
                """
                ({attr, top}) => {
                  const el = document.querySelector('[' + attr + ']');
                  if (!el) return null;
                  if (top < 0) top = el.scrollHeight;
                  el.scrollTop = top;
                  return { after: el.scrollTop, sh: el.scrollHeight, ch: el.clientHeight };
                }
                """,
                {"attr": self._LAYOUT_SCROLL_ATTR, "top": top},
            )
        except Exception:
            return None

    async def _js_scroll_by(self, delta: float) -> dict | None:
        page = self._require_page()
        try:
            return await page.evaluate(
                """
                ({attr, delta}) => {
                  const el = document.querySelector('[' + attr + ']');
                  if (!el) return null;
                  const before = el.scrollTop;
                  el.scrollTop = Math.max(0, before + delta);
                  return { before, after: el.scrollTop, sh: el.scrollHeight, ch: el.clientHeight };
                }
                """,
                {"attr": self._LAYOUT_SCROLL_ATTR, "delta": delta},
            )
        except Exception:
            return None

    async def _clear_layout_scroll_stamp(self) -> None:
        page = self._require_page()
        try:
            await page.evaluate(
                """
                (attr) => {
                  document.querySelectorAll('[' + attr + ']').forEach((n) => {
                    n.removeAttribute(attr);
                  });
                }
                """,
                self._LAYOUT_SCROLL_ATTR,
            )
        except Exception:
            pass

    async def _extract_layout_row_url(self, row) -> str | None:
        """Best-effort extract layout destination URL from a Layouts row."""
        anchor_selectors = ("a[href*='/chart/']", "a[href]")
        for sel in anchor_selectors:
            anchor = row.locator(sel).first
            if await anchor.count():
                try:
                    href = await anchor.get_attribute("href")
                except Exception:
                    href = None
                if href:
                    normalized = self._normalize_layout_url(href)
                    if normalized:
                        return normalized

        for attr in ("data-href", "href", "data-url", "data-target-url"):
            try:
                val = await row.get_attribute(attr)
            except Exception:
                val = None
            if val:
                normalized = self._normalize_layout_url(val)
                if normalized:
                    return normalized

        try:
            attrs = await row.evaluate(
                """
                (el) => {
                  const out = {};
                  for (const a of Array.from(el.attributes || [])) out[a.name] = a.value;
                  return out;
                }
                """
            )
        except Exception:
            attrs = {}
        for key, val in (attrs or {}).items():
            if not isinstance(val, str):
                continue
            key_l = str(key).lower()
            if "url" in key_l or "href" in key_l or "link" in key_l:
                normalized = self._normalize_layout_url(val)
                if normalized:
                    return normalized

        for attr in ("data-layout-id", "data-id", "data-saved-chart-id", "data-name"):
            try:
                val = await row.get_attribute(attr)
            except Exception:
                val = None
            if val and re.fullmatch(r"[A-Za-z0-9_-]{4,}", val):
                return f"https://www.tradingview.com/chart/{val}/"

        try:
            html = await row.evaluate("el => el.outerHTML")
        except Exception:
            html = ""
        if html:
            for pat in (
                r"https?://(?:www\.)?tradingview\.com/chart/([A-Za-z0-9_-]{4,})/?",
                r"['\"](?:https?:)?//(?:www\.)?tradingview\.com/chart/([A-Za-z0-9_-]{4,})/?['\"]",
                r"['\"]/chart/([A-Za-z0-9_-]{4,})/?['\"]",
                r"(?:layoutId|chartId|savedChartId|data-layout-id|data-saved-chart-id)[\"'=:\s>]+([A-Za-z0-9_-]{4,})",
            ):
                m = re.search(pat, html, flags=re.IGNORECASE)
                if m:
                    return f"https://www.tradingview.com/chart/{m.group(1)}/"
        return None

    @staticmethod
    def _normalize_layout_url(url: str) -> str | None:
        url = (url or "").strip()
        if not url:
            return None
        if url.startswith("http"):
            return url
        if url.startswith("//"):
            return f"https:{url}"
        if url.startswith("/"):
            return f"https://www.tradingview.com{url}"
        return None

    async def _dump_row_outer_html(self, row, label: str) -> None:
        try:
            html = await row.evaluate("el => el.outerHTML")
        except Exception:
            return
        if not html:
            return
        out_dir = self._debug_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "row"
        path = out_dir / f"{safe}.html"
        try:
            path.write_text(html, encoding="utf-8")
        except Exception:
            pass

    async def load_layout(self, layout: LayoutInfo) -> bool:
        """Load a layout. Prefer ``page.goto`` to the layout's chart URL.

        The Layouts dialog click flow is unreliable across TV builds
        (clicks sometimes close the dialog without loading the layout). When
        ``layout.url`` is known we just navigate directly -- this is the
        same effect as a successful row-click but bypasses the UI handler.
        """
        page = self._require_page()
        await page.bring_to_front()
        if layout.id == "current":
            return True

        before_url = page.url
        self._log(
            f"[load_layout] BEGIN target='{layout.name}' before_url={before_url} "
            f"layout_url={layout.url or '-'}"
        )

        if layout.url:
            return await self._load_layout_via_goto(layout, before_url)

        # Fallback: open dialog and click the row.
        return await self._load_layout_via_click(layout, before_url)

    async def save_current_layout(self) -> None:
        """Best-effort persist current chart layout changes."""
        page = self._require_page()
        await page.bring_to_front()
        try:
            await page.keyboard.press(f"{await self._primary_modifier()}+S")
            await page.wait_for_timeout(260)
        except Exception:
            # Keep non-fatal: save failures should not crash whole batch.
            return

    async def _load_layout_via_goto(self, layout: LayoutInfo, before_url: str) -> bool:
        self._require_page()
        target_url = layout.url or ""
        if not target_url:
            return False

        async def _once(*, force_goto: bool = False) -> bool:
            return await self._load_layout_via_goto_once(
                layout, target_url, before_url, force_goto=force_goto
            )

        # Already on URL but tab may be Aw Snap — fall through to _once/recover.
        if target_url.rstrip("/") == before_url.rstrip("/") and not await self.page_looks_crashed():
            self._log(f"[load_layout] same URL, no switch needed: {target_url}")
            self._remember_chart_url(target_url)
            return True

        ok = await _once()
        if ok and not await self.page_looks_crashed():
            return True
        if not await self.page_looks_crashed():
            return False
        if not await self.recover_crashed_page(target_url):
            return False
        await self._wait_after_layout_goto()
        self._remember_chart_url(self._page.url if self._page else target_url)
        return True

    async def _load_layout_via_goto_once(
        self,
        layout: LayoutInfo,
        target_url: str,
        before_url: str,
        *,
        force_goto: bool = False,
    ) -> bool:
        page = self._require_page()
        if (
            not force_goto
            and target_url.rstrip("/") == before_url.rstrip("/")
            and not await self.page_looks_crashed()
        ):
            self._log(f"[load_layout] same URL, no switch needed: {target_url}")
            self._remember_chart_url(target_url)
            return True
        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            self._log(f"[load_layout] goto FAIL target='{layout.name}' err={exc!r}")
            if self._is_crash_exc(exc):
                self._page_crashed = True
            return False
        # Give TradingView time to hydrate widgets/legend after navigation.
        try:
            await page.wait_for_selector(
                "[data-name='chart-widget'], [class*='chart-widget']",
                state="visible",
                timeout=12000,
            )
        except Exception:
            pass
        try:
            await page.wait_for_selector(
                "button#header-toolbar-symbol-search",
                state="visible",
                timeout=8000,
            )
        except Exception:
            pass
        # Extra settle loop for TV hydration lag after navigation.
        await self._wait_after_layout_goto()
        if await self.page_looks_crashed():
            self._log(f"[load_layout] sad tab after goto target='{layout.name}'")
            return False
        switched = page.url.rstrip("/") != before_url.rstrip("/") or force_goto
        # Same-URL recover path: URL may not "switch" but page is healthy again.
        if force_goto and "tradingview.com/chart" in (page.url or ""):
            switched = True
        self._remember_chart_url(page.url)
        self._log(
            f"[load_layout] post-goto target='{layout.name}' final_url={page.url} switched={switched}"
        )
        return switched

    async def _wait_after_layout_goto(self) -> None:
        """Best-effort settle wait after ``page.goto`` layout switch."""
        page = self._require_page()
        waited = 0
        step = 160
        while waited < self.layout_settle_ms:
            try:
                widgets = await self._count_visible_chart_widgets()
            except Exception:
                widgets = 0
            if widgets > 0:
                # One extra beat even after widgets appear to avoid racing subchart scan.
                await page.wait_for_timeout(step)
                return
            await page.wait_for_timeout(step)
            waited += step
        # Final fixed buffer for stubborn hydration cases.
        await page.wait_for_timeout(180)

    async def _load_layout_via_click(self, layout: LayoutInfo, before_url: str) -> bool:
        page = self._require_page()
        opened = await self._open_layout_dialog()
        if not opened:
            self._log(f"[load_layout] FAIL open dialog target='{layout.name}'")
            return False
        dialog = self._layout_dialog_locator()

        search_input = dialog.locator("input[placeholder*='Search'], input[type='search']").first
        if await search_input.count():
            try:
                await search_input.click()
                await search_input.fill(layout.name)
                await page.wait_for_timeout(220)
            except Exception:
                pass

        target = await self._resolve_layout_row(dialog, layout)
        if target is None:
            self._log(f"[load_layout] FAIL resolve row target='{layout.name}'")
            await self._close_layout_dialog_gently()
            return False

        try:
            target_text = (await target.inner_text(timeout=1000)).strip().replace("\n", " | ")
        except Exception:
            target_text = "<no-text>"
        self._log(f"[load_layout] resolved row text='{target_text[:120]}'")

        try:
            await target.scroll_into_view_if_needed()
        except Exception:
            pass

        # Try Playwright click first.
        try:
            await target.click(timeout=2000)
        except Exception as exc:
            self._log(f"[load_layout] click error target='{layout.name}' err={exc!r}")

        if await self._wait_layout_committed(before_url=before_url, max_ms=3000):
            return True

        # Fallback A: native DOM click (bypasses Playwright mouse synthesis).
        try:
            clicked = await self._dom_click_layout_row_by_name(layout)
            if not clicked:
                raise RuntimeError("row not found by dom lookup")
        except Exception as exc:
            self._log(f"[load_layout] dom-click error target='{layout.name}' err={exc!r}")

        if await self._wait_layout_committed(before_url=before_url, max_ms=3000):
            return True

        # Fallback B: dblclick on the row (some TV variants need it).
        try:
            await target.dblclick(timeout=1500)
        except Exception:
            pass

        if await self._wait_layout_committed(before_url=before_url, max_ms=3000):
            return True

        # Fallback C: Enter on focused row.
        if await self._is_layout_dialog_open():
            try:
                await page.keyboard.press("Enter")
            except Exception:
                pass
            if await self._wait_layout_committed(before_url=before_url, max_ms=2500):
                return True

        await self._dump_row_outer_html(target, label=f"layout_row_failed_{layout.name}")
        await self._close_layout_dialog_gently()
        self._log(f"[load_layout] retry-open target='{layout.name}'")
        if await self._retry_load_layout_click(layout, before_url):
            return True
        self._log(f"[load_layout] END target='{layout.name}' final_url={page.url} switched=False")
        return False

    async def _retry_load_layout_click(self, layout: LayoutInfo, before_url: str) -> bool:
        """One-shot retry: reopen dialog, clear search, resolve row, click."""
        page = self._require_page()
        opened = await self._open_layout_dialog()
        if not opened:
            return False
        dialog = self._layout_dialog_locator()
        await self._ensure_layouts_all_tab(dialog)
        search_input = dialog.locator(
            "input[placeholder*='Search'], input[placeholder*='search'], input[type='search']"
        ).first
        if await search_input.count():
            try:
                await search_input.click(timeout=900)
                await search_input.fill("")
                await page.keyboard.press(await self._select_all_shortcut())
                await page.keyboard.press("Backspace")
                await page.wait_for_timeout(200)
                await search_input.fill(layout.name)
                await page.wait_for_timeout(220)
            except Exception:
                pass
        target = await self._resolve_layout_row(dialog, layout)
        if target is None:
            await self._close_layout_dialog_gently()
            return False
        try:
            await target.scroll_into_view_if_needed()
        except Exception:
            pass
        try:
            await target.click(timeout=2200)
        except Exception:
            pass
        if await self._wait_layout_committed(before_url=before_url, max_ms=3500):
            return True
        await self._close_layout_dialog_gently()
        return False

    async def _dom_click_layout_row_by_name(self, layout: LayoutInfo) -> bool:
        """DOM-level row click by text to avoid stale locator handles."""
        page = self._require_page()
        try:
            return bool(
                await page.evaluate(
                    """
                    ({ name, subtitle }) => {
                      const dialogs = Array.from(document.querySelectorAll("[role='dialog']"));
                      const dialog = dialogs.find((d) => /layouts|版面|佈局/i.test((d.innerText || "").slice(0, 200)));
                      if (!dialog) return false;
                      const rows = Array.from(
                        dialog.querySelectorAll("[role='option'], [role='listitem'], [data-name*='layout-item'], [role='button']")
                      );
                      const wanted = (name || "").trim();
                      const sub = (subtitle || "").trim();
                      for (const row of rows) {
                        const txt = (row.innerText || "").trim();
                        if (!txt) continue;
                        if (wanted && !txt.includes(wanted)) continue;
                        if (sub && !txt.includes(sub)) continue;
                        row.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                        row.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                        row.click();
                        return true;
                      }
                      return false;
                    }
                    """,
                    {"name": layout.name, "subtitle": layout.subtitle or ""},
                )
            )
        except Exception:
            return False

    async def _resolve_layout_row(self, dialog, layout: LayoutInfo):
        rows = self._layout_rows_locator(dialog)
        count = await rows.count()
        for idx in range(count):
            try:
                txt = (await rows.nth(idx).inner_text(timeout=1500)).strip()
            except Exception:
                continue
            if not txt:
                continue
            if layout.name not in txt:
                continue
            if layout.subtitle and layout.subtitle not in txt:
                continue
            return rows.nth(idx)
        fallback = dialog.locator(f":text('{_q(layout.name)}')").first
        if await fallback.count():
            return fallback
        return None

    async def _wait_layout_committed(self, *, before_url: str, max_ms: int) -> bool:
        """Wait until layout switch is committed.

        TRUE only when ``page.url`` changes -- TradingView always rewrites
        URL to ``/chart/<id>/`` when a saved layout is loaded. Dialog auto
        close alone is NOT a success signal because clicks outside the
        layout row (or Cancel) also dismiss the dialog without switching.

        If the dialog closes but URL stays the same we keep polling for a
        short grace window to absorb pushState lag, then give up.
        """
        page = self._require_page()
        elapsed = 0
        step = 120
        grace_after_close = 0
        grace_max = 700
        while elapsed < max_ms:
            if page.url != before_url:
                return True
            dialog_open = await self._is_layout_dialog_open()
            if not dialog_open:
                grace_after_close += step
                if grace_after_close >= grace_max:
                    return False
            await page.wait_for_timeout(step)
            elapsed += step
        return False

    async def _close_layout_dialog_gently(self) -> None:
        """Close Layouts dialog WITHOUT pressing Escape.

        Pressing Escape makes TradingView revert layout in some flows.
        """
        page = self._require_page()
        dialog = self._layout_dialog_locator()
        if await dialog.count() == 0:
            return
        close_btn = dialog.locator(
            "button[data-qa-id='close'], button[aria-label*='Close'], button[aria-label*='關閉']"
        ).first
        if await close_btn.count():
            try:
                await close_btn.click(timeout=1000)
                await page.wait_for_timeout(150)
                if await self._is_layout_dialog_open() == 0:
                    return
            except Exception:
                pass
        # Click outside the dialog area to dismiss without revert.
        try:
            await page.mouse.click(8, 8)
            await page.wait_for_timeout(150)
        except Exception:
            pass

    async def _read_symbol_change_aware(
        self,
        baseline: str | None,
        *,
        max_wait_ms: int = 2600,
        interval_ms: int = 160,
    ) -> str | None:
        """Read the header symbol after a pane activation, tolerating the
        activation click landing late.

        The global header is the only clean per-pane symbol source, but it only
        reflects the *active* chart — and the synthetic activation click can
        take >1s to register right after a layout switch. Reading too early
        returns ``baseline`` (the pre-activation symbol) and attributes the
        previous pane's symbol to this one (2026-08-12: a SOX+SOXX layout
        enumerated swapped every run, pasting SOXX data onto the SOX chart).
        Poll until the header settles on a value *different from* ``baseline``
        (two consecutive equal reads); once the wait budget runs out, accept
        the current value — the pane genuinely shows ``baseline`` (duplicate
        pane / activation had already landed before the first read).
        """
        page = self._require_page()
        last: str | None = None
        waited = 0
        while True:
            cur = await self.get_symbol_search_value()
            if cur and cur != baseline and cur == last:
                return cur
            last = cur
            if waited >= max_wait_ms:
                return cur or baseline
            await page.wait_for_timeout(interval_ms)
            waited += interval_ms

    async def _reread_symbol_settled(self, idx: int, *, fallback: str | None) -> str | None:
        """舊名保留：等同 ``reactivate_and_read(idx, baseline=fallback, attempts=1)``。"""
        return await self.reactivate_and_read(idx, baseline=fallback, attempts=1)

    async def reactivate_and_read(
        self, idx: int, *, baseline: str | None, attempts: int = 3
    ) -> str | None:
        """Re-activate pane ``idx``（真實滑鼠點擊）並 change-aware 重讀工具列 symbol。

        用在「讀到的 symbol 跟同版面前面子圖一樣」或「工具列穩定顯示跟列舉不同的值」：
        每次重新點擊後等工具列離開 ``baseline``；一變就回傳新值。``attempts`` 次都沒變
        → 回傳 ``baseline``（這格真的就是它：GLD 兩格那種真重複，或列舉值本來就錯）。
        列舉（``_enumerate_subcharts_once``）與 widget 貼圖前讀取共用這一個入口。
        """
        page = self._require_page()
        for attempt in range(max(1, int(attempts))):
            await self.activate_subchart(idx)
            cur = await self._read_symbol_change_aware(baseline)
            if cur and cur != baseline:
                return cur
            if attempt + 1 < attempts:
                await page.wait_for_timeout(300)
        return baseline

    async def _enumerate_subcharts_once(self, widget_count: int) -> list[SubChartInfo]:
        out: list[SubChartInfo] = []
        seen: set[str] = set()
        for idx in range(widget_count):
            # Baseline = header value *before* this activation. On multi-pane
            # layouts the post-activation read must move away from it (or time
            # out) before we trust it — otherwise a late-landing click makes us
            # record the previous pane's symbol for this pane.
            baseline = await self.get_symbol_search_value() if widget_count > 1 else None
            await self.activate_subchart(idx)
            if widget_count > 1:
                sym = await self._read_symbol_change_aware(baseline)
            else:
                sym = await self.get_symbol_search_value()
            # A symbol already seen on an earlier pane is still suspicious
            # (e.g. the baseline itself was stale). Pay for a settle re-read;
            # genuine duplicates survive it unchanged.
            suspect = False
            if sym and sym in seen:
                reread = await self.reactivate_and_read(idx, baseline=sym, attempts=2)
                if reread and reread != sym:
                    sym = reread
                else:
                    suspect = True
            if sym:
                seen.add(sym)
            out.append(SubChartInfo(index=idx, symbol=sym, suspect_duplicate=suspect))
        return out

    async def _wait_pane_count_stable(
        self,
        *,
        settle_polls: int = 2,
        interval_ms: int = 220,
        max_wait_ms: int = 4000,
    ) -> int:
        """Poll the visible chart-widget count until it stops changing for
        ``settle_polls`` consecutive reads (or ``max_wait_ms`` elapses), then
        return the settled count.

        TradingView renders panes progressively after a layout switch, so
        reading the count too early undercounts subcharts. Observed 2026-06-24:
        a 5-pane layout (ADI+MCHP+STM+ON+TXN) enumerated as 1 because only the
        first pane had laid out when the count was read — the other 4 subcharts
        were then silently skipped (no failure logged). The post-goto settle
        wait returns at the *first* visible pane, which is not enough; this
        guard waits for the count to actually stabilise.
        """
        page = self._require_page()
        last = await self._count_visible_chart_widgets()
        stable = 1
        waited = 0
        while waited < max_wait_ms and (stable < settle_polls or last == 0):
            await page.wait_for_timeout(interval_ms)
            waited += interval_ms
            cur = await self._count_visible_chart_widgets()
            if cur == last:
                stable += 1
            else:
                stable = 1
                last = cur
        return last

    async def enumerate_subcharts(self) -> list[SubChartInfo]:
        """Enumerate visible sub-charts and read per-chart symbol best-effort."""
        page = self._require_page()
        await page.bring_to_front()
        widget_count = await self._wait_pane_count_stable()
        if widget_count == 0:
            # Fallback: single active chart
            return [SubChartInfo(index=0, symbol=await self.get_active_symbol())]

        out = await self._enumerate_subcharts_once(widget_count)
        # Degenerate guard: >1 pane but every pane resolved to the SAME symbol
        # almost always means the active-chart switch never registered — the
        # global header stayed frozen on pane #0's symbol, collapsing every
        # subchart onto it (observed 2026-06-23: mag7 read AAPL for all 7 panes,
        # ES1!+SPX+SPY read SPX for all 3). Re-hydrate and enumerate once more.
        distinct = {s.symbol for s in out if s.symbol}
        if widget_count > 1 and len(distinct) <= 1:
            await page.bring_to_front()
            await page.wait_for_timeout(600)
            # Warm up the active-chart machinery before the real pass.
            await self.activate_subchart(0)
            await page.wait_for_timeout(220)
            retry = await self._enumerate_subcharts_once(widget_count)
            if len({s.symbol for s in retry if s.symbol}) > len(distinct):
                return retry
        return out

    async def _subchart_rect(self, idx: int) -> dict | None:
        """第 idx 個可見 chart-widget 的 viewport 座標（與列舉／scope 釘選同一套節點過濾）。"""
        page = self._require_page()
        try:
            rect = await page.evaluate(
                """
                (targetIdx) => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  if (targetIdx < 0 || targetIdx >= nodes.length) return null;
                  const r = nodes[targetIdx].getBoundingClientRect();
                  return { x: r.left, y: r.top, width: r.width, height: r.height };
                }
                """,
                idx,
            )
        except Exception:
            return None
        return rect if isinstance(rect, dict) else None

    async def activate_subchart(self, idx: int) -> None:
        """讓第 idx 個子圖成為 active chart（全域工具列 symbol、新增指標都跟著 active chart）。

        2026-10-19：原本用合成 MouseEvent 點 chart-widget 容器，事件沒帶座標
        （clientX/Y＝0,0），TradingView 以座標決定 active chart 時就點到左上角的 #0——
        FDBJmrgA #2 讀成 #0 的 ZN1!、06-23 mag7 全讀 AAPL、08-12 SOX/SOXX 錯位同一根因。
        改成真實滑鼠座標點在子圖本體（x 45%、y 62%：避開左上圖例與底部時間軸），
        合成事件與 locator click 只當備援。
        """
        page = self._require_page()
        await page.bring_to_front()
        if idx < 0:
            return
        clicked = False
        rect = await self._subchart_rect(idx)
        if rect and rect.get("width", 0) > 20 and rect.get("height", 0) > 20:
            try:
                await page.mouse.click(
                    rect["x"] + rect["width"] * 0.45,
                    rect["y"] + rect["height"] * 0.62,
                )
                clicked = True
            except Exception:
                clicked = False
        if not clicked:
            clicked = await page.evaluate(
                """
                (targetIdx) => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  if (targetIdx < 0 || targetIdx >= nodes.length) {
                    return false;
                  }
                  const el = nodes[targetIdx];
                  el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                  el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                  el.click();
                  return true;
                }
                """,
                idx,
            )
        if clicked:
            await page.wait_for_timeout(220)
        else:
            # Fallback path for single-chart / selector drift.
            widgets = page.locator("[data-name='chart-widget'], [class*='chart-widget']")
            if await widgets.count() > idx:
                await widgets.nth(idx).click()
                await page.wait_for_timeout(220)
        await self.expand_collapsed_indicator_rows(idx)

    async def expand_collapsed_indicator_rows(self, chart_widget_index: int) -> None:
        """Expand collapsed indicator stacks without opening per-indicator *Settings* dialogs.

        Only targets:

        - ``button[data-qa-id="legend-toggler"]`` (TV pane control; may sit outside ``[data-name='legend']``).
        - Small **digit-only** chips inside the legend container (not toolbar / not settings).

        A previous broad ``button[aria-label*='indicator']`` pass matched gear/settings controls and
        caused repeated *Settings* popups; that logic was removed.
        """
        page = self._require_page()
        await page.bring_to_front()
        idx = max(0, int(chart_widget_index))
        try:
            summary = await page.evaluate(
                """
                (chartIdx) => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  const root = (chartIdx >= 0 && chartIdx < nodes.length) ? nodes[chartIdx] : document.body;

                  const isVisible = (el) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return r.width > 2 && r.height > 2 && st.display !== "none" && st.visibility !== "hidden" && st.opacity !== "0";
                  };

                  const visibleRowCount = () =>
                    Array.from(
                      root.querySelectorAll(
                        "[data-name='legend-source-item'], [data-qa-id='legend-source-item'], [class*='sourceItem'], [class*='item'][class*='study']"
                      )
                    ).filter(isVisible).length;

                  const clickToggle = (el) => {
                    try {
                      el.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                      el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                      el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
                      return true;
                    } catch (_) {
                      return false;
                    }
                  };

                  const isSettingsLike = (el) => {
                    const a = `${el.getAttribute("aria-label") || ""} ${el.getAttribute("title") || ""} ${el.getAttribute("data-name") || ""}`.toLowerCase();
                    return /settings|設定|gear|options|編輯|edit indicator|indicator settings/.test(a);
                  };

                  const isMoreCountChip = (el) => {
                    if (isSettingsLike(el)) return false;
                    if (el.closest("button[data-qa-id='legend-toggler']")) return false;
                    const t = (el.textContent || "").replace(/\\s+/g, " ").trim();
                    if (!t || t.length > 14) return false;
                    if (/^\\d{1,3}\\s*\\+$/.test(t)) return true;
                    if (/^\\d{1,3}$/.test(t)) return true;
                    return /^[\\u02c5\\u2304\\u2228\\u25bc\\u25be\\u22c1▼⌄˅∨v]+\\s*\\d{1,3}\\s*$/i.test(t);
                  };

                  let totalClicks = 0;
                  let togglerUsed = false;

                  const pickTogglers = () => {
                    let list = Array.from(
                      root.querySelectorAll(
                        "button[data-qa-id='legend-toggler'], [data-qa-id='legend-toggler'][role='button']"
                      )
                    ).filter(isVisible);
                    if (!list.length && root !== document.body) {
                      const rr = root.getBoundingClientRect();
                      list = Array.from(
                        document.querySelectorAll("button[data-qa-id='legend-toggler']")
                      ).filter(isVisible).filter((el) => {
                        const r = el.getBoundingClientRect();
                        const cx = r.left + r.width / 2;
                        const cy = r.top + r.height / 2;
                        return cx >= rr.left && cx <= rr.right && cy >= rr.top && cy <= rr.bottom;
                      });
                    }
                    return list;
                  };

                  for (let round = 0; round < 4; round++) {
                    const before = visibleRowCount();
                    let clickedThisRound = false;

                    if (!togglerUsed) {
                      for (const el of pickTogglers()) {
                        const aria = `${el.getAttribute("aria-label") || ""} ${el.getAttribute("title") || ""}`;
                        const ariaLower = aria.toLowerCase();
                        if (/隱藏.*圖例|hide.*legend/i.test(ariaLower) && !/顯示|show/i.test(aria)) {
                          togglerUsed = true;
                          break;
                        }
                        const counterEl = el.querySelector("[class*='counter']");
                        const ctext = (counterEl && counterEl.textContent) ? counterEl.textContent.replace(/\\s+/g, "").trim() : "";
                        const n = parseInt(ctext, 10);
                        const hasCountChip = /^\\d{1,3}$/.test(ctext);
                        const showZh = aria.includes("顯示指標圖例");
                        const showEn = /show\\s+.*legend/i.test(aria) && /indicator|object/i.test(ariaLower);
                        if (hasCountChip && Number.isFinite(n) && n > 0) {
                          clickToggle(el);
                          clickedThisRound = true;
                          totalClicks += 1;
                          togglerUsed = true;
                          break;
                        }
                        if (showZh || showEn) {
                          clickToggle(el);
                          clickedThisRound = true;
                          totalClicks += 1;
                          togglerUsed = true;
                          break;
                        }
                      }
                    }

                    const legendHosts = [];
                    root.querySelectorAll("[data-name='legend'], [class*='pane-legend']").forEach((h) => legendHosts.push(h));
                    for (const host of legendHosts) {
                      const btns = Array.from(host.querySelectorAll("button, [role='button']")).filter(isVisible);
                      for (const el of btns) {
                        if (isSettingsLike(el)) continue;
                        if (!isMoreCountChip(el)) continue;
                        if (clickToggle(el)) {
                          clickedThisRound = true;
                          totalClicks += 1;
                        }
                        if (totalClicks > 12) break;
                      }
                    }

                    const after = visibleRowCount();
                    if (!clickedThisRound && after <= before) break;
                  }
                  return { totalClicks, finalRows: visibleRowCount(), chartIdx };
                }
                """,
                idx,
            )
        except Exception:
            summary = {"totalClicks": 0, "finalRows": 0, "chartIdx": idx, "error": True}
        await page.wait_for_timeout(120)
        # Playwright path: real click often works when synthetic DOM events do not.
        try:
            pane = page.locator("[data-name='chart-widget'], [class*='chart-widget']").nth(idx)
            lt = pane.locator("button[data-qa-id='legend-toggler']").first
            if await lt.count():
                aria = (await lt.get_attribute("aria-label") or "").strip()
                counter = lt.locator("[class*='counter']").first
                ctext = ""
                if await counter.count():
                    ctext = (await counter.inner_text()).strip()
                digits = bool(ctext) and ctext.isdigit() and 1 <= int(ctext) <= 999
                show_legend = "顯示指標圖例" in aria or ("show" in aria.lower() and "legend" in aria.lower())
                hide_only = ("隱藏" in aria or "hide" in aria.lower()) and not show_legend
                if not hide_only and (digits or show_legend):
                    await lt.scroll_into_view_if_needed()
                    await lt.click(timeout=2500)
                    await page.wait_for_timeout(180)
        except Exception:
            pass
        self._log(
            "[legend_expand_rows] "
            f"chart_widget={idx} clicks={summary.get('totalClicks')} final_rows={summary.get('finalRows')}"
        )

    async def get_active_symbol(self) -> str | None:
        """Best-effort read active chart symbol from header."""
        by_search = await self.get_symbol_search_value()
        if by_search:
            return by_search
        cands = await self.get_active_symbol_candidates()
        return cands[0] if cands else None

    async def get_symbol_search_value(self) -> str | None:
        """Read symbol from top-left symbol search/input control."""
        page = self._require_page()
        await page.bring_to_front()
        selectors = [
            "button#header-toolbar-symbol-search span[class^='value-']",
            "button#header-toolbar-symbol-search",
            "span[class^='value-']",
            "button[aria-label*='Symbol Search'] span[class^='value-']",
            "button[data-name*='symbol-search'] span[class^='value-']",
            "input[data-role='symbol-search-input']",
            "input[placeholder*='Symbol']",
            "input[aria-label*='Symbol']",
            "input[aria-label*='商品']",
            "input[aria-label*='Ticker']",
            "button[aria-label*='Symbol Search']",
            "button[data-name*='symbol-search']",
        ]
        for sel in selectors:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            try:
                # input-like controls
                value = (await loc.input_value()).strip()
            except Exception:
                value = (await loc.inner_text()).strip()
            if value:
                token = self._extract_symbol_token(value)
                if token:
                    return token
        return None

    async def get_active_symbol_candidates(self) -> list[str]:
        """Collect multiple symbol/name candidates from active chart UI."""
        page = self._require_page()
        await page.bring_to_front()
        search_value = await self.get_symbol_search_value()
        selectors = [
            "[data-name='legend-source-item-main-series'], [data-qa-id='legend-series-item']",
            "[data-name='symbol-header']",
            "[class*='legendMainSource']",
            "[data-name='legend']",
            "[class*='pane-legend']",
        ]
        out: list[str] = []
        seen: set[str] = set()
        if search_value:
            out.append(search_value)
            seen.add(search_value)
        for sel in selectors:
            loc = page.locator(sel).first
            if await loc.count():
                text = (await loc.inner_text()).strip()
                if text:
                    top = text.split("\n", 1)[0].strip()
                    if top and top not in seen:
                        out.append(top)
                        seen.add(top)
                    if text not in seen:
                        out.append(text)
                        seen.add(text)
        return out

    @staticmethod
    def _extract_symbol_token(raw: str) -> str | None:
        text = raw.strip().upper()
        if not text:
            return None
        # Formula readouts (e.g. ``ES1!-SPX500``, ``SPX+ES1!``,
        # ``QQQ-QQQ+NQ1!/QQQ``) must be returned intact so the widget's
        # ``_is_formula_symbol`` guard can skip the subchart. Otherwise the
        # fallback regex below silently collapses a formula to its first
        # ticker, which then misroutes downstream indicator logic.
        if re.search(r"[A-Z0-9!._:][\s]*[+*/][\s]*[A-Z0-9!._:]", text):
            return text
        if re.search(r"[A-Z0-9!._:]{2,}[\s]*-[\s]*[A-Z0-9!._:]{2,}", text):
            return text
        lines = [ln.strip().upper() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return None
        # Prefer concise symbol-like lines.
        # `!` is included so continuous-futures roots like `CL1!`, `HG1!`, `ES1!` survive.
        for ln in lines:
            if re.fullmatch(r"[A-Z0-9._:!-]{1,20}", ln):
                return ln
        # Fallback: regex search inside noisy text blocks.
        m = re.search(r"\b[A-Z]{1,8}\d*!?(?::[A-Z0-9._!-]{1,16})?(?=\W|$)", text)
        return m.group(0) if m else None

    # ---------- Phase A helpers (active chart only) ----------
    async def list_chart_indicators(self) -> list[IndicatorInfo]:
        """Read current chart indicator titles from the chart legend area."""
        page = self._require_page()
        await page.bring_to_front()

        selectors = [
            "div[data-name='legend'] [data-name='legend-source-item'], "
            "div[data-qa-id='legend'] [data-qa-id='legend-source-item']",
            "div[class*='legend'] [class*='sourceItem']",
        ]
        names: list[str] = []
        for selector in selectors:
            nodes = page.locator(selector)
            count = await nodes.count()
            if count == 0:
                continue
            for idx in range(count):
                text = (await nodes.nth(idx).inner_text()).strip()
                if text:
                    names.append(text)
            if names:
                break
        # de-dup but keep order
        seen: set[str] = set()
        out: list[IndicatorInfo] = []
        for raw_name in names:
            title = raw_name.split("\n", 1)[0].strip()
            if title in seen:
                continue
            seen.add(title)
            out.append(IndicatorInfo(title=title))
        return out

    async def _tv_shows_indicator_quota_block(self, page: Page) -> bool:
        """Detect free-plan / max-indicators notices (wording varies by locale and TV build)."""
        try:
            blob = await page.evaluate(
                """() => {
                    const chunks = [];
                    const bodyText = (document.body && document.body.innerText) || "";
                    chunks.push(bodyText);
                    document.querySelectorAll('[role="alertdialog"], [role="dialog"], [class*="toast"]').forEach((el) => {
                        chunks.push(el.innerText || "");
                    });
                    return chunks.join("\\n").slice(0, 120000);
                }"""
            )
        except Exception:
            return False
        low = str(blob).lower()
        needles = (
            "maximum number of indicators",
            "max number of indicators",
            "max indicators",
            "too many indicators",
            "indicator limit",
            "reached the limit",
            "upgrade your plan",
            "upgrade to add",
            "指標數量已達上限",
            "指標已達上限",
            "已達指標上限",
        )
        return any(n in low for n in needles)

    async def _finish_add_favorite_indicator_attempt(self, page: Page) -> None:
        """After choosing a favorite row: detect quota toast/modal, else dismiss picker."""
        await page.wait_for_timeout(450)
        if await self._tv_shows_indicator_quota_block(page):
            await self._dump_dom("indicator_quota_exceeded")
            for _ in range(4):
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(120)
            raise IndicatorQuotaExceededError(
                "TradingView 拒絕新增指標（常見原因：免費版指標數量已滿）。"
                "請刪除圖上其他指標或升級方案後再執行批次。"
            )
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(200)

    async def add_favorite_indicator(self, name: str) -> None:
        """Add indicator from favorites panel by indicator title."""
        page = self._require_page()
        await page.bring_to_front()
        target_tokens = ("daily", "weekly", "gex")

        # Path A: open indicators dialog via shortcut.
        await page.keyboard.press("/")
        await page.wait_for_timeout(350)
        if not await self._is_indicator_dialog_open():
            # Path B fallback: click toolbar "Indicators / FX" button.
            fx_btn = page.locator(
                "[data-name='legend-indicators-button'], "
                "[data-name='header-toolbar-indicators'], "
                "button[aria-label*='Indicators'], "
                "button[aria-label*='指標'], "
                "button:has-text('Indicators')"
            ).first
            if await fx_btn.count():
                # Fail-fast: the button can be present-but-not-yet-actionable
                # right after a subchart switch. A default-timeout click blocks
                # the whole 30s before erroring; wait briefly for it to become
                # clickable and cap the click so a transient lag fails quickly
                # and lets the caller's retry loop take over instead of stalling
                # the batch (observed 2026-06-24: 30s Indicators-button timeouts).
                try:
                    await fx_btn.wait_for(state="visible", timeout=5000)
                    await fx_btn.click(timeout=5000)
                except PlaywrightTimeoutError:
                    self._log("[add_favorite_indicator] fx button not clickable within 5s; fail-fast")
                    raise
                await page.wait_for_timeout(350)

        await self._open_favorites_tab_if_present()

        # Best-effort search if input exists; if not, still try direct row match.
        search_box = page.locator(
            "[role='dialog'] input[placeholder*='Search'], "
            "[role='dialog'] input[placeholder*='search'], "
            "[role='dialog'] input[aria-label*='Search'], "
            "[role='dialog'] input[aria-label*='搜尋'], "
            "[role='dialog'] input[type='search'], "
            "[role='dialog'] input[type='text']"
        ).first
        if await search_box.count():
            await search_box.click()
            # User-verified query: this exact phrase reliably surfaces the target.
            await search_box.fill("daily & weekly GEX")
            await page.wait_for_timeout(400)
            dialog = page.locator("[role='dialog']").last
            text_hit = dialog.get_by_text("Daily & Weekly GEX", exact=False).first
            if await text_hit.count():
                await text_hit.click()
                await page.wait_for_timeout(500)
                await self._finish_add_favorite_indicator_attempt(page)
                return

            # Fallback: keyboard confirm current search result.
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(500)
            await self._finish_add_favorite_indicator_attempt(page)
            return

        row_selectors = (
            "[role='dialog'] [role='row'], "
            "[role='dialog'] [class*='item'], "
            "[role='dialog'] [data-name*='list-item']"
        )
        rows = page.locator(row_selectors)
        match_index: int | None = None
        row_count = await rows.count()
        for idx in range(row_count):
            text = (await rows.nth(idx).inner_text()).strip().lower()
            if all(tok in text for tok in target_tokens):
                match_index = idx
                break

        if match_index is None:
            # Last fallback: try exact text selector with caller-provided name.
            exact_row = page.locator(
                f"[role='dialog'] [role='row']:has-text('{_q(name)}'), "
                f"[role='dialog'] [class*='item']:has-text('{_q(name)}')"
            ).first
            if await exact_row.count():
                await exact_row.click()
                await page.wait_for_timeout(350)
                await self._finish_add_favorite_indicator_attempt(page)
                return
            await self._dump_dom("favorite_not_found")
            visible = await self._collect_indicator_dialog_rows(limit=8)
            await page.keyboard.press("Escape")
            raise FavoriteNotFoundError(
                f"Favorite indicator not found: {name}. "
                "Please add it to TradingView favorites first. "
                f"Visible rows: {visible}"
            )
        await rows.nth(match_index).click()
        await page.wait_for_timeout(350)
        await self._finish_add_favorite_indicator_attempt(page)

    async def open_indicator_settings(self, title_keyword: str = "Daily & Weekly GEX") -> None:
        """Open indicator settings from chart legend/context menu."""
        page = self._require_page()
        await page.bring_to_front()

        # If settings dialog is already open for this indicator, continue directly.
        if await self._is_target_settings_dialog_open(title_keyword):
            await self._initialize_indicator_settings_inputs()
            return

        indicator = await self._resolve_visible_indicator_locator(title_keyword)
        if indicator is None:
            hidden_indicator = await self._resolve_any_indicator_locator(title_keyword)
            if hidden_indicator is None:
                await self._dump_dom("open_settings_indicator_missing")
                raise RuntimeError(f"Indicator not found on active chart: {title_keyword}")
            forced = await self._force_open_indicator_settings_via_dom(hidden_indicator)
            if forced:
                await page.wait_for_timeout(260)
                if await self._is_target_settings_dialog_open(title_keyword):
                    await self._initialize_indicator_settings_inputs()
                    return
            # Keep a locator for downstream context-menu fallback.
            indicator = hidden_indicator

        # Path A: force/detached-safe open sequence.
        if await self._try_open_settings_via_indicator(indicator, title_keyword):
            return

        # Path B: click inline settings/gear button if present.
        gear_btn = indicator.locator(
            "button[aria-label*='Settings'], "
            "button[aria-label*='設定'], "
            "[data-name*='legend-source-item-settings'], [data-qa-id='legend-settings-action'], "
            "[class*='settingsButton']"
        ).first
        if await gear_btn.count():
            await gear_btn.click()
            await page.wait_for_timeout(250)
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return

        # Path C: context menu.
        try:
            await indicator.click(button="right", force=True, timeout=1200)
        except Exception:
            try:
                await indicator.evaluate(
                    """
                    (el) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return false;
                      row.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true }));
                      return true;
                    }
                    """
                )
            except Exception:
                pass
        await page.wait_for_timeout(150)
        settings_item = page.locator(
            "[role='menuitem']:has-text('Settings'), "
            "[role='menuitem']:has-text('設定'), "
            "#overlap-manager-root [class*='item']:has-text('Settings'), "
            "#overlap-manager-root [class*='item']:has-text('設定')"
        ).first
        if await settings_item.count():
            await settings_item.click()
            await page.wait_for_timeout(300)
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return

        # Last fallback: search settings text globally in overlap root.
        generic_settings = page.locator(
            "#overlap-manager-root :text('Settings'), "
            "#overlap-manager-root :text('設定')"
        ).first
        if await generic_settings.count():
            await generic_settings.click()
            await page.wait_for_timeout(300)
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return

        if not await self._is_target_settings_dialog_open(title_keyword):
            await self._dump_dom("open_settings_menu_missing")
            raise RuntimeError("Could not find 'Settings' in indicator context menu.")

    async def _resolve_visible_indicator_locator(self, title_keyword: str):
        """Return the first visible legend indicator locator for keyword."""
        scoped = await self._collect_visible_indicator_locators(title_keyword, active_only=True)
        if scoped:
            return scoped[0]
        global_matches = await self._collect_visible_indicator_locators(title_keyword, active_only=False)
        if global_matches:
            return global_matches[0]
        return None

    async def _resolve_any_indicator_locator(self, title_keyword: str):
        """Return first matched legend indicator locator, visible or not."""
        scoped = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if scoped:
            return scoped[0]
        global_matches = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        if global_matches:
            return global_matches[0]
        return None

    async def _force_open_indicator_settings_via_dom(self, locator) -> bool:
        """Try opening settings by dispatching DOM events even when hidden."""
        page = self._require_page()
        try:
            opened = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return false;
                  row.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                  row.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                  row.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
                  return true;
                }
                """
            )
            if opened:
                await page.wait_for_timeout(180)
                return True
        except Exception:
            return False
        return False

    async def _try_open_settings_via_indicator(self, indicator, title_keyword: str) -> bool:
        """Try resilient open sequence that does not depend on visibility.

        TradingView legend rows often span the full chart-pane width. The
        actual hit area (title text + hover icons) is on the left ~200px.
        Playwright's default click target (bbox center) lands on the chart
        canvas instead, which TV interprets as a chart click and may open
        the wrong indicator's settings (whichever overlay is at that
        canvas position). We always target the title text node first.
        """
        page = self._require_page()
        try:
            await indicator.scroll_into_view_if_needed()
        except Exception:
            pass

        if await self._dblclick_indicator_legend_target(indicator):
            await page.wait_for_timeout(220)
            if await self._is_chart_settings_dialog_open():
                self._chart_settings_misopen_count += 1
                self._log("[open_settings] chart-settings-opened-by-mistake; closing and retrying")
                await page.keyboard.press("Escape")
                await self._ensure_indicator_dialog_closed()
                return False
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return True

        # Fallback: synthetic dblclick dispatched directly on the row element
        # is precise (no bbox center math) but may not always reach TV's React
        # listener -- keep as last-ditch attempt.
        forced = await self._force_open_indicator_settings_via_dom(indicator)
        if forced:
            await page.wait_for_timeout(220)
            if await self._is_chart_settings_dialog_open():
                self._chart_settings_misopen_count += 1
                self._log("[open_settings] chart-settings-opened-by-mistake; closing and retrying")
                await page.keyboard.press("Escape")
                await self._ensure_indicator_dialog_closed()
                return False
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return True
        return False

    async def _dblclick_indicator_legend_target(self, locator) -> bool:
        """Double-click on the indicator title node (or row left edge).

        Returns True when a real mouse dblclick was issued on a sane target;
        callers must still verify the resulting dialog matches the row.
        """
        page = self._require_page()
        try:
            target = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return null;
                  const titleNode = row.querySelector(
                    "[data-name='legend-source-item-title'], [data-qa-id~='legend-source-title'], " +
                    "[data-name*='legend-source-item-title'], [data-qa-id~='legend-source-title'], " +
                    "[class*='sourceTitle'], [class*='studyTitle']"
                  ) || row.querySelector("[class*='title']");
                  const rowRect = row.getBoundingClientRect();
                  if (titleNode) {
                    const r = titleNode.getBoundingClientRect();
                    if (r.width > 1 && r.height > 1 && r.width < rowRect.width * 0.9) {
                      return {
                        kind: "title",
                        x: r.left + r.width / 2,
                        y: r.top + r.height / 2,
                        rowLeft: Math.round(rowRect.left),
                        rowWidth: Math.round(rowRect.width)
                      };
                    }
                  }
                  if (rowRect.width <= 0 || rowRect.height <= 0) return null;
                  // Fallback: pin the click to the legend's left edge where
                  // the indicator label/icon area lives in TV's UI.
                  const offsetX = Math.min(80, Math.max(20, rowRect.width * 0.05));
                  return {
                    kind: "row-left",
                    x: rowRect.left + offsetX,
                    y: rowRect.top + rowRect.height / 2,
                    rowLeft: Math.round(rowRect.left),
                    rowWidth: Math.round(rowRect.width)
                  };
                }
                """
            )
        except Exception:
            return False
        if not isinstance(target, dict):
            return False
        x = target.get("x")
        y = target.get("y")
        if x is None or y is None:
            return False
        try:
            await page.mouse.move(float(x), float(y))
            await page.wait_for_timeout(40)
            await page.mouse.dblclick(float(x), float(y))
        except Exception:
            return False
        self._log(
            f"[open_settings] dblclick kind={target.get('kind')} "
            f"x={int(float(x))} y={int(float(y))} "
            f"row_left={target.get('rowLeft')} row_width={target.get('rowWidth')}"
        )
        return True

    async def open_indicator_settings_at(self, title_keyword: str, match_index: int) -> None:
        """Open settings for a specific matched legend indicator (0-based)."""
        page = self._require_page()
        await page.bring_to_front()

        all_candidates = await self._collect_visible_indicator_locators(title_keyword)
        if len(all_candidates) <= match_index:
            # Fallback for compact viewports: index from non-visible matches.
            all_any = await self._collect_any_indicator_locators(title_keyword)
            if len(all_any) <= match_index:
                raise RuntimeError(f"Indicator index out of range for '{title_keyword}': {match_index}")
            indicator = all_any[match_index]
            forced = await self._force_open_indicator_settings_via_dom(indicator)
            if forced:
                await page.wait_for_timeout(220)
                if await self._is_target_settings_dialog_open(title_keyword):
                    await self._initialize_indicator_settings_inputs()
                    return
        else:
            indicator = all_candidates[match_index]

        if await self._try_open_settings_via_indicator(indicator, title_keyword):
            return

        try:
            await indicator.click(button="right", force=True, timeout=1200)
        except Exception:
            try:
                await indicator.evaluate(
                    """
                    (el) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return false;
                      row.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true }));
                      return true;
                    }
                    """
                )
            except Exception:
                pass
        await page.wait_for_timeout(150)
        settings_item = page.locator(
            "[role='menuitem']:has-text('Settings'), "
            "[role='menuitem']:has-text('設定'), "
            "#overlap-manager-root [class*='item']:has-text('Settings'), "
            "#overlap-manager-root [class*='item']:has-text('設定')"
        ).first
        if await settings_item.count():
            await settings_item.click()
            await page.wait_for_timeout(260)
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return
        raise RuntimeError("Could not open settings for indexed indicator.")

    async def _collect_any_indicator_locators(self, title_keyword: str, *, active_only: bool = True) -> list:
        """Collect matched legend indicator locators, including hidden ones."""
        return await self._collect_indicator_locators(
            title_keyword=title_keyword,
            active_only=active_only,
            visible_only=False,
        )

    async def _collect_visible_indicator_locators(self, title_keyword: str, *, active_only: bool = True) -> list:
        """Collect visible legend indicator locators in stable visual order."""
        return await self._collect_indicator_locators(
            title_keyword=title_keyword,
            active_only=active_only,
            visible_only=True,
        )

    @staticmethod
    def _title_keyword_tokens(title_keyword: str) -> list[str]:
        tokens = [tok for tok in re.findall(r"[a-z0-9]+", (title_keyword or "").lower()) if tok]
        return tokens if tokens else ["daily", "weekly", "gex"]

    @staticmethod
    def _normalize_keyword_text(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()

    @staticmethod
    def _normalize_start_date_text(raw: str | None) -> str | None:
        """Normalize TradingView date text to ISO date (YYYY-MM-DD)."""
        text = (raw or "").strip()
        if not text:
            return None
        m = re.search(r"(?<!\d)(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?!\d)", text)
        if not m:
            return None
        try:
            parsed = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
        return parsed.isoformat()

    @staticmethod
    def _canonical_week_monday(d: date) -> date:
        # Futures rows are written with Start date = trading-week Monday − 1 (Sunday 18:00).
        # When comparing a row's stored date to a Monday cutoff, treat Sunday as the
        # following Monday so legitimate futures rows are not deleted as "expired".
        return d + timedelta(days=1) if d.weekday() == 6 else d

    @staticmethod
    def _tokens_match_in_order(text: str, tokens: list[str]) -> bool:
        if not text or not tokens:
            return False
        cursor = 0
        for tok in tokens:
            pos = text.find(tok, cursor)
            if pos < 0:
                return False
            cursor = pos + len(tok)
        return True

    @staticmethod
    def _is_weekly_gex_keyword(title_keyword: str) -> bool:
        tokens = set(PlaywrightCDPAutomator._title_keyword_tokens(title_keyword))
        return {"daily", "weekly", "gex"}.issubset(tokens)

    def _indicator_title_matches_keyword(self, title: str, title_keyword: str) -> bool:
        norm_title = self._normalize_keyword_text(title)
        if not norm_title:
            return False
        norm_keyword = self._normalize_keyword_text(title_keyword)
        tokens = self._title_keyword_tokens(title_keyword)
        # For the target indicator family, keep matching strict to prevent
        # opening unrelated rows that happen to contain overlapping tokens.
        if self._is_weekly_gex_keyword(title_keyword):
            return bool(re.search(r"\bdaily\b.*\bweekly\b.*\bgex\b", norm_title))
        if norm_keyword and norm_keyword in norm_title:
            return True
        return self._tokens_match_in_order(norm_title, tokens)

    async def _indicator_row_title(self, locator) -> str | None:
        """Extract indicator row title text (first line / title node)."""
        try:
            title = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return null;
                  const pickText = (raw) => {
                    if (!raw) return "";
                    return String(raw).replace(/\\s+/g, " ").trim();
                  };
                  const pickNode = (node) => {
                    if (!node) return "";
                    return pickText(node.textContent || "");
                  };
                  const attrs = [
                    row.getAttribute("aria-label"),
                    row.getAttribute("title"),
                    row.getAttribute("data-source-title"),
                    row.getAttribute("data-study-title")
                  ];
                  for (const raw of attrs) {
                    const txt = pickText(raw);
                    if (txt) return txt;
                  }
                  const named = [
                    row.querySelector("[data-name='legend-source-item-title'], [data-qa-id~='legend-source-title']"),
                    row.querySelector("[data-name*='legend-source-item-title'], [data-qa-id~='legend-source-title']"),
                    row.querySelector("[class*='sourceTitle']"),
                    row.querySelector("[class*='studyTitle']"),
                    row.querySelector("[class*='title']")
                  ];
                  for (const node of named) {
                    const txt = pickNode(node);
                    if (txt) return txt;
                  }
                  const raw = (row.innerText || row.textContent || "").trim();
                  if (!raw) return null;
                  const firstLine = raw.split(/\\n+/)[0].trim();
                  if (firstLine) return firstLine;
                  return raw.replace(/\\s+/g, " ").trim() || null;
                }
                """
            )
        except Exception:
            return None
        cleaned = (str(title).strip() if title else "")
        return cleaned or None

    async def _indicator_row_sort_key(self, locator) -> tuple[int, int, int, int]:
        """Compute a stable visual ordering key for legend rows."""
        try:
            data = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return [999999, 999999, 999999, 999999];
                  const legend = row.closest("[data-name='legend'], [class*='legend']");
                  const rect = row.getBoundingClientRect();
                  const legendRect = legend ? legend.getBoundingClientRect() : null;
                  const q = (v) => Number.isFinite(v) ? Math.round(v / 4) : 999999;
                  const y = legendRect ? q(rect.top - legendRect.top) : q(rect.top);
                  const x = legendRect ? q(rect.left - legendRect.left) : q(rect.left);
                  let rowOrder = 999999;
                  if (row.parentElement && row.parentElement.children) {
                    rowOrder = Array.prototype.indexOf.call(row.parentElement.children, row);
                    if (!Number.isFinite(rowOrder) || rowOrder < 0) rowOrder = 999999;
                  }
                  const isVisible = (node) => {
                    if (!node) return false;
                    const r = node.getBoundingClientRect();
                    const st = window.getComputedStyle(node);
                    return r.width > 2 && r.height > 2 && st.display !== "none" && st.visibility !== "hidden";
                  };
                  const legends = Array.from(
                    document.querySelectorAll("[data-name='legend'], [class*='legend']")
                  ).filter(isVisible);
                  legends.sort((a, b) => {
                    const ar = a.getBoundingClientRect();
                    const br = b.getBoundingClientRect();
                    if (Math.abs(ar.top - br.top) > 2) return ar.top - br.top;
                    return ar.left - br.left;
                  });
                  let legendOrder = legends.indexOf(legend);
                  if (!Number.isFinite(legendOrder) || legendOrder < 0) legendOrder = 999999;
                  return [legendOrder, rowOrder, y, x];
                }
                """
            )
            if isinstance(data, (list, tuple)) and len(data) >= 4:
                return (int(data[0]), int(data[1]), int(data[2]), int(data[3]))
        except Exception:
            pass
        return (999999, 999999, 999999, 999999)

    async def _indicator_row_dom_key(self, locator) -> str | None:
        """Best-effort DOM path key for de-duplicating selector overlaps."""
        try:
            key = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return null;
                  const seg = (node) => {
                    const parent = node.parentElement;
                    let idx = -1;
                    if (parent && parent.children) {
                      idx = Array.prototype.indexOf.call(parent.children, node);
                    }
                    const tag = (node.tagName || "").toLowerCase();
                    const dn = node.getAttribute("data-name") || "";
                    const sid = node.getAttribute("data-source-id") || "";
                    const iid = node.getAttribute("data-instance-id") || "";
                    const id = node.id || "";
                    return `${tag}#${dn}#${sid}#${iid}#${id}#${idx}`;
                  };
                  const parts = [];
                  let cur = row;
                  let depth = 0;
                  while (cur && cur.nodeType === Node.ELEMENT_NODE && depth < 8) {
                    parts.push(seg(cur));
                    if (cur.matches("[data-name='legend'], [class*='legend']")) break;
                    cur = cur.parentElement;
                    depth += 1;
                  }
                  return parts.join(">");
                }
                """
            )
        except Exception:
            return None
        return str(key).strip() if key else None

    async def _collect_indicator_locators(
        self,
        *,
        title_keyword: str,
        active_only: bool,
        visible_only: bool,
    ) -> list:
        """Collect target indicator rows in deterministic DOM order.

        Tags every matched row with ``data-gex-scan-row=<idx>`` inside a single
        JS evaluate pass. This avoids:
          - Selector overlap producing duplicate Python locators.
          - Unstable signatures based on live legend text (price tickers).
          - Lazy ``locator.nth(idx)`` resolution that drifts when the legend
            re-renders between operations.
        """
        page = self._require_page()
        scan_attr = "data-gex-scan-row"
        strict_family = self._is_weekly_gex_keyword(title_keyword)
        tokens = list(self._title_keyword_tokens(title_keyword))
        norm_keyword = self._normalize_keyword_text(title_keyword)
        use_scope_root = active_only and self._scoped_subchart_index is not None
        try:
            result = await page.evaluate(
                """
                ({scopeAttr, scanAttr, useScopeRoot, visibleOnly, strictFamily, tokens, normKeyword}) => {
                  document.querySelectorAll(`[${scanAttr}]`).forEach((el) => el.removeAttribute(scanAttr));
                  const isVisible = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 2 && r.height > 2
                      && st.display !== "none" && st.visibility !== "hidden";
                  };
                  const normalize = (s) => (s || "")
                    .toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
                  const scopeRoot = useScopeRoot
                    ? document.querySelector(`[${scopeAttr}='1']`)
                    : null;
                  const root = scopeRoot || document;
                  const raw = root.querySelectorAll(
                    "[data-name='legend-source-item'], [data-qa-id='legend-source-item'], " +
                    "[class*='sourceItem'], " +
                    "[class*='item'][class*='study']"
                  );
                  const seen = new Set();
                  const rows = [];
                  for (const el of raw) {
                    const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                      || el.closest("[class*='sourceItem']")
                      || el.closest("[class*='item'][class*='study']")
                      || el;
                    if (!row || seen.has(row)) continue;
                    seen.add(row);
                    rows.push(row);
                  }
                  const legendOf = (row) =>
                    row.closest("[data-name='legend'], [class*='legend']");
                  rows.sort((a, b) => {
                    const la = legendOf(a);
                    const lb = legendOf(b);
                    if (la !== lb) {
                      const ar = (la || a).getBoundingClientRect();
                      const br = (lb || b).getBoundingClientRect();
                      if (Math.abs(ar.top - br.top) > 2) return ar.top - br.top;
                      if (Math.abs(ar.left - br.left) > 2) return ar.left - br.left;
                    }
                    const pos = a.compareDocumentPosition(b);
                    if (pos & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
                    if (pos & Node.DOCUMENT_POSITION_PRECEDING) return 1;
                    return 0;
                  });
                  const titlesOut = [];
                  let next = 0;
                  for (const row of rows) {
                    if (visibleOnly && !isVisible(row)) continue;
                    let title = "";
                    const titleNode = row.querySelector(
                      "[data-name='legend-source-item-title'], [data-qa-id~='legend-source-title'], " +
                      "[data-name*='legend-source-item-title'], [data-qa-id~='legend-source-title'], " +
                      "[class*='sourceTitle'], [class*='studyTitle']"
                    );
                    if (titleNode) title = (titleNode.textContent || "").trim();
                    if (!title) {
                      const stableAttrs = [
                        row.getAttribute("data-source-title"),
                        row.getAttribute("data-study-title"),
                        row.getAttribute("aria-label"),
                        row.getAttribute("title"),
                      ];
                      for (const v of stableAttrs) {
                        if (v && !title) title = v;
                      }
                    }
                    if (!title) {
                      title = ((row.innerText || row.textContent) || "")
                        .split("\\n")[0].trim();
                    }
                    const ntitle = normalize(title);
                    if (!ntitle) continue;
                    let ok;
                    if (strictFamily) {
                      ok = /\\bdaily\\b.*\\bweekly\\b.*\\bgex\\b/.test(ntitle);
                    } else if (normKeyword && ntitle.indexOf(normKeyword) >= 0) {
                      ok = true;
                    } else {
                      let cursor = 0;
                      ok = true;
                      for (const tok of tokens) {
                        const pos = ntitle.indexOf(tok, cursor);
                        if (pos < 0) { ok = false; break; }
                        cursor = pos + tok.length;
                      }
                    }
                    if (!ok) continue;
                    row.setAttribute(scanAttr, String(next));
                    titlesOut.push(title.replace(/\\s+/g, " ").slice(0, 160));
                    next += 1;
                  }
                  return { count: next, titles: titlesOut };
                }
                """,
                {
                    "scopeAttr": self._scope_attr,
                    "scanAttr": scan_attr,
                    "useScopeRoot": use_scope_root,
                    "visibleOnly": visible_only,
                    "strictFamily": strict_family,
                    "tokens": tokens,
                    "normKeyword": norm_keyword,
                },
            )
        except Exception:
            return []
        if not isinstance(result, dict):
            return []
        count = int(result.get("count") or 0)
        if count <= 0:
            return []
        titles = list(result.get("titles") or [])
        if titles:
            preview = " | ".join(titles[:8])
            self._log(
                "[collect] tagged="
                f"{count} active={int(active_only)} visible={int(visible_only)} "
                f"scope={'pinned' if use_scope_root else 'document'} "
                f"titles=[{preview}]"
            )
        locators: list = []
        for idx in range(count):
            loc = page.locator(f"[{scan_attr}='{idx}']").first
            if active_only and self._scoped_subchart_index is not None:
                try:
                    if not await self._locator_belongs_to_scoped_widget(loc):
                        continue
                except Exception:
                    continue
            locators.append(loc)
        return locators

    async def _locator_belongs_to_scoped_widget(self, locator) -> bool:
        """Best-effort bind a legend row to the currently scoped subchart."""
        idx = self._scoped_subchart_index
        if idx is None:
            return True
        try:
            ok = await locator.evaluate(
                """
                (el, targetIdx) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return false;
                  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
                  const distanceToRect = (rect, target) => {
                    const cx = (rect.left + rect.right) / 2;
                    const cy = (rect.top + rect.bottom) / 2;
                    const nx = clamp(cx, target.left, target.right);
                    const ny = clamp(cy, target.top, target.bottom);
                    const dx = cx - nx;
                    const dy = cy - ny;
                    return Math.sqrt(dx * dx + dy * dy);
                  };
                  const overlaps = (a, b) =>
                    a.right >= b.left && a.left <= b.right && a.bottom >= b.top && a.top <= b.bottom;
                  const widgets = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((node) => {
                    const r = node.getBoundingClientRect();
                    const st = window.getComputedStyle(node);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  if (targetIdx < 0 || targetIdx >= widgets.length) return true;
                  const widgetRects = widgets.map((node) => node.getBoundingClientRect());
                  const rowRect = row.getBoundingClientRect();
                  const legendRoot = row.closest("[data-name='legend'], [class*='legend']");
                  const legendRect = legendRoot ? legendRoot.getBoundingClientRect() : null;
                  const nearestWidgetIndex = (rect) => {
                    if (!rect) return -1;
                    let bestIdx = -1;
                    let bestDist = Number.POSITIVE_INFINITY;
                    for (let i = 0; i < widgetRects.length; i += 1) {
                      const wr = widgetRects[i];
                      const dist = distanceToRect(rect, wr);
                      if (dist < bestDist) {
                        bestDist = dist;
                        bestIdx = i;
                        continue;
                      }
                      if (Math.abs(dist - bestDist) < 1) {
                        // Tie-break: prefer the widget that actually overlaps.
                        if (bestIdx >= 0 && !overlaps(rect, widgetRects[bestIdx]) && overlaps(rect, wr)) {
                          bestIdx = i;
                          bestDist = dist;
                        }
                      }
                    }
                    return bestIdx;
                  };
                  const targetRect = widgetRects[targetIdx];
                  if (overlaps(rowRect, targetRect)) return true;
                  const rowOwner = nearestWidgetIndex(rowRect);
                  if (rowOwner >= 0) return rowOwner === targetIdx;
                  const legendOwner = nearestWidgetIndex(legendRect);
                  if (legendOwner >= 0) {
                    if (legendOwner !== targetIdx) return false;
                    const dist = distanceToRect(rowRect, targetRect);
                    return dist <= 120;
                  }
                  return false;
                }
                """,
                idx,
            )
            return bool(ok)
        except Exception:
            return True

    async def _indicator_search_locator(self, selector: str, *, active_only: bool):
        page = self._require_page()
        if not active_only:
            return page.locator(selector)
        marked_scope = page.locator(f"[{self._scope_attr}='1']").first
        if await marked_scope.count():
            scoped = marked_scope.locator(selector)
            if await scoped.count():
                return scoped
        active_idx = self._scoped_subchart_index
        if active_idx is None:
            active_idx = await self._detect_active_chart_widget_index()
        if active_idx is not None:
            widgets = page.locator("[data-name='chart-widget'], [class*='chart-widget']")
            if await widgets.count() > active_idx:
                scoped = widgets.nth(active_idx).locator(selector)
                if await scoped.count():
                    return scoped
        # Important: in some TV builds, legend rows are rendered outside
        # the widget subtree. Fall back to global query and rely on
        # _locator_belongs_to_scoped_widget() for ownership filtering.
        return page.locator(selector)

    async def _detect_active_chart_widget_index(self) -> int | None:
        page = self._require_page()
        try:
            idx = await page.evaluate(
                """
                () => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  if (!nodes.length) return -1;
                  let bestIdx = 0;
                  let bestScore = -1;
                  for (let i = 0; i < nodes.length; i += 1) {
                    const el = nodes[i];
                    const cls = (el.className || "").toString().toLowerCase();
                    let score = 0;
                    if (cls.includes("active") || cls.includes("selected") || cls.includes("focused")) score += 4;
                    if (el.querySelector("[class*='active'], [class*='selected'], [class*='focused']")) score += 2;
                    if (el.contains(document.activeElement)) score += 3;
                    if (score > bestScore) {
                      bestScore = score;
                      bestIdx = i;
                    }
                  }
                  return bestIdx;
                }
                """
            )
        except Exception:
            return None
        idx = int(idx)
        return None if idx < 0 else idx

    async def count_indicators(self, title_keyword: str = "Daily & Weekly GEX") -> int:
        page = self._require_page()
        await page.bring_to_front()
        candidates = page.locator(
            f"[data-name='legend-source-item'], [data-qa-id='legend-source-item']:has-text('{_q(title_keyword)}'), "
            f"[class*='sourceItem']:has-text('{_q(title_keyword)}'), "
            f"[class*='item'][class*='study']:has-text('{_q(title_keyword)}'), "
            f"[data-name='legend'] [class*='item'][class*='study']:has-text('{_q(title_keyword)}')"
        )
        return await candidates.count()

    async def build_weekly_gex_subchart_cache(
        self,
        *,
        keep_mondays: list[date] | None = None,
        dedupe_duplicates: bool = False,
        target_mondays: set[date] | None = None,
        on_target_row: Callable[
            [date, dict[str, str | None]], Awaitable[bool]
        ] | None = None,
        title_keyword: str = "Daily & Weekly GEX",
    ) -> WeeklyGexSubchartCache:
        """One pass per stable DOM: read each row's start date + weekday levels.

        - ``keep_mondays`` set → rows older than ``min(keep_mondays)`` are
          removed during this pass (cutoff = first kept canonical Monday).
        - ``dedupe_duplicates`` → second-and-later occurrences of the same
          canonical Monday are removed (first wins).
        - ``target_mondays`` + ``on_target_row`` → when a row's canonical
          Monday is in the target set, the callback is invoked **with the
          row's Properties dialog already open**. The callback is responsible
          for closing the dialog (whether it saves or not). Each canonical
          Monday is visited at most once; later duplicates fall into the
          dedupe path above if enabled.

        The callback's return value (``True`` = saved) is OR'd into
        :attr:`WeeklyGexSubchartCache.modified_via_callback` so the parent
        flow can trigger a layout save without re-checking per row.
        """
        page = self._require_page()
        await page.bring_to_front()
        await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
        allow_global_fallback = self._allow_global_indicator_fallback()
        keep_sorted = sorted(set(keep_mondays or []))
        cutoff = keep_sorted[0] if keep_sorted else None
        target_set: set[date] = set(target_mondays or ())
        final_rows: list[WeeklyGexRowSnapshot] = []
        probe_complete = True
        removed_expired = 0
        expired_pending = 0
        removed_duplicates = 0
        handled_target_mondays: set[date] = set()
        modified_via_callback = False
        for _round in range(96):
            candidates = await self._collect_any_indicator_locators(
                title_keyword, active_only=True
            )
            if not candidates and allow_global_fallback:
                candidates = await self._collect_any_indicator_locators(
                    title_keyword, active_only=False
                )
            if not candidates:
                return WeeklyGexSubchartCache(
                    rows=[],
                    probe_complete=True,
                    removed_expired=removed_expired,
                    expired_pending=expired_pending,
                    removed_duplicates=removed_duplicates,
                    handled_target_mondays=handled_target_mondays,
                    modified_via_callback=modified_via_callback,
                )
            pass_rows: list[WeeklyGexRowSnapshot] = []
            seen_canonical: set[date] = set()
            removed = False
            round_expired_failed = 0
            for cand in list(candidates):
                opened = await self._open_settings_for_locator(cand, title_keyword)
                if not opened:
                    probe_complete = False
                    continue
                try:
                    sig = await self._indicator_row_signature(cand)
                except Exception:
                    sig = None
                date_val, _time_val = await self.read_weekly_start_datetime()
                levels = await self.read_weekly_levels()
                normalized = self._normalize_start_date_text(date_val)
                row_monday: date | None = None
                if normalized:
                    try:
                        row_monday = date.fromisoformat(normalized)
                    except ValueError:
                        row_monday = None
                row_canonical = (
                    self._canonical_week_monday(row_monday) if row_monday else None
                )
                if cutoff is not None and row_canonical is not None and row_canonical < cutoff:
                    # Close the Properties dialog first, then reuse the same
                    # row-locator removal helper as the dedicated cleanup
                    # button. The earlier inline path tried to click a
                    # Delete button *inside* indicator-properties-dialog —
                    # but that dialog has no such button on current TV, so
                    # the call always returned False silently.
                    await self.close_settings(save=False)
                    deleted = await self._remove_indicator_by_locator(
                        cand, title_keyword
                    )
                    if deleted:
                        removed_expired += 1
                        removed = True
                        await page.wait_for_timeout(200)
                        break
                    round_expired_failed += 1
                    self._log(
                        "[subchart_cache] expired-remove FAILED row=%s cutoff=%s"
                        % (normalized or "?", cutoff.isoformat())
                    )
                    probe_complete = False
                    continue
                if (
                    dedupe_duplicates
                    and row_canonical is not None
                    and row_canonical in seen_canonical
                ):
                    await self.close_settings(save=False)
                    deleted = await self._remove_indicator_by_locator(
                        cand, title_keyword
                    )
                    if deleted:
                        removed_duplicates += 1
                        removed = True
                        self._log(
                            "[subchart_cache] duplicate row removed monday=%s"
                            % row_canonical.isoformat()
                        )
                        await page.wait_for_timeout(200)
                        break
                    self._log(
                        "[subchart_cache] duplicate-remove FAILED monday=%s"
                        % row_canonical.isoformat()
                    )
                    probe_complete = False
                    continue
                if (
                    on_target_row is not None
                    and row_canonical is not None
                    and row_canonical in target_set
                    and row_canonical not in handled_target_mondays
                ):
                    try:
                        saved = await on_target_row(row_canonical, dict(levels))
                    except Exception as exc:  # noqa: BLE001
                        self._log(
                            "[subchart_cache] on_target_row raised monday=%s err=%s"
                            % (row_canonical.isoformat(), exc)
                        )
                        saved = False
                        try:
                            await self.close_settings(save=False)
                        except Exception:
                            pass
                    handled_target_mondays.add(row_canonical)
                    if saved:
                        modified_via_callback = True
                    # Snapshot still records this row with the values we read
                    # *before* the callback ran. Downstream code only uses
                    # ``cache_dates`` (start_iso set) and ``signature_set``
                    # from the cache; level deltas don't matter once the row
                    # has been claimed via ``handled_target_mondays``.
                    seen_canonical.add(row_canonical)
                    if normalized and sig:
                        pass_rows.append(
                            WeeklyGexRowSnapshot(
                                row_signature=sig,
                                start_iso=normalized,
                                levels=dict(levels),
                            )
                        )
                    else:
                        probe_complete = False
                    continue
                await self.close_settings(save=False)
                if not normalized or not sig:
                    probe_complete = False
                    continue
                if row_canonical is not None:
                    seen_canonical.add(row_canonical)
                pass_rows.append(
                    WeeklyGexRowSnapshot(
                        row_signature=sig,
                        start_iso=normalized,
                        levels=dict(levels),
                    )
                )
            if removed:
                continue
            if len(pass_rows) != len(candidates):
                probe_complete = False
            # Only the final (no-removal) round's failures count toward
            # ``expired_pending`` — earlier rounds' failures may have been
            # resolved by a successful removal of a sibling row.
            expired_pending = round_expired_failed
            final_rows = pass_rows
            break
        self._log(
            "[subchart_cache] built rows=%s probe_complete=%s "
            "removed_expired=%s removed_duplicates=%s expired_pending=%s "
            "handled=%s modified_via_cb=%s cutoff=%s"
            % (
                len(final_rows),
                int(probe_complete),
                removed_expired,
                removed_duplicates,
                expired_pending,
                len(handled_target_mondays),
                int(modified_via_callback),
                cutoff.isoformat() if cutoff else "-",
            )
        )
        return WeeklyGexSubchartCache(
            rows=final_rows,
            probe_complete=probe_complete,
            removed_expired=removed_expired,
            expired_pending=expired_pending,
            removed_duplicates=removed_duplicates,
            handled_target_mondays=handled_target_mondays,
            modified_via_callback=modified_via_callback,
        )

    async def _append_created_row_to_subchart_cache(
        self,
        cache: WeeklyGexSubchartCache,
        *,
        before_signatures: frozenset[str],
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> None:
        """After a successful add, append the new row to ``cache`` (dialog still open)."""
        after = await self._collect_indicator_signatures(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )
        new_only = after - before_signatures
        if not new_only:
            return
        candidates = await self._collect_any_indicator_locators(
            title_keyword, active_only=True
        )
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(
                title_keyword, active_only=False
            )
        for cand in candidates:
            try:
                sig = await self._indicator_row_signature(cand)
            except Exception:
                continue
            if not sig or sig not in new_only:
                continue
            date_val, _ = await self.read_weekly_start_datetime()
            levels = await self.read_weekly_levels()
            norm = self._normalize_start_date_text(date_val)
            if norm:
                cache.rows.append(
                    WeeklyGexRowSnapshot(
                        row_signature=sig,
                        start_iso=norm,
                        levels=dict(levels),
                    )
                )
                self._log("[subchart_cache] appended created row sig=%s start=%s" % (sig[:24], norm))
            break

    async def _append_created_row_from_open_dialog(
        self,
        cache: WeeklyGexSubchartCache,
        *,
        new_row_signature: str,
    ) -> None:
        """Update ``cache`` using the already-open indicator settings (no legend re-scan)."""
        date_val, _ = await self.read_weekly_start_datetime()
        levels = await self.read_weekly_levels()
        norm = self._normalize_start_date_text(date_val)
        if norm and new_row_signature:
            cache.rows.append(
                WeeklyGexRowSnapshot(
                    row_signature=new_row_signature,
                    start_iso=norm,
                    levels=dict(levels),
                )
            )
            self._log(
                "[subchart_cache] appended from_dialog sig=%s start=%s"
                % (new_row_signature[:24], norm)
            )

    async def open_or_create_indicator_for_week(
        self,
        monday: date,
        *,
        title_keyword: str = "Daily & Weekly GEX",
        favorite_name: str = "Daily & Weekly GEX by daniel56_trade",
        subchart_cache: WeeklyGexSubchartCache | None = None,
        dry_run: bool = False,
    ) -> str:
        """Open settings for matching week indicator, or create a new one.

        Returns:
            "existing" when matched indicator found
            "created" when new indicator added for this week
            "would_create" when ``dry_run`` and the week would be added (no favorite/add)

        When ``subchart_cache`` is supplied (from :meth:`build_weekly_gex_subchart_cache`),
        a full per-row probe is skipped for **add** if the live legend still matches
        the cache; **existing** still performs one targeted open.
        """
        target = monday.isoformat()
        page = self._require_page()
        self._chart_settings_misopen_count = 0
        await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
        allow_global_fallback = self._allow_global_indicator_fallback()
        scoped_before = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not scoped_before and allow_global_fallback:
            scoped_before = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        existing_start_dates: set[str] = set()
        opened_existing_rows = 0
        unreadable_existing_rows = 0
        probe_complete = False
        before_count = len(scoped_before)
        probe_candidates = list(scoped_before)
        before_signatures: frozenset[str] = frozenset()

        use_cache_eligible = (
            subchart_cache is not None
            and subchart_cache.probe_complete
            and len(scoped_before) == len(subchart_cache.rows)
        )
        use_cache = False
        if use_cache_eligible:
            cache_dates = {r.start_iso for r in subchart_cache.rows if r.start_iso}
            before_signatures = subchart_cache.signature_set
            if target not in cache_dates:
                # New week: cache already scanned every row; do not re-run
                # _collect_indicator_signatures (N Playwright passes) before add_favorite.
                use_cache = True
                existing_start_dates = set(cache_dates)
                opened_existing_rows = len(subchart_cache.rows)
                unreadable_existing_rows = 0
                probe_complete = True
                self._log(
                    "[open_or_create] subchart_cache_trust_add "
                    "skip_pre_favorite_live_signature_scan=1"
                )
            else:
                live_sigs = await self._collect_indicator_signatures(
                    title_keyword=title_keyword,
                    allow_global_fallback=allow_global_fallback,
                )
                if live_sigs != subchart_cache.signature_set:
                    self._log("[open_or_create] subchart_cache signature mismatch; full probe")
                else:
                    use_cache = True
                    existing_start_dates = set(cache_dates)
                    opened_existing_rows = len(subchart_cache.rows)
                    unreadable_existing_rows = 0
                    probe_complete = True
                    matches = [r for r in subchart_cache.rows if r.start_iso == target]
                    for snap in matches:
                        for cand in probe_candidates:
                            try:
                                sig = await self._indicator_row_signature(cand)
                            except Exception:
                                continue
                            if sig != snap.row_signature:
                                continue
                            if await self._open_settings_for_locator(cand, title_keyword):
                                self._log(
                                    "[open_or_create] subchart_cache_hit_existing "
                                    f"week={target}"
                                )
                                return "existing"
                    self._log("[open_or_create] subchart_cache reopen failed; full probe")
                    use_cache = False

        if not use_cache:
            before_signatures = frozenset(
                await self._collect_indicator_signatures(
                    title_keyword=title_keyword,
                    allow_global_fallback=allow_global_fallback,
                )
            )
            before_count = len(scoped_before)
            probe_candidates = list(scoped_before)
            if before_count > 1:
                self._log(
                    "[open_or_create] full existing probe "
                    f"total={before_count}"
                )
            existing_start_dates = set()
            opened_existing_rows = 0
            unreadable_existing_rows = 0
            for indicator in probe_candidates:
                opened = await self._open_settings_for_locator(indicator, title_keyword)
                if not opened:
                    continue
                opened_existing_rows += 1
                date_val, _ = await self.read_weekly_start_datetime()
                normalized = self._normalize_start_date_text(date_val)
                if normalized:
                    existing_start_dates.add(normalized)
                else:
                    unreadable_existing_rows += 1
                if normalized == target:
                    return "existing"
                await self.close_settings(save=False)
            probe_complete = (
                before_count > 0
                and opened_existing_rows == before_count
                and unreadable_existing_rows == 0
            )
        else:
            self._log(
                "[open_or_create] subchart_cache_fast_add "
                f"rows={before_count} target={target}"
            )
        if existing_start_dates:
            self._log(
                "[open_or_create] existing start_dates="
                f"{','.join(sorted(existing_start_dates))}"
            )

        # Secondary snapshot pass before create:
        # establish a deterministic set of existing Mondays and avoid
        # duplicate add when pre-scan couldn't open all rows.
        if before_count > 0 and target not in existing_start_dates:
            if probe_complete:
                # First probe already opened every row once; snapshot would repeat
                # the same opens only to re-read start_date + levels.
                self._log("[open_or_create] pre-add skip_snapshot probe_complete=1")
            else:
                snapshots = await self._snapshot_weekly_gex_rows(
                    title_keyword=title_keyword,
                    allow_global_fallback=allow_global_fallback,
                )
                snapshot_start_dates = sorted({d.isoformat() for d in snapshots.keys()})
                if snapshot_start_dates:
                    existing_start_dates.update(snapshot_start_dates)
                    self._log(
                        "[open_or_create] pre-add snapshot start_dates="
                        f"{','.join(snapshot_start_dates)}"
                    )
            if target in existing_start_dates:
                recovered_existing = await self._open_settings_for_target_start_date(
                    title_keyword=title_keyword,
                    target_start_date=target,
                    allow_global_fallback=allow_global_fallback,
                )
                if recovered_existing:
                    self._log("[open_or_create] pre-add snapshot recovered existing target start_date")
                    return "existing"
                raise RuntimeError(
                    "Target week already exists but could not reopen it deterministically; "
                    "aborted to avoid duplicate add."
                )
            # At this point ``target`` is confirmed not in ``existing_start_dates``.
            # Adding a brand-new week is safe even if other weeks happen to have
            # duplicate rows (a pre-existing chart state), so long as the probe
            # itself was deterministic for the target week. We only block when
            # the probe is incomplete or there are unreadable rows that could
            # plausibly mask the target week.
            if unreadable_existing_rows > 0:
                raise RuntimeError(
                    "Existing indicator start_date scan has unreadable rows; "
                    f"unreadable={unreadable_existing_rows}, total={before_count}; "
                    "aborted to avoid duplicate add."
                )
            if opened_existing_rows < before_count:
                raise RuntimeError(
                    "Existing indicator scan incomplete before add; "
                    f"opened={opened_existing_rows}, total={before_count}, "
                    "aborted to avoid duplicate add."
                )
            if opened_existing_rows == before_count and len(existing_start_dates) < before_count:
                # Other weeks duplicate; target unambiguously absent. Keep going.
                self._log(
                    "[open_or_create] pre-add probe duplicates_in_other_weeks "
                    f"unique_start_dates={len(existing_start_dates)} total={before_count} "
                    f"target={target}"
                )

        # Safety re-scan before create: only when the first probe did not open every
        # row (transient selector drift / virtualization may hide a matching week).
        if before_count > 0 and not probe_complete:
            recovered_existing = await self._open_settings_for_target_start_date(
                title_keyword=title_keyword,
                target_start_date=target,
                allow_global_fallback=allow_global_fallback,
            )
            if not recovered_existing:
                await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
                for _ in range(2):
                    await page.wait_for_timeout(180)
                    recovered_existing = await self._open_settings_for_target_start_date(
                        title_keyword=title_keyword,
                        target_start_date=target,
                        allow_global_fallback=allow_global_fallback,
                    )
                    if recovered_existing:
                        break
            if recovered_existing:
                self._log("[open_or_create] pre-add recovered existing target start_date")
                return "existing"
        elif before_count > 0 and probe_complete:
            self._log("[open_or_create] pre-add skip_target_rescan probe_complete=1")

        # Legend overflow: rows folded into TV's "+N" are invisible to every scan
        # above, so "target absent" can't be trusted and the new row would land
        # hidden too (strict-delta fail + stray indicator each run). Abort.
        overflow = await self._scoped_legend_overflow()
        if overflow:
            hidden = [t.strip() for t in str(overflow.get("hidden") or "").split(",") if t.strip()]
            hidden_target = sum(1 for t in hidden if self._indicator_title_matches_keyword(t, title_keyword))
            self._log(
                f"[open_or_create] legend_overflow count={overflow.get('count')} "
                f"hidden_target={hidden_target} target={target}"
            )
            try:
                await self.close_settings(save=False)
            except Exception:
                pass
            raise IndicatorLegendOverflowError(
                f"指標清單溢出（+{overflow.get('count')}，其中 {hidden_target} 個 {title_keyword} 被隱藏）："
                "被收進「+N」的指標讀不到也點不到，已中止新增以免重複；"
                "請刪掉多餘指標、移走副圖或放大視窗後重跑"
            )

        if dry_run:
            self._log("[open_or_create] dry_run: would add indicator for week; skipping add_favorite")
            try:
                await self.close_settings(save=False)
            except Exception:
                pass
            return "would_create"

        marker_attr = f"data-gex-existing-{secrets.token_hex(4)}"
        if not use_cache:
            await self._mark_existing_indicator_rows(
                title_keyword=title_keyword,
                marker_attr=marker_attr,
                allow_global_fallback=allow_global_fallback,
            )
        # Document-wide (all panes, hidden rows too) snapshot so a failed add can
        # be rolled back without guessing which row is new.
        preadd_attr = f"data-gex-preadd-{secrets.token_hex(4)}"
        preadd_total = int(
            (
                await self._keyword_rows_snapshot(
                    title_keyword=title_keyword,
                    marker_attr=preadd_attr,
                    mark=True,
                )
            ).get("total", -1)
        )
        await self.add_favorite_indicator(favorite_name)
        try:
            opened = False
            opened_new_sig: str | None = None
            if use_cache:
                opened, opened_new_sig = await self._open_new_row_after_favorite_subchart_cache(
                    title_keyword=title_keyword,
                    before_signatures=before_signatures,
                    before_count=before_count,
                    allow_global_fallback=allow_global_fallback,
                )
            if not opened:
                if use_cache:
                    await self._mark_indicator_rows_matching_signatures(
                        title_keyword=title_keyword,
                        marker_attr=marker_attr,
                        signatures=before_signatures,
                        allow_global_fallback=allow_global_fallback,
                    )
                opened = await self._open_settings_for_newly_added_by_delta(
                    title_keyword=title_keyword,
                    before_signatures=set(before_signatures),
                    marker_attr=marker_attr,
                    allow_global_fallback=allow_global_fallback,
                )
            if not opened:
                # Strict created-path: avoid non-delta guesses that may open old rows.
                await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
                for _ in range(4):
                    await page.wait_for_timeout(220)
                    opened = await self._open_settings_for_newly_added_by_delta(
                        title_keyword=title_keyword,
                        before_signatures=set(before_signatures),
                        marker_attr=marker_attr,
                        allow_global_fallback=allow_global_fallback,
                    )
                    if opened:
                        self._log("[open_or_create] recovered via strict delta polling")
                        break
            if not opened:
                diag = await self._collect_indicator_targeting_diag(
                    title_keyword=title_keyword,
                    marker_attr=marker_attr,
                    before_signatures=set(before_signatures),
                    allow_global_fallback=allow_global_fallback,
                )
                await self._dump_dom("open_or_create_new_row_delta_missing")
                self._log(f"[open_or_create] targeting_fail {diag}")
                # Otherwise the unconfigured indicator stays on the chart and
                # piles up every run (LITE 2026-10-05/06: +6 stray rows).
                rollback_note = await self._rollback_unconfirmed_add(
                    title_keyword=title_keyword,
                    preadd_attr=preadd_attr,
                    preadd_total=preadd_total,
                )
                self._log(f"[open_or_create] rollback {rollback_note}")
                raise RuntimeError(
                    f"新增未生效於當前子圖［{rollback_note}］：strict-delta 未偵測到可確認的新 row；"
                    "Could not deterministically open newly added indicator settings (strict delta mode); "
                    f"aborted to avoid editing the wrong indicator. ({diag})"
                )
            date_val, _ = await self.read_weekly_start_datetime()
            normalized = (date_val or "").strip()
            if date_val is None:
                await self._dump_dom("open_or_create_created_missing_start_field")
                raise RuntimeError(
                    "Opened created indicator settings but Start date field is missing; "
                    "aborted to avoid editing the wrong dialog."
                )
            if normalized and normalized != target and normalized in existing_start_dates:
                created_levels = await self.read_weekly_levels()
                non_empty_days = [
                    day for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
                    if (created_levels.get(day) or "").strip()
                ]
                after_candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
                if not after_candidates and allow_global_fallback:
                    after_candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
                after_count = len(after_candidates)
                if after_count > before_count:
                    self._log(
                        "[open_or_create] created-row duplicate start_date accepted "
                        f"start_date={normalized} before_count={before_count} after_count={after_count} "
                        f"non_empty_days={','.join(non_empty_days) if non_empty_days else '-'}"
                    )
                else:
                    await self.close_settings(save=False)
                    recovered = await self._open_settings_for_target_start_date(
                        title_keyword=title_keyword,
                        target_start_date=target,
                        allow_global_fallback=allow_global_fallback,
                    )
                    if recovered:
                        date_val, _ = await self.read_weekly_start_datetime()
                        normalized = (date_val or "").strip()
                        self._log("[open_or_create] recovered by target start_date scan")
                    if normalized and normalized != target and normalized in existing_start_dates:
                        raise RuntimeError(
                            "Opened a pre-existing indicator after add; "
                            f"expected new week={target}, got existing start_date={normalized}; "
                            f"non_empty_days={','.join(non_empty_days) if non_empty_days else '-'} "
                            f"before_count={before_count} after_count={after_count}"
                        )
            if subchart_cache is not None:
                if opened_new_sig:
                    await self._append_created_row_from_open_dialog(
                        subchart_cache,
                        new_row_signature=opened_new_sig,
                    )
                else:
                    await self._append_created_row_to_subchart_cache(
                        subchart_cache,
                        before_signatures=frozenset(before_signatures),
                        title_keyword=title_keyword,
                        allow_global_fallback=allow_global_fallback,
                    )
            self._log(
                f"[open_or_create] created picked_by_marker attr={marker_attr} "
                f"start_date={normalized or '-'} before_count={before_count}"
            )
            return "created"
        finally:
            await self._clear_indicator_row_marker(marker_attr)
            await self._clear_indicator_row_marker(preadd_attr)

    async def cleanup_and_sort_weekly_gex_indicators(
        self,
        *,
        keep_mondays: list[date],
        ticker: str | None,
        time_str: str = "04:00",
        title_keyword: str = "Daily & Weekly GEX",
        favorite_name: str = "Daily & Weekly GEX by daniel56_trade",
    ) -> dict[str, int]:
        """Delete old rows and rebuild kept weeks in chronological order."""
        page = self._require_page()
        await page.bring_to_front()
        await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
        allow_global_fallback = self._allow_global_indicator_fallback()
        keep_sorted = sorted(set(keep_mondays))
        keep_set = set(keep_sorted)
        cutoff = keep_sorted[0] if keep_sorted else None
        before_rows = await self._count_target_indicators(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )

        snapshots = await self._snapshot_weekly_gex_rows(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )
        before_count = len(snapshots)
        retained_mondays = sorted([m for m in snapshots.keys() if m in keep_set])
        if len(keep_sorted) > 0 and len(retained_mondays) > len(keep_sorted):
            retained_mondays = retained_mondays[-len(keep_sorted):]

        stale_exists = bool(
            cutoff
            and any(self._canonical_week_monday(m) < cutoff for m in snapshots.keys())
        )
        duplicate_rows = before_rows > len(snapshots)
        needs_reorder = before_rows > 1
        needs_cleanup = stale_exists or duplicate_rows or needs_reorder
        if not needs_cleanup:
            self._log(
                "[cleanup] no-op "
                f"before_rows={before_rows} unique_weeks={before_count} "
                f"keep_target={len(keep_sorted)} ticker={str(ticker or '').strip().upper() or '-'}"
            )
            return {
                "before": before_count,
                "before_rows": before_rows,
                "keep_target": len(keep_sorted),
                "kept_existing": len(retained_mondays),
                "removed": 0,
                "recreated": 0,
                "remaining_after_remove": before_rows,
            }

        plans: list[tuple[date, dict[str, str | None]]] = []
        token = str(ticker or "").strip().upper()
        for monday in keep_sorted:
            snap_levels = snapshots.get(monday) or {}
            merged: dict[str, str | None] = {
                day: ((snap_levels.get(day) or "").strip() or None)
                for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
            }
            has_snapshot = monday in snapshots
            has_db_data = False
            if token:
                db_codes = db.fetch_tv_codes_for_week(ticker=token, monday=monday)
                for day, code in db_codes.items():
                    if code:
                        merged[day] = code
                        has_db_data = True
            if not has_snapshot and not has_db_data:
                continue
            plans.append((monday, merged))

        if before_rows > 0 and not plans:
            raise RuntimeError(
                "Cleanup 無可重建計畫（無快照且 DB 無對應週資料），已中止以避免誤刪。"
            )

        removed, remaining_after_remove = await self._remove_all_target_indicators(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )
        if before_rows > 0 and remaining_after_remove > 0:
            diag = await self._collect_indicator_targeting_diag(
                title_keyword=title_keyword,
                marker_attr=f"cleanup-diag-{secrets.token_hex(3)}",
                before_signatures=None,
                allow_global_fallback=allow_global_fallback,
            )
            await self._dump_dom("cleanup_remove_incomplete")
            raise RuntimeError(
                "Cleanup 刪除未完成，已中止以避免重寫既有 indicator；"
                f"before_rows={before_rows}, removed={removed}, remaining={remaining_after_remove}, diag={diag}"
            )

        recreated = 0
        for monday, codes in plans:
            await self.open_or_create_indicator_for_week(
                monday=monday,
                title_keyword=title_keyword,
                favorite_name=favorite_name,
            )
            await self.set_weekly_start_date(monday=monday, time_str=time_str)
            await self.fill_weekly_levels(codes)
            await self.close_settings(save=True)
            recreated += 1
        self._log(
            "[cleanup] "
            f"before={before_count} before_rows={before_rows} keep_target={len(keep_sorted)} "
            f"kept_existing={len(retained_mondays)} removed={removed} recreated={recreated} "
            f"remaining={remaining_after_remove} ticker={token or '-'}"
        )
        return {
            "before": before_count,
            "before_rows": before_rows,
            "keep_target": len(keep_sorted),
            "kept_existing": len(retained_mondays),
            "removed": removed,
            "recreated": recreated,
            "remaining_after_remove": remaining_after_remove,
        }

    async def remove_expired_weekly_gex_indicators(
        self,
        *,
        keep_mondays: list[date],
        title_keyword: str = "Daily & Weekly GEX",
    ) -> dict[str, int]:
        """Delete only rows whose week Monday is strictly before the rolling keep window.

        Does not add indicators, reorder, or refresh kept weeks — only removes stale rows.
        """
        page = self._require_page()
        await page.bring_to_front()
        await self._ensure_indicator_legend_expanded(title_keyword=title_keyword)
        allow_global_fallback = self._allow_global_indicator_fallback()
        keep_sorted = sorted(set(keep_mondays))
        if not keep_sorted:
            return {
                "before": 0,
                "before_rows": 0,
                "removed": 0,
                "recreated": 0,
            }
        cutoff = keep_sorted[0]
        before_rows = await self._count_target_indicators(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )
        removed_total = 0
        for _round in range(96):
            candidates = await self._collect_any_indicator_locators(
                title_keyword, active_only=True
            )
            if not candidates and allow_global_fallback:
                candidates = await self._collect_any_indicator_locators(
                    title_keyword, active_only=False
                )
            if not candidates:
                break
            removed_this_round = False
            for cand in candidates:
                opened = await self._open_settings_for_locator(
                    cand, title_keyword, allow_context_menu=False
                )
                if not opened:
                    continue
                date_val, _time_val = await self.read_weekly_start_datetime()
                await self.close_settings(save=False)
                normalized = self._normalize_start_date_text(date_val)
                if not normalized:
                    continue
                try:
                    row_monday = date.fromisoformat(normalized)
                except ValueError:
                    continue
                if self._canonical_week_monday(row_monday) >= cutoff:
                    continue
                deleted = await self._remove_indicator_by_locator(cand, title_keyword)
                if deleted:
                    removed_total += 1
                    removed_this_round = True
                    await page.wait_for_timeout(200)
                    break
            if not removed_this_round:
                break
        self._log(
            "[remove_expired] "
            f"before_rows={before_rows} removed={removed_total} "
            f"keep_since={cutoff.isoformat()} ticker_window={len(keep_sorted)}w"
        )
        return {
            "before": before_rows,
            "before_rows": before_rows,
            "removed": removed_total,
            "recreated": 0,
        }

    async def _snapshot_weekly_gex_rows(
        self,
        *,
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> dict[date, dict[str, str | None]]:
        """Capture start date + Mon~Fri values for matched indicators."""
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        out: dict[date, dict[str, str | None]] = {}
        for cand in list(candidates):
            opened = await self._open_settings_for_locator(cand, title_keyword)
            if not opened:
                continue
            date_val, _time_val = await self.read_weekly_start_datetime()
            normalized = self._normalize_start_date_text(date_val)
            levels = await self.read_weekly_levels()
            await self.close_settings(save=False)
            if not normalized:
                continue
            monday = date.fromisoformat(normalized)
            prev = out.get(monday)
            if prev is None or self._count_non_empty_levels(levels) >= self._count_non_empty_levels(prev):
                out[monday] = levels
        return out

    @staticmethod
    def _count_non_empty_levels(levels: dict[str, str | None]) -> int:
        return sum(
            1
            for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
            if (levels.get(day) or "").strip()
        )

    async def _remove_all_target_indicators(
        self,
        *,
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> tuple[int, int]:
        removed = 0
        remaining = await self._count_target_indicators(
            title_keyword=title_keyword,
            allow_global_fallback=allow_global_fallback,
        )
        for _ in range(96):
            if remaining <= 0:
                break
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
            if not candidates and allow_global_fallback:
                candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
            if not candidates:
                break
            removed_this_round = False
            for cand in candidates:
                before = remaining
                _attempted = await self._remove_indicator_by_locator(cand, title_keyword)
                await self._require_page().wait_for_timeout(180)
                remaining = await self._count_target_indicators(
                    title_keyword=title_keyword,
                    allow_global_fallback=allow_global_fallback,
                )
                if remaining < before:
                    removed += (before - remaining)
                    removed_this_round = True
                    break
            if not removed_this_round:
                break
        return removed, remaining

    async def _count_target_indicators(
        self,
        *,
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> int:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        return len(candidates)

    async def _remove_indicator_by_locator(self, indicator, title_keyword: str) -> bool:
        """Best-effort delete one indicator row via context menu/settings."""
        page = self._require_page()
        await page.bring_to_front()
        await self._close_chart_settings_if_open()

        row_remove_btn = indicator.locator(
            "button[aria-label*='Remove'], "
            "button[aria-label*='Delete'], "
            "button[aria-label*='移除'], "
            "button[aria-label*='刪除'], "
            "button[title*='Remove'], "
            "button[title*='Delete'], "
            "button[title*='移除'], "
            "button[title*='刪除']"
        ).first
        if await row_remove_btn.count():
            try:
                await row_remove_btn.click(force=True, timeout=1200)
                await page.wait_for_timeout(180)
                await self._confirm_delete_dialog_if_present()
                await self._close_chart_settings_if_open()
                return True
            except Exception:
                pass

        direct_clicked = await self._try_click_row_remove_control(indicator)
        if direct_clicked:
            await page.wait_for_timeout(180)
            await self._confirm_delete_dialog_if_present()
            await self._close_chart_settings_if_open()
            return True

        try:
            # Focus row first so context menu targets the indicator row.
            await indicator.click(force=True, timeout=900)
        except Exception:
            pass
        try:
            await indicator.click(button="right", force=True, timeout=1200)
        except Exception:
            try:
                await indicator.evaluate(
                    """
                    (el) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return false;
                      row.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                      row.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                      row.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true }));
                      return true;
                    }
                    """
                )
            except Exception:
                pass
        await page.wait_for_timeout(160)
        remove_menu = page.locator(
            "[role='menuitem']:has-text('Remove'), "
            "[role='menuitem']:has-text('Delete'), "
            "[role='menuitem']:has-text('移除'), "
            "[role='menuitem']:has-text('刪除'), "
            "[role='menuitem']:has-text('移掉'), "
            "[role='menuitem']:has-text('移除研究'), "
            "[role='menuitem']:has-text('移除指標'), "
            "#overlap-manager-root [class*='item']:has-text('Remove'), "
            "#overlap-manager-root [class*='item']:has-text('Delete'), "
            "#overlap-manager-root [class*='item']:has-text('移除'), "
            "#overlap-manager-root [class*='item']:has-text('刪除'), "
            "#overlap-manager-root [class*='item']:has-text('移掉'), "
            "#overlap-manager-root [class*='item']:has-text('移除研究'), "
            "#overlap-manager-root [class*='item']:has-text('移除指標')"
        ).first
        if await remove_menu.count():
            try:
                await remove_menu.click()
                await page.wait_for_timeout(200)
                await self._confirm_delete_dialog_if_present()
                await self._close_chart_settings_if_open()
                return True
            except Exception:
                pass

        delete_icon = indicator.locator(
            "button[aria-label*='Remove'], "
            "button[aria-label*='Delete'], "
            "button[aria-label*='移除'], "
            "button[aria-label*='刪除'], "
            "button[data-name*='remove'], "
            "button[data-name*='delete']"
        ).first
        if await delete_icon.count():
            try:
                await delete_icon.click(timeout=1000)
                await page.wait_for_timeout(160)
                await self._confirm_delete_dialog_if_present()
                await self._close_chart_settings_if_open()
                return True
            except Exception:
                pass

        opened = await self._open_settings_for_locator(
            indicator,
            title_keyword,
            allow_context_menu=True,
        )
        if not opened:
            return False
        remove_btn = page.locator(
            "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('Remove'), "
            "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('Delete'), "
            "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('移除'), "
            "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('刪除')"
        ).first
        if await remove_btn.count() == 0:
            await self.close_settings(save=False)
            return False
        try:
            await remove_btn.click()
            await page.wait_for_timeout(180)
            await self._confirm_delete_dialog_if_present()
            await self._close_chart_settings_if_open()
            return True
        except Exception:
            await self.close_settings(save=False)
            return False

    async def _confirm_delete_dialog_if_present(self) -> None:
        page = self._require_page()
        confirm = page.locator(
            "[role='dialog'] button:has-text('Remove'), "
            "[role='dialog'] button:has-text('Delete'), "
            "[role='dialog'] button:has-text('Yes'), "
            "[role='dialog'] button:has-text('OK'), "
            "[role='dialog'] button:has-text('移除'), "
            "[role='dialog'] button:has-text('刪除'), "
            "[role='dialog'] button:has-text('確認'), "
            "[role='dialog'] button:has-text('確定'), "
            "[role='dialog'] button:has-text('是')"
        ).first
        if await confirm.count():
            try:
                await confirm.click(timeout=1000)
                await page.wait_for_timeout(180)
            except Exception:
                pass

    async def _close_chart_settings_if_open(self) -> None:
        page = self._require_page()
        try:
            if await self._is_chart_settings_dialog_open():
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(120)
        except Exception:
            return

    async def _try_click_row_remove_control(self, indicator) -> bool:
        """Try row-local remove/delete controls without opening settings."""
        try:
            clicked = await indicator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return false;
                  row.dispatchEvent(new MouseEvent("mousemove", { bubbles: true }));
                  row.dispatchEvent(new MouseEvent("mouseenter", { bubbles: true }));
                  const controls = Array.from(
                    row.querySelectorAll("button, [role='button'], [data-name], [class*='button']")
                  );
                  const score = (node) => {
                    const attrs = [
                      node.getAttribute("aria-label") || "",
                      node.getAttribute("title") || "",
                      node.getAttribute("data-name") || "",
                      (node.className || "").toString(),
                      node.textContent || "",
                    ].join(" ").toLowerCase();
                    let s = 0;
                    if (/remove|delete|trash|close|dismiss|remove study/.test(attrs)) s += 6;
                    if (/移除|刪除|移掉|關閉/.test(attrs)) s += 6;
                    if (/settings|設定|齒輪/.test(attrs)) s -= 5;
                    return s;
                  };
                  controls.sort((a, b) => score(b) - score(a));
                  for (const node of controls.slice(0, 8)) {
                    if (score(node) <= 0) continue;
                    try {
                      node.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                      node.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                      node.dispatchEvent(new MouseEvent("click", { bubbles: true }));
                      return true;
                    } catch (_) {
                      continue;
                    }
                  }
                  return false;
                }
                """
            )
        except Exception:
            return False
        return bool(clicked)

    async def _try_click_row_settings_control(self, indicator) -> bool:
        """Try row-local settings/gear controls before using context menu."""
        try:
            clicked = await indicator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return false;
                  row.dispatchEvent(new MouseEvent("mousemove", { bubbles: true }));
                  row.dispatchEvent(new MouseEvent("mouseenter", { bubbles: true }));
                  const controls = Array.from(
                    row.querySelectorAll("button, [role='button'], [data-name], [class*='button']")
                  );
                  const score = (node) => {
                    const attrs = [
                      node.getAttribute("aria-label") || "",
                      node.getAttribute("title") || "",
                      node.getAttribute("data-name") || "",
                      (node.className || "").toString(),
                      node.textContent || "",
                    ].join(" ").toLowerCase();
                    let s = 0;
                    if (/settings|gear|cog|format/.test(attrs)) s += 7;
                    if (/設定|齒輪|格式/.test(attrs)) s += 7;
                    if (/remove|delete|trash|close|dismiss/.test(attrs)) s -= 7;
                    if (/移除|刪除|移掉|關閉/.test(attrs)) s -= 7;
                    return s;
                  };
                  controls.sort((a, b) => score(b) - score(a));
                  for (const node of controls.slice(0, 8)) {
                    if (score(node) <= 0) continue;
                    try {
                      node.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
                      node.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
                      node.dispatchEvent(new MouseEvent("click", { bubbles: true }));
                      return true;
                    } catch (_) {
                      continue;
                    }
                  }
                  return false;
                }
                """
            )
        except Exception:
            return False
        return bool(clicked)

    async def _scroll_indicator_row_into_view(self, indicator) -> bool:
        """Try scrolling an indicator row into the legend viewport."""
        page = self._require_page()
        try:
            scrolled = await indicator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row || !row.scrollIntoView) return false;
                  row.scrollIntoView({ block: "center", inline: "nearest" });
                  return true;
                }
                """
            )
            if not scrolled:
                return False
            await page.wait_for_timeout(120)
            return bool(await indicator.is_visible())
        except Exception:
            return False

    async def _mark_existing_indicator_rows(
        self,
        *,
        title_keyword: str,
        marker_attr: str,
        allow_global_fallback: bool,
    ) -> None:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        for cand in candidates:
            try:
                await cand.evaluate(
                    """
                    (el, markerAttr) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return;
                      row.setAttribute(markerAttr, "1");
                    }
                    """,
                    marker_attr,
                )
            except Exception:
                continue

    async def _mark_indicator_rows_matching_signatures(
        self,
        *,
        title_keyword: str,
        marker_attr: str,
        signatures: frozenset[str],
        allow_global_fallback: bool,
    ) -> None:
        """Tag only rows whose legend signature is in ``signatures`` (pre-add rows)."""
        if not signatures:
            return
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        for cand in candidates:
            try:
                sig = await self._indicator_row_signature(cand)
            except Exception:
                continue
            if not sig or sig not in signatures:
                continue
            try:
                await cand.evaluate(
                    """
                    (el, markerAttr) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return;
                      row.setAttribute(markerAttr, "1");
                    }
                    """,
                    marker_attr,
                )
            except Exception:
                continue

    async def _open_new_row_after_favorite_subchart_cache(
        self,
        *,
        title_keyword: str,
        before_signatures: frozenset[str],
        before_count: int,
        allow_global_fallback: bool,
        settle_rounds: int = 8,
    ) -> tuple[bool, str | None]:
        """Open settings on the newly added row without scanning every legend signature first.

        TradingView usually appends a favorite study as the last legend row for the pane.
        When ``len(rows) == before_count + 1``, we only read **one** signature (last row) and
        open it if that signature is new. Falls back to a full singleton-diff scan only when
        the count heuristic does not match.
        """
        page = self._require_page()
        for attempt in range(settle_rounds):
            if attempt:
                await page.wait_for_timeout(260)
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
            if not candidates and allow_global_fallback:
                candidates = await self._collect_any_indicator_locators(
                    title_keyword, active_only=False
                )
            n = len(candidates)
            if n == before_count + 1:
                last = candidates[-1]
                try:
                    sig = await self._indicator_row_signature(last)
                except Exception:
                    sig = None
                if sig and sig not in before_signatures:
                    ok = await self._open_settings_for_locator(last, title_keyword)
                    if ok:
                        self._log(
                            "[open_or_create] new_row_by_count_plus_one "
                            f"attempt={attempt + 1}/{settle_rounds}"
                        )
                        return True, sig
                self._log(
                    "[open_or_create] new_row_count_plus_one_bad_tail "
                    f"attempt={attempt + 1} n={n}"
                )
            elif n > before_count + 1:
                self._log(
                    "[open_or_create] new_row_count_overshoot n=%s before=%s"
                    % (n, before_count)
                )
                break
        for attempt in range(3):
            if attempt:
                await page.wait_for_timeout(240)
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
            if not candidates and allow_global_fallback:
                candidates = await self._collect_any_indicator_locators(
                    title_keyword, active_only=False
                )
            fresh: list = []
            for cand in candidates:
                try:
                    sig = await self._indicator_row_signature(cand)
                except Exception:
                    continue
                if sig and sig not in before_signatures:
                    fresh.append((cand, sig))
            if len(fresh) == 1:
                ok = await self._open_settings_for_locator(fresh[0][0], title_keyword)
                if ok:
                    self._log("[open_or_create] new_row_singleton_sig_scan")
                    return True, fresh[0][1]
                return False, None
            if len(fresh) > 1:
                self._log(
                    "[open_or_create] new_row_sig_ambiguous n=%s; marker+delta"
                    % len(fresh)
                )
                break
        self._log("[open_or_create] new_row_open_failed_prescan")
        return False, None

    async def _open_settings_for_active_or_unmarked_row(
        self,
        *,
        title_keyword: str,
        marker_attr: str,
        allow_global_fallback: bool,
    ) -> bool:
        page = self._require_page()
        candidates = await self._collect_visible_indicator_locators(title_keyword, active_only=True)
        if not candidates:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_visible_indicator_locators(title_keyword, active_only=False)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)

        active: list = []
        unmarked: list = []
        for cand in candidates:
            try:
                status = await cand.evaluate(
                    """
                    (el, markerAttr) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return { active: false, marked: true };
                      const cls = (row.className || "").toString().toLowerCase();
                      const isActive =
                        cls.includes("active") ||
                        cls.includes("selected") ||
                        cls.includes("focused") ||
                        (row.getAttribute("aria-selected") || "").toLowerCase() === "true" ||
                        row.contains(document.activeElement);
                      const isMarked = row.hasAttribute(markerAttr);
                      return { active: !!isActive, marked: !!isMarked };
                    }
                    """,
                    marker_attr,
                )
            except Exception:
                continue
            if isinstance(status, dict) and bool(status.get("active")):
                active.append(cand)
            if isinstance(status, dict) and not bool(status.get("marked")):
                unmarked.append(cand)

        picks = active or unmarked
        # Check all picks; do not truncate to avoid missing correct row.
        for cand in picks:
            if await self._open_settings_for_locator(cand, title_keyword):
                return True
            if self._chart_settings_misopen_count >= self._chart_settings_misopen_limit:
                self._log(
                    "[open_settings] abort-after-misopen-limit "
                    f"count={self._chart_settings_misopen_count}"
                )
                return False
            await page.wait_for_timeout(120)
        if not picks and len(candidates) == 1:
            # Safe downgrade: only one candidate exists in scoped search.
            # Try opening it directly instead of failing on missing active/unmarked signal.
            self._log("[open_settings] single-candidate fallback")
            return await self._open_settings_for_locator(candidates[0], title_keyword)
        return False

    async def _open_settings_for_newly_added_by_delta(
        self,
        *,
        title_keyword: str,
        before_signatures: set[str],
        marker_attr: str,
        allow_global_fallback: bool,
    ) -> bool:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)

        unmarked_rows: list = []
        unmarked_visible_rows: list = []
        unmarked_total = 0
        sig_delta_total = 0
        visible_total = 0
        for cand in candidates:
            marked = await self._indicator_row_marked_status(cand, marker_attr=marker_attr)
            sig = await self._indicator_row_signature(cand)
            try:
                is_visible = await cand.is_visible()
            except Exception:
                is_visible = False
            is_unmarked = marked is False
            is_sig_delta = bool(sig) and sig not in before_signatures
            if is_visible:
                visible_total += 1
            if is_unmarked:
                unmarked_total += 1
                unmarked_rows.append(cand)
                if is_visible:
                    unmarked_visible_rows.append(cand)
            if is_sig_delta:
                sig_delta_total += 1

        self._log(
            "[open_settings] delta-scan "
            f"total={len(candidates)} unmarked={unmarked_total} sig_delta={sig_delta_total} "
            f"visible={visible_total} strict={len(unmarked_visible_rows)}"
        )

        if len(unmarked_visible_rows) == 1:
            self._log("[open_settings] delta-target hit=1")
            return await self._open_settings_for_locator(unmarked_visible_rows[0], title_keyword)
        if len(unmarked_visible_rows) > 1:
            self._log(f"[open_settings] delta-target ambiguous={len(unmarked_visible_rows)}")
            return False
        if len(unmarked_rows) == 1:
            self._log("[open_settings] delta-target hidden-only; try reveal")
            if await self._scroll_indicator_row_into_view(unmarked_rows[0]):
                return await self._open_settings_for_locator(unmarked_rows[0], title_keyword)
            return False
        return False

    async def _open_settings_for_target_start_date(
        self,
        *,
        title_keyword: str,
        target_start_date: str,
        allow_global_fallback: bool,
    ) -> bool:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        skipped: list = []
        for cand in candidates:
            opened = await self._open_settings_for_locator(cand, title_keyword)
            if not opened:
                skipped.append(cand)
                continue
            date_val, _ = await self.read_weekly_start_datetime()
            normalized = self._normalize_start_date_text(date_val)
            if normalized == target_start_date:
                return True
            await self.close_settings(save=False)
        # Retry previously skipped rows once after a short settle delay.
        for cand in skipped:
            await self._require_page().wait_for_timeout(120)
            opened = await self._open_settings_for_locator(cand, title_keyword)
            if not opened:
                continue
            date_val, _ = await self.read_weekly_start_datetime()
            normalized = self._normalize_start_date_text(date_val)
            if normalized == target_start_date:
                return True
            await self.close_settings(save=False)
        return False

    async def _open_settings_for_latest_row_fallback(
        self,
        *,
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> bool:
        candidates = await self._collect_visible_indicator_locators(title_keyword, active_only=True)
        if not candidates:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_visible_indicator_locators(title_keyword, active_only=False)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        if not candidates:
            return False
        dated_candidates: list[tuple[date, object]] = []
        for cand in candidates:
            opened = await self._open_settings_for_locator(cand, title_keyword)
            if not opened:
                continue
            date_val, _ = await self.read_weekly_start_datetime()
            normalized = self._normalize_start_date_text(date_val)
            await self.close_settings(save=False)
            if not normalized:
                continue
            d = date.fromisoformat(normalized)
            dated_candidates.append((d, cand))
        if not dated_candidates:
            return False
        dated_candidates.sort(key=lambda it: it[0])
        newest = dated_candidates[-1][1]
        return await self._open_settings_for_locator(newest, title_keyword)

    async def _collect_indicator_signatures(
        self,
        *,
        title_keyword: str,
        allow_global_fallback: bool,
    ) -> set[str]:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)

        out: set[str] = set()
        for cand in candidates:
            sig = await self._indicator_row_signature(cand)
            if sig:
                out.add(sig)
        return out

    async def _indicator_row_marked_status(self, locator, *, marker_attr: str) -> bool | None:
        try:
            marked = await locator.evaluate(
                """
                (el, markerAttr) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return null;
                  return row.hasAttribute(markerAttr);
                }
                """,
                marker_attr,
            )
        except Exception:
            return None
        if marked is None:
            return None
        return bool(marked)

    async def _indicator_row_signature(self, locator) -> str | None:
        try:
            sig = await locator.evaluate(
                """
                (el) => {
                  const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                    || el.closest("[class*='sourceItem']")
                    || el.closest("[class*='item'][class*='study']")
                    || el;
                  if (!row) return null;
                  const q = (n) => Number.isFinite(n) ? Math.round(n / 6) : -1;
                  const txt = (row.innerText || "").replace(/\\s+/g, " ").trim().slice(0, 220);
                  const rowRect = row.getBoundingClientRect();
                  const legend = row.closest("[data-name='legend'], [class*='legend']");
                  const legendRect = legend ? legend.getBoundingClientRect() : null;
                  const widgets = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  ).filter((node) => {
                    const r = node.getBoundingClientRect();
                    const st = window.getComputedStyle(node);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  });
                  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
                  const nearestWidgetIndex = (rect) => {
                    if (!rect || !widgets.length) return -1;
                    let bestIdx = -1;
                    let bestDist = Number.POSITIVE_INFINITY;
                    for (let i = 0; i < widgets.length; i += 1) {
                      const wr = widgets[i].getBoundingClientRect();
                      const cx = (rect.left + rect.right) / 2;
                      const cy = (rect.top + rect.bottom) / 2;
                      const nx = clamp(cx, wr.left, wr.right);
                      const ny = clamp(cy, wr.top, wr.bottom);
                      const dx = cx - nx;
                      const dy = cy - ny;
                      const dist = Math.sqrt(dx * dx + dy * dy);
                      if (dist < bestDist) {
                        bestDist = dist;
                        bestIdx = i;
                      }
                    }
                    return bestIdx;
                  };
                  const rowOwner = nearestWidgetIndex(rowRect);
                  const legendOwner = nearestWidgetIndex(legendRect);
                  const rowGeom = legendRect
                    ? `${q(rowRect.left - legendRect.left)}:${q(rowRect.top - legendRect.top)}:${q(rowRect.width)}:${q(rowRect.height)}`
                    : `${q(rowRect.left)}:${q(rowRect.top)}:${q(rowRect.width)}:${q(rowRect.height)}`;
                  const legendGeom = legendRect
                    ? `${q(legendRect.left)}:${q(legendRect.top)}:${q(legendRect.width)}:${q(legendRect.height)}`
                    : "-:-:-:-";
                  const attrs = [
                    row.getAttribute("id") || "",
                    row.getAttribute("data-name") || "",
                    row.getAttribute("data-qa-id") || "",
                    row.getAttribute("data-source-id") || "",
                    row.getAttribute("data-study-id") || "",
                    row.getAttribute("data-instance-id") || "",
                    row.getAttribute("data-slot") || "",
                    row.getAttribute("aria-label") || "",
                    row.getAttribute("role") || "",
                  ];
                  const cls = (row.className || "").toString().replace(/\\s+/g, " ").trim().slice(0, 80);
                  return `${attrs.join("|")}::w=${rowOwner}|lw=${legendOwner}|rg=${rowGeom}|lg=${legendGeom}|cls=${cls}|txt=${txt}`;
                }
                """
            )
        except Exception:
            return None
        return str(sig).strip() if sig else None

    async def _collect_indicator_targeting_diag(
        self,
        *,
        title_keyword: str,
        marker_attr: str,
        before_signatures: set[str] | None = None,
        allow_global_fallback: bool,
    ) -> str:
        candidates = await self._collect_any_indicator_locators(title_keyword, active_only=True)
        if not candidates and allow_global_fallback:
            candidates = await self._collect_any_indicator_locators(title_keyword, active_only=False)
        matched = len(candidates)
        unmarked = 0
        active = 0
        sig_delta = 0
        sig_missing = 0
        for cand in candidates:
            try:
                status = await cand.evaluate(
                    """
                    (el, markerAttr) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return { active: false, marked: true };
                      const cls = (row.className || "").toString().toLowerCase();
                      const isActive =
                        cls.includes("active") ||
                        cls.includes("selected") ||
                        cls.includes("focused") ||
                        (row.getAttribute("aria-selected") || "").toLowerCase() === "true" ||
                        row.contains(document.activeElement);
                      const isMarked = row.hasAttribute(markerAttr);
                      return { active: !!isActive, marked: !!isMarked };
                    }
                    """,
                    marker_attr,
                )
            except Exception:
                continue
            if isinstance(status, dict):
                if bool(status.get("active")):
                    active += 1
                if not bool(status.get("marked")):
                    unmarked += 1
            sig = await self._indicator_row_signature(cand)
            if not sig:
                sig_missing += 1
            elif before_signatures is not None and sig not in before_signatures:
                sig_delta += 1
        scope_mode = "scoped_only" if not allow_global_fallback else "scoped_plus_global"
        return (
            f"matched={matched} unmarked={unmarked} active={active} "
            f"sig_delta={sig_delta if before_signatures is not None else '-'} "
            f"sig_missing={sig_missing} scope={scope_mode}"
        )

    def _allow_global_indicator_fallback(self) -> bool:
        """When subchart is pinned, never expand to global legend matching."""
        return self._scoped_subchart_index is None

    async def _ensure_indicator_legend_expanded(self, *, title_keyword: str) -> None:
        """Force-expand indicator legend in current scoped chart when collapsed.

        Delegates to :meth:`expand_collapsed_indicator_rows` (per-pane, multi-round,
        including ``⌄ N`` style chips). The legacy early-exit path that skipped expansion
        whenever *any* legend row was visible has been removed.
        """
        page = self._require_page()
        widx = int(self._scoped_subchart_index) if self._scoped_subchart_index is not None else 0
        await self.expand_collapsed_indicator_rows(widx)
        await page.wait_for_timeout(120)
        scoped_visible_after = await self._collect_visible_indicator_locators(title_keyword, active_only=True)
        self._log(
            "[legend_expand] "
            f"scoped_visible_after={len(scoped_visible_after)} "
            f"scope_idx={self._scoped_subchart_index if self._scoped_subchart_index is not None else '-'}"
        )

    async def _scoped_legend_overflow(self) -> dict | None:
        """Return ``{"count", "hidden"}`` when the pinned pane's legend shows TV's
        ``+N`` overflow counter (``legend-collapsed-sources-counter`` without its
        ``blockHidden`` class), else None.

        TV folds legend rows that don't fit the pane height into ``+N``; the
        folded rows stay in the DOM but are ``display:none``. ``hidden`` is the
        counter's tooltip (comma-separated titles of the folded rows).
        Only checks a pinned scope — without one we can't tell which pane the
        add would land in, so we never block.
        """
        if self._scoped_subchart_index is None:
            return None
        page = self._require_page()
        try:
            res = await page.evaluate(
                """
                (scopeAttr) => {
                  const root = document.querySelector(`[${scopeAttr}='1']`);
                  if (!root) return null;
                  for (const el of root.querySelectorAll("[data-qa-id='legend-collapsed-sources-counter']")) {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    if (r.width <= 2 || r.height <= 2 || st.display === "none" || st.visibility === "hidden") continue;
                    const text = (el.textContent || "").replace(/\\s+/g, "");
                    const m = text.match(/\\d+/);
                    const tipEl = el.querySelector("[title]");
                    return {
                      count: m ? parseInt(m[0], 10) : 0,
                      hidden: (tipEl && tipEl.getAttribute("title")) || "",
                    };
                  }
                  return null;
                }
                """,
                self._scope_attr,
            )
        except Exception:
            return None
        return res if isinstance(res, dict) else None

    async def _keyword_rows_snapshot(
        self,
        *,
        title_keyword: str,
        marker_attr: str,
        mark: bool = False,
        pick_attr: str = "",
    ) -> dict:
        """Document-wide count of legend rows matching ``title_keyword``, hidden
        (``+N``-folded) rows and every pane included — unlike
        :meth:`_collect_indicator_locators`, whose scope check is geometric and
        drops rows without a bounding box.

        ``mark=True`` tags every matching row with ``marker_attr`` (pre-add
        snapshot). Otherwise counts rows lacking it; when exactly one is
        unmarked, tags it ``pick_attr='1'`` and reports whether it is visible.
        """
        page = self._require_page()
        try:
            res = await page.evaluate(
                """
                ({markerAttr, mark, pickAttr, strictFamily, tokens, normKeyword}) => {
                  const normalize = (s) => (s || "")
                    .toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
                  const raw = document.querySelectorAll(
                    "[data-name='legend-source-item'], [data-qa-id='legend-source-item'], " +
                    "[class*='sourceItem'], " +
                    "[class*='item'][class*='study']"
                  );
                  const seen = new Set();
                  const rows = [];
                  for (const el of raw) {
                    const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                      || el.closest("[class*='sourceItem']")
                      || el.closest("[class*='item'][class*='study']")
                      || el;
                    if (!row || seen.has(row)) continue;
                    seen.add(row);
                    const titleNode = row.querySelector(
                      "[data-name='legend-source-item-title'], [data-qa-id~='legend-source-title'], " +
                      "[data-name*='legend-source-item-title'], " +
                      "[class*='sourceTitle'], [class*='studyTitle']"
                    );
                    const ntitle = normalize(titleNode ? titleNode.textContent : "");
                    if (!ntitle) continue;
                    let ok;
                    if (strictFamily) {
                      ok = /\\bdaily\\b.*\\bweekly\\b.*\\bgex\\b/.test(ntitle);
                    } else if (normKeyword && ntitle.indexOf(normKeyword) >= 0) {
                      ok = true;
                    } else {
                      let cursor = 0;
                      ok = true;
                      for (const tok of tokens) {
                        const pos = ntitle.indexOf(tok, cursor);
                        if (pos < 0) { ok = false; break; }
                        cursor = pos + tok.length;
                      }
                    }
                    if (ok) rows.push(row);
                  }
                  if (mark) {
                    rows.forEach((row) => row.setAttribute(markerAttr, "1"));
                    return { total: rows.length, unmarked: 0, pickedVisible: false };
                  }
                  const unmarked = rows.filter((row) => !row.hasAttribute(markerAttr));
                  let pickedVisible = false;
                  if (unmarked.length === 1 && pickAttr) {
                    const row = unmarked[0];
                    row.setAttribute(pickAttr, "1");
                    const r = row.getBoundingClientRect();
                    const st = window.getComputedStyle(row);
                    pickedVisible = r.width > 2 && r.height > 2
                      && st.display !== "none" && st.visibility !== "hidden";
                  }
                  return { total: rows.length, unmarked: unmarked.length, pickedVisible };
                }
                """,
                {
                    "markerAttr": marker_attr,
                    "mark": mark,
                    "pickAttr": pick_attr,
                    "strictFamily": self._is_weekly_gex_keyword(title_keyword),
                    "tokens": list(self._title_keyword_tokens(title_keyword)),
                    "normKeyword": self._normalize_keyword_text(title_keyword),
                },
            )
        except Exception:
            return {"total": -1, "unmarked": -1, "pickedVisible": False}
        if not isinstance(res, dict):
            return {"total": -1, "unmarked": -1, "pickedVisible": False}
        return res

    async def _rollback_unconfirmed_add(
        self,
        *,
        title_keyword: str,
        preadd_attr: str,
        preadd_total: int,
    ) -> str:
        """Remove the indicator a failed add just created; return a short 中文 note.

        Deletes only when it is unambiguous: document-wide count rose by exactly
        one, exactly one matching row lacks the pre-add marker, and that row is
        visible. A row folded into ``+N`` has no bounding box, so the row-click
        removers can't reach it — reported for manual cleanup instead.
        """
        if preadd_total < 0:
            return "新增前計數失敗，未自動移除，請手動檢查"
        pick_attr = f"data-gex-rollback-{secrets.token_hex(4)}"
        try:
            probe = await self._keyword_rows_snapshot(
                title_keyword=title_keyword,
                marker_attr=preadd_attr,
                pick_attr=pick_attr,
            )
            total = int(probe.get("total", -1))
            unmarked = int(probe.get("unmarked", -1))
            self._log(
                f"[open_or_create] rollback probe before={preadd_total} after={total} "
                f"unmarked={unmarked} picked_visible={int(bool(probe.get('pickedVisible')))}"
            )
            if total == preadd_total and unmarked == 0:
                return "未偵測到新增的指標，不需移除"
            if total != preadd_total + 1 or unmarked != 1:
                return f"無法確定新增的是哪一個（前 {preadd_total} 後 {total}），未自動移除，請手動檢查"
            if not probe.get("pickedVisible"):
                return "新增的指標被收進清單「+N」，無法自動移除，請手動刪除"
            page = self._require_page()
            await self._remove_indicator_by_locator(
                page.locator(f"[{pick_attr}='1']").first,
                title_keyword,
            )
            await page.wait_for_timeout(250)
            after = await self._keyword_rows_snapshot(
                title_keyword=title_keyword,
                marker_attr=preadd_attr,
            )
            after_total = int(after.get("total", -1))
            self._log(f"[open_or_create] rollback remove after_total={after_total}")
            if after_total == preadd_total:
                return "已自動移除剛新增的指標"
            return f"移除後數量未恢復（前 {preadd_total} 現 {after_total}），請手動檢查"
        except Exception as exc:  # noqa: BLE001
            return f"自動移除出錯（{exc}），請手動檢查"
        finally:
            await self._clear_indicator_row_marker(pick_attr)

    async def _clear_indicator_row_marker(self, marker_attr: str) -> None:
        page = self._require_page()
        try:
            await page.evaluate(
                """
                (markerAttr) => {
                  document.querySelectorAll(`[${markerAttr}]`).forEach((el) => el.removeAttribute(markerAttr));
                }
                """,
                marker_attr,
            )
        except Exception:
            return

    async def _open_settings_for_locator(
        self,
        indicator,
        title_keyword: str,
        *,
        allow_context_menu: bool = False,
    ) -> bool:
        """Open settings from a specific matched indicator locator."""
        page = self._require_page()
        await page.bring_to_front()
        await self._close_chart_settings_if_open()
        # Guarantee no stale indicator-properties-dialog leaks across rows.
        # Without this, a previous row's still-rendered dialog can be falsely
        # accepted as "this row opened" and the same start_date is read twice.
        await self._ensure_indicator_dialog_closed()
        row_title = await self._indicator_row_title(indicator)
        if not row_title:
            self._log("[open_settings] skip-row-without-title")
            return False
        if not self._indicator_title_matches_keyword(row_title, title_keyword):
            preview = row_title if len(row_title) <= 120 else (row_title[:117] + "...")
            self._log(f"[open_settings] skip-row-title-mismatch title={preview!r}")
            return False
        is_visible = False
        try:
            is_visible = await indicator.is_visible()
        except Exception:
            is_visible = False
        if not is_visible:
            is_visible = await self._scroll_indicator_row_into_view(indicator)
        if not is_visible:
            forced = await self._force_open_indicator_settings_via_dom(indicator)
            if forced:
                await page.wait_for_timeout(220)
                if await self._is_chart_settings_dialog_open():
                    self._chart_settings_misopen_count += 1
                    self._log("[open_settings] chart-settings-opened-by-mistake; closing and retrying")
                    await page.keyboard.press("Escape")
                    await self._ensure_indicator_dialog_closed()
                    return False
                if await self._is_target_settings_dialog_open(title_keyword):
                    await self._initialize_indicator_settings_inputs()
                    return True
            self._log("[open_settings] skip-invisible-row-candidate")
            return False
        if await self._try_open_settings_via_indicator(indicator, title_keyword):
            return True
        direct_settings_clicked = await self._try_click_row_settings_control(indicator)
        if direct_settings_clicked:
            await page.wait_for_timeout(170)
            if await self._is_chart_settings_dialog_open():
                self._chart_settings_misopen_count += 1
                self._log("[open_settings] chart-settings-opened-by-mistake; closing and retrying")
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(140)
                return False
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return True
        if not allow_context_menu:
            return False
        try:
            await indicator.click(force=True, timeout=900)
        except Exception:
            pass
        try:
            await indicator.click(button="right", force=True, timeout=1200)
        except Exception:
            try:
                await indicator.evaluate(
                    """
                    (el) => {
                      const row = el.closest("[data-name='legend-source-item'], [data-qa-id='legend-source-item']")
                        || el.closest("[class*='sourceItem']")
                        || el.closest("[class*='item'][class*='study']")
                        || el;
                      if (!row) return false;
                      row.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true }));
                      return true;
                    }
                    """
                )
            except Exception:
                pass
        await page.wait_for_timeout(150)
        settings_item = page.locator(
            "#overlap-manager-root [role='menu']"
            ":has([role='menuitem']:has-text('Remove')) "
            ":has([role='menuitem']:has-text('Settings')) [role='menuitem']:has-text('Settings'), "
            "#overlap-manager-root [role='menu']"
            ":has([role='menuitem']:has-text('刪除')) "
            ":has([role='menuitem']:has-text('設定')) [role='menuitem']:has-text('設定')"
        ).first
        if await settings_item.count() == 0:
            settings_item = page.locator(
                "[role='menuitem']:has-text('Settings'), "
                "[role='menuitem']:has-text('設定'), "
                "#overlap-manager-root [class*='item']:has-text('Settings'), "
                "#overlap-manager-root [class*='item']:has-text('設定')"
            ).first
        if await settings_item.count():
            await settings_item.click()
            await page.wait_for_timeout(260)
            # Guard: TradingView sometimes opens Chart Settings (Status line tab)
            # instead of indicator properties when context target drifts.
            if await self._is_chart_settings_dialog_open():
                self._chart_settings_misopen_count += 1
                self._log("[open_settings] chart-settings-opened-by-mistake; closing and retrying")
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(140)
                return False
            if await self._is_target_settings_dialog_open(title_keyword):
                await self._initialize_indicator_settings_inputs()
                return True
        return False

    async def _is_chart_settings_dialog_open(self) -> bool:
        """Detect generic chart settings dialog (not indicator properties)."""
        page = self._require_page()
        indicator_props = page.locator("[role='dialog'][data-name='indicator-properties-dialog']")
        if await indicator_props.count():
            return False
        chart_settings = page.locator(
            "[role='dialog']:has-text('Status line'), "
            "[role='dialog']:has-text('狀態列'), "
            "[role='dialog']:has-text('Scales and lines'), "
            "[role='dialog']:has-text('刻度與線'), "
            "[role='dialog']:has-text('Canvas')"
        ).first
        return await chart_settings.count() > 0

    async def set_weekly_start_date(self, monday: date, time_str: str = "04:00") -> None:
        """Set weekly start date in indicator settings dialog."""
        page = self._require_page()
        await page.bring_to_front()
        await self._select_indicator_tab("Inputs")

        start_date = monday.strftime("%Y-%m-%d")
        weekly_section = await self._get_weekly_gex_section()
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            await self._dump_dom("indicator_properties_dialog_missing")
            raise RuntimeError("Indicator settings dialog is not open.")
        if weekly_section:
            date_input = weekly_section.locator(
                "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]/following::input[1]"
            ).first
        else:
            date_input = dialog.locator(
                "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]/following::input[1]"
            ).first
        if await date_input.count() == 0:
            date_anchor_fallback = dialog.locator(
                "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]/following::input[1]"
            ).first
            if await date_anchor_fallback.count():
                date_input = date_anchor_fallback
            else:
            # Last fallback: among all date inputs in dialog, pick the second one
            # (first is Daily Start Time date, second is Weekly Start date).
                date_fallback = page.locator(
                    "[role='dialog'][data-name='indicator-properties-dialog'] input[placeholder='YYYY-MM-DD']"
                )
                date_count = await date_fallback.count()
                if date_count >= 2:
                    date_input = date_fallback.nth(1)
                elif date_count == 1:
                    date_input = date_fallback.first
                else:
                    await self._dump_dom("start_date_input_missing")
                    raise RuntimeError("Could not find Start date input in indicator settings.")
        await self._fill_input_value(date_input, start_date)

        if time_str:
            await self._set_weekly_start_time_fast(time_str)
        # Read-back verification: retry once when UI swallows update.
        date_val, time_val = await self.read_weekly_start_datetime()
        date_ok = (date_val or "").strip() == start_date
        time_ok = not time_str or (time_val or "").strip() == time_str
        if not (date_ok and time_ok):
            if await date_input.count():
                await self._fill_input_value(date_input, start_date)
            if time_str:
                await self._set_weekly_start_time_fast(time_str)
        await page.wait_for_timeout(180)

    async def _set_weekly_start_time_fast(self, time_str: str) -> None:
        """Set weekly start time with bounded, non-blocking DOM update."""
        page = self._require_page()
        try:
            changed = await page.evaluate(
                """
                (val) => {
                  const dialog = document.querySelector("[role='dialog'][data-name='indicator-properties-dialog']");
                  if (!dialog) return false;
                  const timeInputs = Array.from(
                    dialog.querySelectorAll("input[data-qa-id='ui-lib-Input-input time-input-input']")
                  );
                  if (!timeInputs.length) return false;
                  const valueSetter = Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype,
                    "value"
                  )?.set;
                  if (!valueSetter) return false;
                  // TV variants may reorder rows; set all visible time fields
                  // to keep weekly slot from being missed.
                  for (const target of timeInputs) {
                    target.focus();
                    valueSetter.call(target, val);
                    target.dispatchEvent(new Event("input", { bubbles: true }));
                    target.dispatchEvent(new Event("change", { bubbles: true }));
                    target.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
                    target.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", bubbles: true }));
                    target.dispatchEvent(new Event("blur", { bubbles: true }));
                  }
                  return true;
                }
                """,
                time_str,
            )
            if changed:
                await page.wait_for_timeout(120)
                return
        except Exception:
            pass
        # Last fallback to previous interaction method, but keep it best-effort.
        try:
            time_inputs = page.locator(
                "[role='dialog'][data-name='indicator-properties-dialog'] "
                "input[data-qa-id='ui-lib-Input-input time-input-input']"
            )
            target = time_inputs.nth(1) if await time_inputs.count() >= 2 else time_inputs.first
            if await target.count():
                await self._fill_input_value(target, time_str)
        except Exception:
            pass

    async def fill_weekly_levels(
        self,
        codes: dict[str, str | None],
        *,
        clear_missing: bool = False,
    ) -> list[str]:
        """Fill Mon~Fri fields with available codes only.

        Returns the day names that were actually updated.
        """
        page = self._require_page()
        await page.bring_to_front()
        await self._select_indicator_tab("Inputs")

        await self._ensure_weekly_compare_checked()
        levels_section = await self._get_weekly_levels_section()
        if not levels_section:
            await self._dump_dom("weekly_levels_section_missing")
            raise RuntimeError("Could not find WEEKLY GEX LEVELS section.")

        filled: list[str] = []
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            code = codes.get(day)
            if code is None and not clear_missing:
                continue
            input_box = await self._find_weekly_day_input(levels_section, day)
            if input_box is None:
                await self._dump_dom(f"day_input_missing_{day.lower()}")
                raise RuntimeError(f"Could not find {day} input in WEEKLY GEX LEVELS.")
            target_value = code or ""
            await self._fill_input_value(input_box, target_value)
            await page.wait_for_timeout(80)
            try:
                actual = await input_box.input_value(timeout=600)
            except Exception:
                actual = None
            if (actual or "") != target_value:
                await self._fill_input_value(input_box, target_value)
                await page.wait_for_timeout(80)
            if code is not None:
                filled.append(day)
        return filled

    async def close_settings(self, save: bool = True) -> None:
        page = self._require_page()
        await page.bring_to_front()
        if save:
            await self._ensure_status_line_input_unchecked()
            if self.apply_visibility_preset:
                await self._ensure_visibility_days_weeks_months_unchecked()
            # Normalize to Inputs tab before save so subsequent checks read
            # predictable fields on the expected tab.
            await self._select_indicator_tab("Inputs")
            submit_btn = page.locator(
                "[role='dialog'][data-name='indicator-properties-dialog'] button[data-name='submit-button'], "
                "[role='dialog'][data-name='indicator-properties-dialog'] button[name='submit']"
            ).first
            if await submit_btn.count():
                await submit_btn.click()
                await self._wait_for_indicator_dialog_closed()
                return
            save_btn = page.locator(
                "[role='dialog'] button:has-text('OK'), "
                "[role='dialog'] button:has-text('Save'), "
                "[role='dialog'] button:has-text('確定'), "
                "[role='dialog'] button:has-text('儲存')"
            ).first
            if await save_btn.count():
                await save_btn.click()
                await self._wait_for_indicator_dialog_closed()
                return
        await page.keyboard.press("Escape")
        await self._wait_for_indicator_dialog_closed()

    async def _wait_for_indicator_dialog_closed(self, timeout_ms: int = 1500) -> bool:
        """Wait until indicator-properties-dialog is fully removed.

        Avoids the next ``_open_settings_for_locator`` falsely reading a stale
        previous dialog's fields (which would silently produce duplicate reads).
        """
        page = self._require_page()
        elapsed = 0
        step = 60
        while elapsed < timeout_ms:
            if not await self._is_indicator_properties_dialog_present():
                return True
            await page.wait_for_timeout(step)
            elapsed += step
        return not await self._is_indicator_properties_dialog_present()

    async def _ensure_indicator_dialog_closed(self, timeout_ms: int = 1500) -> bool:
        """Force-close any lingering indicator-properties-dialog before reuse."""
        page = self._require_page()
        if not await self._is_indicator_properties_dialog_present():
            return True
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        if await self._wait_for_indicator_dialog_closed(timeout_ms=timeout_ms):
            return True
        # Try clicking generic Cancel as last resort.
        try:
            cancel_btn = page.locator(
                "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('Cancel'), "
                "[role='dialog'][data-name='indicator-properties-dialog'] button:has-text('取消')"
            ).first
            if await cancel_btn.count():
                await cancel_btn.click()
        except Exception:
            pass
        return await self._wait_for_indicator_dialog_closed(timeout_ms=timeout_ms)

    async def _is_indicator_properties_dialog_present(self) -> bool:
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return False
        try:
            return await dialog.count() > 0
        except Exception:
            return False

    async def read_weekly_start_datetime(self) -> tuple[str | None, str | None]:
        """Read Start date (Monday) date/time from currently opened settings dialog."""
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return None, None
        date_input = dialog.locator(
            "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]/following::input[1]"
        ).first
        time_input = dialog.locator(
            "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]/following::input[2]"
        ).first
        if await time_input.count() == 0:
            time_input = dialog.locator(
                "xpath=.//*[contains(normalize-space(.), 'Start date (Monday)')]"
                "/following::input[@data-qa-id='ui-lib-Input-input time-input-input'][1]"
            ).first
        raw_date = await date_input.input_value() if await date_input.count() else None
        time_val = await time_input.input_value() if await time_input.count() else None
        normalized_date = self._normalize_start_date_text(raw_date)
        date_val = normalized_date or ((raw_date or "").strip() or None)
        return date_val, time_val

    async def read_weekly_levels(self) -> dict[str, str | None]:
        """Read Monday~Friday input values under WEEKLY GEX LEVELS."""
        page = self._require_page()
        await page.bring_to_front()
        await self._select_indicator_tab("Inputs")
        levels_section = await self._get_weekly_levels_section()
        if not levels_section:
            return {
                "Monday": None,
                "Tuesday": None,
                "Wednesday": None,
                "Thursday": None,
                "Friday": None,
            }

        out: dict[str, str | None] = {}
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            input_box = await self._find_weekly_day_input(levels_section, day)
            if input_box is None:
                out[day] = None
                continue
            try:
                val = await input_box.input_value()
            except Exception:
                val = None
            out[day] = val
        return out

    def _pick_context(self, browser: Browser) -> BrowserContext:
        if browser.contexts:
            return browser.contexts[0]
        raise RuntimeError("No browser context found from CDP connection.")

    async def _pick_or_open_page(self, context: BrowserContext) -> Page:
        for page in context.pages:
            url = page.url or ""
            if "tradingview.com/chart" in url:
                return page
        page = await context.new_page()
        await page.goto(self.chart_url)
        await page.wait_for_load_state("domcontentloaded")
        return page

    def _require_page(self) -> Page:
        if not self._page:
            raise RuntimeError("Automator is not connected. Call connect() first.")
        return self._page

    async def _dump_dom(self, label: str) -> None:
        """Best-effort debug dump for selector drift troubleshooting."""
        page = self._require_page()
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "debug"
        out_dir = self._debug_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        html_path = out_dir / f"{safe_label}.html"
        png_path = out_dir / f"{safe_label}.png"
        try:
            content = await page.content()
            html_path.write_text(content, encoding="utf-8")
        except Exception:
            pass
        try:
            await page.screenshot(path=str(png_path), full_page=True)
        except Exception:
            pass

    async def _is_indicator_dialog_open(self) -> bool:
        page = self._require_page()
        dialog = page.locator(
            "[role='dialog']:has(input), "
            "[data-name='indicators-dialog'], "
            "[class*='indicatorsDialog']"
        ).first
        return await dialog.count() > 0

    async def _get_indicator_properties_dialog(self):
        """Return indicator settings dialog locator across TV DOM variants."""
        page = self._require_page()
        dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
        if await dialog.count():
            return dialog
        fallback = page.locator(
            "[role='dialog']:has([role='tab']:has-text('Inputs')), "
            "[role='dialog']:has([role='tab']:has-text('輸入'))"
        ).last
        if await fallback.count():
            return fallback
        return None

    async def _dialog_looks_like_target_indicator(self, dialog, title_keyword: str) -> bool:
        """Check whether opened settings dialog belongs to target indicator."""
        # Prefer structural anchors that are specific to Daily & Weekly GEX.
        weekly_section = dialog.locator(
            "[data-qa-id='property-dialog-item Weekly GEX'], "
            "[data-qa-id='property-dialog-item Weekly GEX Levels']"
        )
        if await weekly_section.count():
            return True

        # Fallback to title text matching in dialog body/header.
        for text in (title_keyword, "Daily & Weekly GEX"):
            needle = (text or "").strip()
            if not needle:
                continue
            hit = dialog.locator(f":text('{_q(needle)}')").first
            if await hit.count():
                return True
        return False

    async def _is_target_settings_dialog_open(self, title_keyword: str) -> bool:
        if await self._is_chart_settings_dialog_open():
            return False
        props = await self._get_indicator_properties_dialog()
        if props is None:
            return False
        return await self._dialog_looks_like_target_indicator(props, title_keyword)

    async def _initialize_indicator_settings_inputs(self) -> None:
        """Normalize an opened indicator dialog to the Inputs tab."""
        page = self._require_page()
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return
        try:
            await self._select_indicator_tab("Inputs")
            await page.wait_for_timeout(60)
        except Exception:
            return

    async def _open_favorites_tab_if_present(self) -> None:
        page = self._require_page()
        fav_tab = page.locator(
            "[role='dialog'] [role='tab']:has-text('Favorites'), "
            "[role='dialog'] [role='tab']:has-text('我的最愛'), "
            "[role='dialog'] [role='tab']:has-text('最愛'), "
            "[role='dialog'] button:has-text('Favorites'), "
            "[role='dialog'] button:has-text('我的最愛'), "
            "[role='dialog'] button:has-text('最愛')"
        ).first
        if await fav_tab.count():
            await fav_tab.click()
            await page.wait_for_timeout(250)

    async def _collect_indicator_dialog_rows(self, limit: int = 8) -> str:
        page = self._require_page()
        rows = page.locator(
            "[role='dialog'] [role='row'], "
            "[role='dialog'] [class*='item'], "
            "[role='dialog'] [data-name*='list-item']"
        )
        count = await rows.count()
        texts: list[str] = []
        for idx in range(min(limit, count)):
            txt = (await rows.nth(idx).inner_text()).strip().replace("\n", " / ")
            if txt:
                texts.append(txt[:120])
        return "; ".join(texts) if texts else "<no rows captured>"

    async def _fill_dialog_field(self, label: str, value: str, index: int = 0) -> bool:
        """Fill input field near a label in settings dialog.

        index is used when a row has multiple inputs (e.g. date/time).
        """
        page = self._require_page()
        dialog = page.locator("[role='dialog']").last

        # Strategy A: row-ish container with the label text and descendant inputs.
        candidates = dialog.locator(
            f"div:has-text('{_q(label)}') input, "
            f"label:has-text('{_q(label)}') ~ div input, "
            f"*:has-text('{_q(label)}') input"
        )
        if await candidates.count() > index:
            target = candidates.nth(index)
            await target.scroll_into_view_if_needed()
            await target.click()
            await target.fill(value)
            await page.keyboard.press("Enter")
            return True

        # Strategy B: accessible label binding.
        labeled = dialog.get_by_label(label, exact=False)
        if await labeled.count() > index:
            target = labeled.nth(index)
            await target.scroll_into_view_if_needed()
            await target.click()
            await target.fill(value)
            await page.keyboard.press("Enter")
            return True

        return False

    async def _fill_dialog_field_by_label(self, label: str, value: str, field_index: int = 0) -> bool:
        """Fill an input/textbox that belongs to a label text in dialog."""
        page = self._require_page()
        dialog = page.locator("[role='dialog']").last

        # Look for nearby editable elements after a label anchor.
        label_xpath = self._xpath_literal(label)
        editable = dialog.locator(
            "xpath=.//*[contains(normalize-space(.), "
            f"{label_xpath})]/following::*"
            "[self::input or self::textarea or @role='textbox' or @contenteditable='true']"
        )
        if await editable.count() > field_index:
            target = editable.nth(field_index)
            await target.scroll_into_view_if_needed()
            await target.click()
            await page.keyboard.press(await self._select_all_shortcut())
            await page.keyboard.type(value, delay=0)
            await page.keyboard.press("Enter")
            return True

        # Fallback to existing generic method.
        return await self._fill_dialog_field(label, value, index=field_index)

    async def _fill_weekly_day_with_scroll(self, day: str, value: str) -> bool:
        page = self._require_page()
        dialog = page.locator("[role='dialog']").last
        # Some TradingView dialogs lazy-render lower rows; scroll and retry.
        for _ in range(7):
            if await self._fill_dialog_field_by_label(day, value, field_index=0):
                return True
            await dialog.hover()
            await page.mouse.wheel(0, 260)
            await page.wait_for_timeout(120)
        return False

    @staticmethod
    def _xpath_literal(text: str) -> str:
        if "'" not in text:
            return f"'{text}'"
        if '"' not in text:
            return f'"{text}"'
        parts = text.split("'")
        return "concat(" + ", \"'\", ".join(f"'{p}'" for p in parts) + ")"

    async def _ensure_weekly_compare_checked(self) -> None:
        page = self._require_page()
        levels_section = await self._get_weekly_levels_section()
        if not levels_section:
            return
        checkbox = levels_section.locator(
            "xpath=.//*[contains(normalize-space(.), 'Compare with Previous Day Levels')]/ancestor::label[1]//input[@type='checkbox'][1]"
        ).first
        if await checkbox.count() == 0:
            dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
            checkbox = dialog.locator(
                "xpath=.//*[contains(normalize-space(.), 'Compare with Previous Day Levels')]/ancestor::label[1]//input[@type='checkbox'][1]"
            ).first
        if await checkbox.count() == 0:
            return
        try:
            checked = await checkbox.is_checked()
        except Exception:
            checked = False
        if not checked:
            await checkbox.scroll_into_view_if_needed()
            await checkbox.click()
            try:
                checked = await checkbox.is_checked()
            except Exception:
                checked = False
            if not checked:
                # Fallback: click the label text when direct checkbox click is swallowed.
                label = page.locator(
                    "[role='dialog'][data-name='indicator-properties-dialog'] "
                    ":text('Compare with Previous Day Levels')"
                ).first
                if await label.count():
                    await label.click()
            await page.wait_for_timeout(80)

    async def _ensure_status_line_input_unchecked(self) -> None:
        page = self._require_page()
        dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
        await self._select_indicator_tab("Style")
        label = dialog.locator(
            "xpath=.//*[contains(normalize-space(.), '狀態行輸入') or "
            "contains(normalize-space(.), 'Inputs in status line') or "
            "contains(normalize-space(.), 'Status line input')]/ancestor::label[1]"
        ).first
        if await label.count() == 0:
            return

        for _ in range(3):
            checked = await self._is_label_checkbox_checked(label)
            if not checked:
                return

            await label.scroll_into_view_if_needed()
            # Try clicking the checkbox input first.
            input_box = label.locator("input[type='checkbox']").first
            if await input_box.count():
                await input_box.click()
                await page.wait_for_timeout(80)
                if not await self._is_label_checkbox_checked(label):
                    return

            # Fallback: click visual checkbox square.
            box = label.locator("[class*='box-'], [data-qa-id*='checkbox-view']").first
            if await box.count():
                await box.click()
                await page.wait_for_timeout(80)
                if not await self._is_label_checkbox_checked(label):
                    return

            # Last fallback: click entire label row text.
            await label.click()
            await page.wait_for_timeout(100)

    async def _ensure_visibility_days_weeks_months_unchecked(self) -> None:
        page = self._require_page()
        dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
        await self._select_indicator_tab("Visibility")
        # Days renders as `日` in zh-TW and `天` in zh-CN; cover both.
        for tokens in (("Days", "天", "日"), ("Weeks", "週"), ("Months", "月")):
            conditions = " or ".join(
                f"contains(normalize-space(.), {self._xpath_literal(tok)})"
                for tok in tokens
            )
            label = dialog.locator(f"xpath=.//label[.//*[{conditions}]]").first
            if await label.count() == 0:
                continue
            for _ in range(2):
                if not await self._is_label_checkbox_checked(label):
                    break
                checkbox = label.locator("input[type='checkbox']").first
                if await checkbox.count():
                    await checkbox.click()
                else:
                    await label.click()
                await page.wait_for_timeout(80)

    async def _is_label_checkbox_checked(self, label) -> bool:
        """Check checkbox state from label subtree (robust across TV UI variants)."""
        input_box = label.locator("input[type='checkbox']").first
        if await input_box.count():
            aria_checked = (await input_box.get_attribute("aria-checked")) or ""
            if aria_checked.lower() in {"true", "false"}:
                return aria_checked.lower() == "true"
            try:
                return await input_box.is_checked()
            except Exception:
                pass
        # Visual class fallback used by TradingView checkbox skin.
        checked_view = label.locator("[class*='checked-'], [data-qa-id*='checkbox-view-checked']").first
        return await checked_view.count() > 0

    async def _select_indicator_tab(self, tab_name: str) -> None:
        """Select indicator properties tab by name (i18n tolerant)."""
        page = self._require_page()
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return
        tab_map = {
            "inputs": ("Inputs", "輸入"),
            "style": ("Style", "樣式"),
            "visibility": ("Visibility", "可見性"),
        }
        keys = tab_map.get(tab_name.strip().lower(), (tab_name,))
        for key in keys:
            tab = dialog.locator(f"[role='tab']:has-text('{_q(key)}')").first
            if await tab.count():
                selected = (await tab.get_attribute("aria-selected")) == "true"
                if not selected:
                    await tab.click()
                    await page.wait_for_timeout(140)
                return

    async def _get_weekly_gex_section(self):
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return None
        section = dialog.locator(
            "xpath=.//*[@data-qa-id='property-dialog-item Weekly GEX']/ancestor::div[contains(@class,'titleWrap')][1]"
        ).first
        return section if await section.count() else None

    async def _get_weekly_levels_section(self):
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return None
        section = dialog.locator(
            "xpath=.//*[@data-qa-id='property-dialog-item Weekly GEX Levels']/ancestor::div[contains(@class,'titleWrap')][1]"
        ).first
        return section if await section.count() else None

    async def _find_weekly_day_input(self, levels_section, day: str):
        # Scroll within dialog and try multiple times because lower rows are lazy-visible.
        page = self._require_page()
        dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
        day_xpath = self._xpath_literal(day)
        for _ in range(8):
            # TV's CSS-module hash (cell-XXXX/inner-XXXX) changes every frontend
            # build — match the stable prefix only, never pin the hash.
            candidate = levels_section.locator(
                "xpath=.//following::div[contains(@class,'cell-')][.//div[contains(@class,'inner-') and normalize-space()="
                f"{day_xpath}]]"
                "[1]/following::input[@data-qa-id='ui-lib-Input-input'][1]"
            ).first
            if await candidate.count():
                return candidate
            # Generic fallback: any element whose text equals the label, then next input.
            candidate = levels_section.locator(
                "xpath=.//following::*[normalize-space()="
                f"{day_xpath}][1]/following::input[@data-qa-id='ui-lib-Input-input'][1]"
            ).first
            if await candidate.count():
                return candidate
            await dialog.hover()
            await page.mouse.wheel(0, 240)
            await page.wait_for_timeout(120)
        return None

    # ------------------------------------------------------------------
    # TO FUTURE section (Ratio/Offset for Daily + Monday~Friday)
    # ------------------------------------------------------------------
    # Mirrors the WEEKLY GEX LEVELS helpers above. The section contains 6 rows
    # (Daily + Mon~Fri), each row has two inputs labeled "<day> Ratio" and
    # "<day> Offset". Default values: Ratio=1, Offset=0.

    _TO_FUTURE_DAYS = ("Daily", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    _TO_FUTURE_KINDS = ("Ratio", "Offset")

    async def _get_to_future_section(self):
        dialog = await self._get_indicator_properties_dialog()
        if dialog is None:
            return None
        for selector in (
            "xpath=.//*[@data-qa-id='property-dialog-item TO FUTURE']"
            "/ancestor::div[contains(@class,'titleWrap')][1]",
            "xpath=.//*[@data-qa-id='property-dialog-item To Future']"
            "/ancestor::div[contains(@class,'titleWrap')][1]",
            # Case-insensitive fallback: header text equals 'TO FUTURE'
            "xpath=.//*[translate(normalize-space(.),"
            "'abcdefghijklmnopqrstuvwxyz','ABCDEFGHIJKLMNOPQRSTUVWXYZ')='TO FUTURE']"
            "/ancestor::div[contains(@class,'titleWrap')][1]",
        ):
            section = dialog.locator(selector).first
            if await section.count():
                return section
        return None

    async def _find_to_future_input(self, section, day: str, kind: str):
        """Locate the input matching ``"<day> <kind>"`` label inside TO FUTURE.

        Scrolls the dialog a few times in case lower rows are lazy-rendered.
        """
        page = self._require_page()
        dialog = page.locator("[role='dialog'][data-name='indicator-properties-dialog']").last
        label = f"{day} {kind}"
        label_xpath = self._xpath_literal(label)
        for _ in range(8):
            candidate = section.locator(
                "xpath=.//following::div[contains(@class,'cell-')]"
                "[.//div[contains(@class,'inner-') and normalize-space()="
                f"{label_xpath}]]"
                "[1]/following::input[@data-qa-id='ui-lib-Input-input'][1]"
            ).first
            if await candidate.count():
                return candidate
            # Generic fallback: any element whose text equals the label, then next input.
            candidate = section.locator(
                "xpath=.//following::*[normalize-space()="
                f"{label_xpath}][1]/following::input[1]"
            ).first
            if await candidate.count():
                return candidate
            await dialog.hover()
            await page.mouse.wheel(0, 240)
            await page.wait_for_timeout(120)
        return None

    async def read_to_future_value(self, day: str, kind: str) -> str | None:
        """Read the current ``"<day> <kind>"`` value from TO FUTURE section.

        Caller must have an open indicator-properties-dialog (Inputs tab).
        Returns the raw string (may be empty); ``None`` if input not found.
        """
        if day not in self._TO_FUTURE_DAYS or kind not in self._TO_FUTURE_KINDS:
            raise ValueError(f"invalid TO FUTURE coord: day={day}, kind={kind}")
        await self._select_indicator_tab("Inputs")
        section = await self._get_to_future_section()
        if section is None:
            return None
        input_box = await self._find_to_future_input(section, day, kind)
        if input_box is None:
            return None
        try:
            return await input_box.input_value(timeout=600)
        except Exception:
            return None

    async def fill_to_future_value(self, day: str, kind: str, value: str) -> bool:
        """Write ``value`` to the ``"<day> <kind>"`` input in TO FUTURE section.

        Returns True if the input value reads back as ``value`` after write.
        Caller is responsible for saving the dialog (close_settings(save=True)).
        """
        if day not in self._TO_FUTURE_DAYS or kind not in self._TO_FUTURE_KINDS:
            raise ValueError(f"invalid TO FUTURE coord: day={day}, kind={kind}")
        page = self._require_page()
        await page.bring_to_front()
        await self._select_indicator_tab("Inputs")
        section = await self._get_to_future_section()
        if section is None:
            await self._dump_dom("to_future_section_missing")
            raise RuntimeError("Could not find TO FUTURE section.")
        input_box = await self._find_to_future_input(section, day, kind)
        if input_box is None:
            await self._dump_dom(f"to_future_input_missing_{day.lower()}_{kind.lower()}")
            raise RuntimeError(f"Could not find {day} {kind} input in TO FUTURE.")
        await self._fill_input_value(input_box, value)
        await page.wait_for_timeout(80)
        try:
            actual = await input_box.input_value(timeout=600)
        except Exception:
            actual = None
        if (actual or "") != value:
            await self._fill_input_value(input_box, value)
            await page.wait_for_timeout(80)
            try:
                actual = await input_box.input_value(timeout=600)
            except Exception:
                actual = None
        return (actual or "") == value

    async def _fill_input_value(self, target, value: str) -> None:
        """Set input ``value`` via JS valueSetter; fall back to keystroke.

        Why:逐字 ``keyboard.type`` 在 TV Code 等長字串會肉眼可見地慢
        （N 個 keydown/keyup 事件）。改走 React-friendly 的 valueSetter
        + dispatch input/change/blur，幾乎瞬間完成；只有當 DOM 讀回
        對不上時才回退到原本的鍵盤模擬。
        """
        page = self._require_page()
        await target.scroll_into_view_if_needed()
        try:
            ok = await target.evaluate(
                """
                (el, val) => {
                  if (!(el instanceof HTMLInputElement)) return false;
                  const setter = Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype,
                    "value"
                  )?.set;
                  if (!setter) return false;
                  el.focus();
                  setter.call(el, val);
                  el.dispatchEvent(new Event("input", { bubbles: true }));
                  el.dispatchEvent(new Event("change", { bubbles: true }));
                  el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
                  el.dispatchEvent(new KeyboardEvent("keyup", { key: "Enter", bubbles: true }));
                  el.dispatchEvent(new Event("blur", { bubbles: true }));
                  return el.value === val;
                }
                """,
                value,
            )
            if ok:
                return
        except Exception:
            pass
        await target.click()
        await page.keyboard.press(await self._select_all_shortcut())
        await page.keyboard.type(value, delay=0)
        await page.keyboard.press("Enter")

    async def _try_click_open_layout_menuitem(self) -> bool:
        """In the manage-layout dropdown, click the row that opens saved layouts (Dot)."""
        page = self._require_page()
        menu_roots = (
            page.locator("[data-qa-id='popup-menu-container']"),
            page.locator("#overlap-manager-root"),
        )
        include_rx = re.compile(r"(open\s*layout|開啟版面|打开布局|開啟佈局)", re.I)
        # Avoid "Layout setup" / split-layout / save actions.
        exclude_rx = re.compile(
            r"(setup|設定|设置|split|分割|儲存|保存|rename|delete|remove|new\s+layout)",
            re.I,
        )
        for root in menu_roots:
            try:
                if await root.count() == 0:
                    continue
            except Exception:
                continue

            # Strategy A: semantic text hit first (works across role variants).
            text_candidates = root.locator(
                "text=/open\\s*layout|開啟版面|打开布局|開啟佈局/i"
            )
            try:
                tc = await text_candidates.count()
            except Exception:
                tc = 0
            for i in range(min(tc, 16)):
                node = text_candidates.nth(i)
                try:
                    raw = ((await node.inner_text(timeout=500)) or "").strip()
                except Exception:
                    raw = ""
                low_raw = raw.lower()
                if raw and exclude_rx.search(low_raw):
                    continue
                # Prefer clicking the enclosing menuitem row when available.
                row = node.locator(
                    "xpath=ancestor-or-self::*[@role='menuitem' or @role='option' or @role='button'][1]"
                ).first
                try:
                    if await row.count():
                        await row.click(timeout=1400)
                    else:
                        await node.click(timeout=1400)
                    self._log(f"[open_layout_dialog] clicked Open layout via text-candidate: {raw[:72]!r}")
                    return True
                except Exception:
                    continue

            # Strategy B: fallback scan in menu-like rows.
            rows = root.locator("[role='menuitem'], [role='option'], [role='button'], button, div")
            try:
                n = await rows.count()
            except Exception:
                n = 0
            for i in range(min(n, 48)):
                item = rows.nth(i)
                try:
                    txt = ((await item.inner_text(timeout=500)) or "").strip()
                except Exception:
                    continue
                if not txt:
                    continue
                low = txt.lower()
                if exclude_rx.search(low):
                    continue
                # Strong match: label text says Open layout and shows Dot hotkey.
                has_dot_hotkey = "dot" in low
                if not include_rx.search(low):
                    continue
                try:
                    await item.click(timeout=1400)
                    self._log(
                        f"[open_layout_dialog] clicked Open layout menuitem (dot={has_dot_hotkey}): "
                        f"{txt[:72]!r}"
                    )
                    return True
                except Exception as exc:
                    self._log(f"[open_layout_dialog] Open layout menuitem click err: {exc!r}")
        return False

    async def _open_layout_dialog_via_header_layout_dropdown(self) -> bool:
        """Header layout name / #header-toolbar-layouts → 'Open layout...' (not chart properties)."""
        page = self._require_page()
        await page.bring_to_front()
        triggers = page.locator("#header-toolbar-layouts, [data-name='header-toolbar-layouts']")
        try:
            cnt = await triggers.count()
        except Exception:
            cnt = 0
        self._log(f"[open_layout_dialog] header-layout-dropdown candidates={cnt}")
        for i in range(cnt):
            el = triggers.nth(i)
            try:
                if not await el.is_visible():
                    continue
                await el.click(timeout=1600)
            except Exception as exc:
                self._log(f"[open_layout_dialog] header-layout-dropdown click err i={i} {exc!r}")
                continue
            await page.wait_for_timeout(280)
            if await self._is_layout_dialog_open():
                self._log("[open_layout_dialog] header toolbar layouts opened dialog directly")
                return True
            if await self._try_click_open_layout_menuitem():
                await page.wait_for_timeout(360)
                if await self._is_layout_dialog_open():
                    self._log("[open_layout_dialog] opened via header dropdown → Open layout...")
                    return True
            await self._focus_chart_for_shortcuts()
            await page.wait_for_timeout(100)
        return False

    async def _open_layout_dialog(self) -> bool:
        """Open saved-layouts list, preferring Manage layouts → Open layout...

        Do NOT press Escape here -- in some flows it cancels the prior layout switch.
        """
        page = self._require_page()
        await page.bring_to_front()
        if await self._is_layout_dialog_open():
            await self._clear_layout_dialog_search(self._layout_dialog_locator())
            return True
        # Menu already open (e.g. user left manage-layout dropdown): try Open layout…
        if await self._is_any_popup_menu_open():
            if await self._try_click_open_layout_menuitem():
                if await self._wait_layout_dialog_open():
                    await self._clear_layout_dialog_search(self._layout_dialog_locator())
                    self._log("[open_layout_dialog] opened via Open layout... (pre-existing menu)")
                    return True
            self._log("[open_layout_dialog] popup already open; skip '.' shortcut typing")
            return False
        await page.wait_for_timeout(50)

        # Preferred routes: explicit menu paths (stable on macOS + Brave).
        if await self._open_layout_dialog_via_save_load_menu():
            await self._clear_layout_dialog_search(self._layout_dialog_locator())
            return True
        # Do not use header/current-layout fallbacks here. Those controls can map
        # to "Layout setup" on some TV builds and break the batch flow.
        await self._log_layout_open_candidates()
        await self._dump_dom("layout_dialog_open_failed")
        return False

    async def _clear_layout_dialog_search(self, dialog) -> None:
        """Clear Layouts dialog search (macOS uses Meta+A, others Control+A)."""
        page = self._require_page()
        for _ in range(6):
            search_input = dialog.locator(
                "input[placeholder*='Search'], input[placeholder*='search'], "
                "input[placeholder*='搜尋'], input[placeholder*='搜索'], "
                "input[type='search'], input[aria-label*='Search'], input[aria-label*='搜尋']"
            ).first
            if await search_input.count() == 0:
                await page.wait_for_timeout(120)
                continue
            try:
                await search_input.click(timeout=800)
                await page.keyboard.press(await self._select_all_shortcut())
                await page.keyboard.press("Backspace")
                await search_input.fill("")
                # DOM-level clear as final guard for event-order edge cases.
                await search_input.evaluate(
                    """
                    (el) => {
                      el.value = "";
                      el.dispatchEvent(new Event("input", { bubbles: true }));
                      el.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                    """
                )
                await page.wait_for_timeout(220)
            except Exception:
                pass
            return

    async def _primary_modifier(self) -> str:
        """Return platform-appropriate primary modifier (Meta on macOS, Control elsewhere).

        Cached after first call. TradingView and Chromium dispatch shortcuts like
        Save/Select-All against Cmd on macOS, so sending literal `Control+S` there
        is silently dropped — see https://playwright.dev/docs/api/class-keyboard.
        """
        if self._primary_modifier_cache is not None:
            return self._primary_modifier_cache
        page = self._require_page()
        try:
            platform = str(await page.evaluate("() => navigator.platform || ''")).lower()
        except Exception:
            platform = ""
        self._primary_modifier_cache = "Meta" if "mac" in platform else "Control"
        return self._primary_modifier_cache

    async def _select_all_shortcut(self) -> str:
        """Return platform-appropriate Select-All shortcut."""
        return f"{await self._primary_modifier()}+A"

    async def _focus_chart_for_shortcuts(self) -> None:
        """Best-effort focus transfer back to chart so '.' shortcut works."""
        page = self._require_page()
        selectors = (
            "[data-name='legend-source-item'], [data-qa-id='legend-source-item']",
            "[data-name='pane']",
            "[data-name='chart-widget']",
            ".chart-widget",
            "canvas",
        )
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.count() == 0:
                    continue
                await loc.click(timeout=900)
                await page.wait_for_timeout(80)
                return
            except Exception:
                continue

    async def _is_any_popup_menu_open(self) -> bool:
        """Detect any TradingView popup menu currently visible."""
        page = self._require_page()
        popup = page.locator(
            "[data-qa-id='popup-menu-container'] [role='menu'], "
            "#overlap-manager-root [role='menu']"
        ).first
        try:
            return await popup.count() > 0
        except Exception:
            return False

    async def _open_layout_dialog_via_current_layout_menu(self) -> bool:
        page = self._require_page()
        current_btn = page.locator(
            "button[aria-label*='當前版面'], button[aria-label*='当前版面'], "
            "button[data-tooltip*='當前版面'], button[data-tooltip*='当前版面'], "
            "button[aria-label*='Current layout'], button[aria-label*='Current Layout'], "
            "button[data-tooltip*='Current layout'], button[data-tooltip*='Current Layout']"
        ).first
        if await current_btn.count() == 0:
            return False
        try:
            await current_btn.click(timeout=1200)
            await page.wait_for_timeout(220)
        except Exception:
            return False

        if await self._try_click_open_layout_menuitem():
            await page.wait_for_timeout(300)
            if await self._is_layout_dialog_open():
                self._log("[open_layout_dialog] via-current-layout-btn → Open layout...")
                return True
        return False

    async def _open_layout_dialog_via_save_load_menu(self) -> bool:
        page = self._require_page()
        trigger_clicked = False
        primary = page.locator("[data-name='save-load-menu'], button[data-name='save-load-menu']")
        try:
            p_count = await primary.count()
        except Exception:
            p_count = 0
        self._log(f"[open_layout_dialog] via-save-load-menu candidates={p_count}")
        for i in range(p_count):
            t = primary.nth(i)
            try:
                if not await t.is_visible():
                    self._log(f"[open_layout_dialog] via-save-load-menu idx={i} visible=False")
                    continue
                await t.click(timeout=1200)
                self._log(f"[open_layout_dialog] via-save-load-menu idx={i} click=ok")
                trigger_clicked = True
                break
            except Exception as exc:
                self._log(f"[open_layout_dialog] via-save-load-menu idx={i} click=err {exc!r}")
                continue
        if not trigger_clicked:
            # DOM-level fallback for hidden/overlay quirks.
            try:
                clicked = await page.evaluate(
                    """
                    () => {
                      const nodes = Array.from(document.querySelectorAll("[data-name='save-load-menu']"));
                      const vis = nodes.find((el) => {
                        const r = el.getBoundingClientRect();
                        const st = window.getComputedStyle(el);
                        return r.width > 2 && r.height > 2 && st.display !== "none" && st.visibility !== "hidden";
                      });
                      if (!vis) return false;
                      vis.click();
                      return true;
                    }
                    """
                )
                trigger_clicked = bool(clicked)
                self._log(f"[open_layout_dialog] via-save-load-menu dom-click={trigger_clicked}")
            except Exception:
                trigger_clicked = False
                self._log("[open_layout_dialog] via-save-load-menu dom-click=err")
        if not trigger_clicked:
            return False
        await page.wait_for_timeout(240)

        if await self._is_layout_dialog_open():
            self._log("[open_layout_dialog] via-save-load-menu direct-open")
            return True

        # Only click the explicit "Open layout..." row to avoid mis-clicking "Layout setup".
        clicked = await self._try_click_open_layout_menuitem()
        if not clicked:
            # On a sluggish page the dropdown itself can render late.
            await page.wait_for_timeout(700)
            clicked = await self._try_click_open_layout_menuitem()
        if clicked and await self._wait_layout_dialog_open():
            self._log("[open_layout_dialog] via-save-load-menu → Open layout...")
            return True
        return False

    async def _log_layout_open_candidates(self) -> None:
        """Log top candidate controls when layout dialog cannot be opened."""
        page = self._require_page()
        try:
            candidates = await page.evaluate(
                """
                () => {
                  const nodes = Array.from(document.querySelectorAll("button, [role='button'], [role='menuitem']"));
                  const out = [];
                  for (const el of nodes) {
                    const txt = (el.textContent || "").replace(/\\s+/g, " ").trim();
                    const aria = (el.getAttribute("aria-label") || "").trim();
                    const title = (el.getAttribute("title") || "").trim();
                    const dn = (el.getAttribute("data-name") || "").trim();
                    const dt = (el.getAttribute("data-tooltip") || "").trim();
                    const all = `${txt} ${aria} ${title} ${dn} ${dt}`.toLowerCase();
                    if (!/(layout|版面|佈局|當前版面|当前版面|open|載入|開啟)/.test(all)) continue;
                    out.push({ txt, aria, title, data_name: dn, data_tooltip: dt });
                    if (out.length >= 20) break;
                  }
                  return out;
                }
                """
            )
        except Exception:
            candidates = []
        if not candidates:
            self._log("[open_layout_dialog] candidates: none")
            return
        for idx, c in enumerate(candidates, start=1):
            self._log(
                "[open_layout_dialog] candidate "
                f"{idx}: txt='{(c.get('txt') or '')[:40]}' "
                f"aria='{(c.get('aria') or '')[:50]}' "
                f"title='{(c.get('title') or '')[:30]}' "
                f"data-name='{(c.get('data_name') or '')[:40]}' "
                f"data-tooltip='{(c.get('data_tooltip') or '')[:40]}'"
            )

    def _layout_dialog_locator(self):
        page = self._require_page()
        # Stable data-name hooks come first; the dialog title text on zh-TW is
        # literally「版面」(no「配置」suffix), so :has-text('版面配置') misses.
        return page.locator(
            "[role='dialog'][data-name='load-layout-dialog'], "
            "[role='dialog'][data-dialog-name*='版面'], "
            "[role='dialog'][data-dialog-name*='佈局'], "
            "[role='dialog'][data-dialog-name*='Layout'], "
            "[role='dialog']:has-text('Layouts'), "
            "[role='dialog']:has-text('LAYOUT NAME'), "
            "[role='dialog']:has-text('版面配置'), "
            "[role='dialog']:has-text('佈局配置'), "
            "[role='dialog'][aria-label*='Layouts'], "
            "[role='dialog'][aria-label*='版面'], "
            "[role='dialog'][aria-label*='佈局'], "
            # Some TV builds render the layouts UI as popup menu instead of dialog.
            "[data-qa-id='popup-menu-container'] [role='menu'][data-name='layouts-list'], "
            "#overlap-manager-root [role='menu'][data-name='layouts-list']"
        ).first

    async def _is_layout_dialog_open(self) -> bool:
        dialog = self._layout_dialog_locator()
        return await dialog.count() > 0

    async def _wait_layout_dialog_open(self, timeout_ms: int = 3000) -> bool:
        """Poll for the Layouts dialog instead of a one-shot check.

        Right after preflight dismisses a blocking overlay the page is still
        re-establishing its connection, so the dialog can render well past a
        fixed 240–300ms wait (2026-07-23: the one-shot check said closed while
        the failure screenshot showed the dialog fully open).
        """
        page = self._require_page()
        waited = 0
        while True:
            if await self._is_layout_dialog_open():
                return True
            if waited >= timeout_ms:
                return False
            await page.wait_for_timeout(250)
            waited += 250

    async def _read_current_layout_name(self) -> str | None:
        """Best-effort read current layout name from header toolbar control.

        TV's save/load button wraps the layout name in
        ``<div class="js-button-text ..."><div class="textWrap-..."><span>NAME</span>
        <span class="stateTitle-... hidden-...">Save</span></div></div>``.
        The hash-suffixed class names shift between releases, so the JS path
        scopes by container selectors first then falls back to the stable
        ``js-button-text`` JS-hook class, skipping any state-indicator span.
        """
        page = self._require_page()
        try:
            raw = await page.evaluate(
                """
                () => {
                  const stateRe = /stateTitle|hidden/i;
                  const pickText = (container) => {
                    if (!container) return null;
                    const wrapper = container.querySelector('[class*="js-button-text"]')
                      || container;
                    const spans = wrapper.querySelectorAll('span');
                    for (const sp of spans) {
                      const cls = (sp.className && sp.className.toString) ? sp.className.toString() : '';
                      if (stateRe.test(cls)) continue;
                      const t = (sp.innerText || sp.textContent || '').trim();
                      if (t) return t;
                    }
                    return null;
                  };
                  const containerSelectors = [
                    "[data-name='header-toolbar-save-load']",
                    "#header-toolbar-save-load",
                    "[data-name='header-toolbar-layouts']",
                    "#header-toolbar-layouts",
                    "button[aria-label*='Layout']",
                    "button[aria-label*='Save']",
                    "button[aria-label*='版面']",
                    "button[aria-label*='佈局']",
                  ];
                  for (const sel of containerSelectors) {
                    const found = pickText(document.querySelector(sel));
                    if (found) return found;
                  }
                  const wrappers = document.querySelectorAll('[class*="js-button-text"]');
                  for (const w of wrappers) {
                    const found = pickText(w);
                    if (found) return found;
                  }
                  return null;
                }
                """
            )
        except Exception:
            raw = None
        cleaned = self._clean_layout_name_text(raw)
        if cleaned:
            return cleaned
        # Fallback: original locator-based read for environments where
        # page.evaluate is blocked or the JS hook class is absent.
        selectors = [
            "[data-name='header-toolbar-save-load']",
            "[data-name='header-toolbar-layouts']",
            "#header-toolbar-layouts",
            "button[aria-label*='Layout setup']",
            "button[aria-label*='Layout']",
            "button[aria-label*='版面']",
            "button[aria-label*='佈局']",
        ]
        for sel in selectors:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            try:
                text = (await loc.inner_text()).strip()
            except Exception:
                text = ""
            cleaned = self._clean_layout_name_text(text)
            if cleaned:
                return cleaned
            try:
                aria = (await loc.get_attribute("aria-label") or "").strip()
            except Exception:
                aria = ""
            cleaned_aria = self._clean_layout_name_text(aria)
            if cleaned_aria:
                return cleaned_aria
        try:
            await self._dump_dom("layout_name_read_failed")
        except Exception:
            pass
        self._log("[layout_name] read failed — all selectors empty")
        return None

    @staticmethod
    def _clean_layout_name_text(raw: str | None) -> str | None:
        if not raw:
            return None
        text = " ".join(raw.replace("\n", " ").split()).strip()
        if not text:
            return None
        upper = text.upper()
        generic = {
            "LAYOUT",
            "LAYOUTS",
            "LAYOUT SETUP",
            "版面",
            "版面設定",
            "佈局",
            "佈局設定",
        }
        if upper in generic:
            return None
        parts = [p.strip() for p in re.split(r"[|/]", text) if p.strip()]
        if parts:
            tail = parts[-1]
            if tail and tail.upper() not in generic:
                return tail
        return text

    async def get_current_layout_name(self) -> str | None:
        """Public helper for runtime guard in batch/preview loops."""
        return await self._read_current_layout_name()

    async def get_runtime_snapshot(self) -> dict[str, str | int | None]:
        """Collect lightweight runtime debug info for logs."""
        page = self._require_page()
        return {
            "layout_name": await self._read_current_layout_name(),
            "symbol": await self.get_symbol_search_value(),
            "visible_widgets": await self._count_visible_chart_widgets(),
            "url": page.url,
        }

    async def _count_visible_chart_widgets(self) -> int:
        page = self._require_page()
        return int(
            await page.evaluate(
                """
                () => {
                  const nodes = Array.from(
                    document.querySelectorAll("[data-name='chart-widget'], [class*='chart-widget']")
                  );
                  return nodes.filter((el) => {
                    const r = el.getBoundingClientRect();
                    const st = window.getComputedStyle(el);
                    return r.width > 20 && r.height > 20 && st.display !== "none" && st.visibility !== "hidden";
                  }).length;
                }
                """
            )
        )

    @staticmethod
    def _layout_rows_locator(dialog):
        # Keep this strict to avoid matching the dialog itself, header
        # elements or unrelated toolbar buttons via [data-name*='layout'].
        # zh-TW build exposes each row as `[data-name='load-chart-dialog-item']`
        # with `role='row'` and an `href` attribute on the row itself.
        return dialog.locator(
            "[data-name='load-chart-dialog-item'], "
            "[data-role='list-item'], "
            "[role='listbox'] [role='option'], "
            "[role='option'], "
            "[role='list'] [role='listitem'], "
            "[role='row']:has([data-name='list-item-title']), "
            "[data-name*='layout-item']"
        )

    async def _ensure_layouts_all_tab(self, dialog) -> None:
        """Best-effort switch Layouts dialog to 'All layouts' tab."""
        page = self._require_page()
        tab_labels = (
            "All layouts",
            "All Layouts",
            "All",
            "全部",
            "所有",
            "所有版面",
            "全部版面",
        )
        for label in tab_labels:
            tab = dialog.locator(f"[role='tab']:has-text('{_q(label)}')").first
            if await tab.count() == 0:
                continue
            try:
                selected = (await tab.get_attribute("aria-selected")) == "true"
            except Exception:
                selected = False
            if selected:
                return
            try:
                await tab.click(timeout=1200)
                await page.wait_for_timeout(220)
                return
            except Exception:
                continue


