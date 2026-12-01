"""版面名稱模式標記（[future]／[equity]／[index]）→ 每格子圖模式的路由測試。

2026-12-01 FDBJmrgA：版面加了第 5 格 ZN1!，名稱只有 4 個 [future] → 第 5 格掉回預設
equity、ZN1! 對到 IEF、DB 沒資料 → 三週【略過｜資料庫】沒貼也沒報錯。現在：
標記全部相同＝套全部子圖；標記不全相同且這格超出標記數＝照舊沿用預設 equity
（Dn5Z0RCM #2 NQ1! 靠這條貼 QQQ），但版面層級印【警告｜模式數不符】。
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gex_suite.modules.tradingview.widget import TradingViewPage as P  # noqa: E402

FDBJ = "ZB1! [future]+ZN1![future]+ZF1![future]+ZT1![future]"
FANOUT = "ES1! [equity] + ES1! [index] + ES1! [future]"


class MarkerParseTests(unittest.TestCase):
    def test_order_and_aliases(self) -> None:
        self.assertEqual(P._parse_layout_marker_sequence(FANOUT), ["equity", "index", "futures"])
        self.assertEqual(P._parse_layout_marker_sequence("A [ETF] + B [ix] + C [Fut]"),
                         ["equity", "index", "futures"])

    def test_futures_and_future_not_double_counted(self) -> None:
        self.assertEqual(P._parse_layout_marker_sequence("X [futures] + Y [future]"),
                         ["futures", "futures"])

    def test_no_marker(self) -> None:
        self.assertEqual(P._parse_layout_marker_sequence("Cybersecurity"), [])
        self.assertEqual(P._parse_layout_marker_sequence(None), [])


class ResolveModeTests(unittest.TestCase):
    def test_no_marker_uses_default(self) -> None:
        self.assertEqual(P._resolve_layout_mode_for_subchart("Cybersecurity", 3), "equity")

    def test_single_marker_applies_to_all(self) -> None:
        for i in range(6):
            self.assertEqual(P._resolve_layout_mode_for_subchart("美債 [future]", i), "futures")

    def test_uniform_markers_extend_past_count(self) -> None:
        # FDBJmrgA：4 個 [future]、5 格 → 第 5 格（#4）也是 futures，不再掉回 equity
        for i in range(5):
            self.assertEqual(P._resolve_layout_mode_for_subchart(FDBJ, i), "futures", i)

    def test_positional_markers(self) -> None:
        self.assertEqual(P._resolve_layout_mode_for_subchart(FANOUT, 0), "equity")
        self.assertEqual(P._resolve_layout_mode_for_subchart(FANOUT, 1), "index")
        self.assertEqual(P._resolve_layout_mode_for_subchart(FANOUT, 2), "futures")

    def test_positional_past_count_keeps_default(self) -> None:
        # Dn5Z0RCM「ES1! [future]+ NQ1![equity] + VIX」實際 #0 ES1!、#1 VIX、#2 NQ1!：
        # #2 沒標記 → equity → NQ1!→QQQ（＋TO FUTURE Ratio），不能改成失敗
        dn5 = "ES1! [future]+ NQ1![equity] + VIX"
        self.assertEqual(P._resolve_layout_mode_for_subchart(dn5, 2), "equity")
        self.assertEqual(P._resolve_layout_mode_for_subchart(FANOUT, 7), "equity")


class MarkerCountNoteTests(unittest.TestCase):
    def test_uniform_mismatch_is_notice(self) -> None:
        note = P._layout_marker_count_note(FDBJ, 5)
        self.assertIsNotNone(note)
        self.assertTrue(note.startswith("【注意｜模式數不符】"), note)
        self.assertIn("4 個模式標記、實際 5 格", note)
        self.assertIn("沿用 futures", note)

    def test_positional_too_few_is_warning_listing_cells(self) -> None:
        note = P._layout_marker_count_note(FANOUT, 5)
        self.assertTrue(note.startswith("【警告｜模式數不符】"), note)
        self.assertIn("#3、#4", note)
        self.assertIn("沿用預設 equity", note)

    def test_positional_too_many_is_notice(self) -> None:
        note = P._layout_marker_count_note(FANOUT, 2)
        self.assertTrue(note.startswith("【注意｜模式數不符】"), note)
        self.assertIn("用不到", note)

    def test_no_note_when_fine(self) -> None:
        self.assertIsNone(P._layout_marker_count_note(FANOUT, 3))
        self.assertIsNone(P._layout_marker_count_note("美債 [future]", 5))
        self.assertIsNone(P._layout_marker_count_note("Cybersecurity", 5))
        self.assertIsNone(P._layout_marker_count_note(FDBJ, 0))


if __name__ == "__main__":
    unittest.main()
