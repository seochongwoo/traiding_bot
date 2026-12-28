from datetime import datetime, timezone, timedelta
import unittest
import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from strategy import (
    is_session_time, is_pending_fill_window, has_today_trading_bar, evaluate_entry, compute_tp_sl,
    gap_check, resolve_exit, in_cooldown, compute_portfolio_state,
    compute_order_qty, compute_realized_pnl, KST
)
from dedup import tokenize, jaccard, find_duplicate


class TestStrategyLogic(unittest.TestCase):

    def test_session_and_pending_fill_window(self):
        # 2026-10-15는 목요일(평일)
        t_open = datetime(2026, 10, 15, 9, 15, tzinfo=KST)
        self.assertTrue(is_session_time(t_open))
        self.assertTrue(is_pending_fill_window(t_open))

        # 오전 10:25는 GitHub Actions 큐 지연 대응 범위(09:00~11:30) 내이므로 체결 허용
        t_delayed_morning = datetime(2026, 10, 15, 10, 25, tzinfo=KST)
        self.assertTrue(is_session_time(t_delayed_morning))
        self.assertTrue(is_pending_fill_window(t_delayed_morning))

        # 오전 11:30 이후는 정규장이지만 대기주문 체결 허용 시간(09:00~11:30) 경과
        t_after_deadline = datetime(2026, 10, 15, 11, 45, tzinfo=KST)
        self.assertTrue(is_session_time(t_after_deadline))
        self.assertFalse(is_pending_fill_window(t_after_deadline))

        t_close_after = datetime(2026, 10, 15, 15, 30, tzinfo=KST)
        self.assertFalse(is_session_time(t_close_after))

        # 2026-10-17은 토요일(주말)
        t_weekend = datetime(2026, 10, 17, 9, 30, tzinfo=KST)
        self.assertFalse(is_session_time(t_weekend))
        self.assertFalse(is_pending_fill_window(t_weekend))

    def test_filter_deadlock_resolved(self):
        track, reasons = evaluate_entry(
            score=7,
            article_type="catalyst",
            rsi=60.0,
            disparity=108.0,
            macd_dead_cross=False,
            market_ok=True
        )
        self.assertEqual(track, "A")
        self.assertEqual(reasons, [])

    def test_contrarian_track_b_requires_strong_score_and_bullish_candle(self):
        # 1) 정규장(is_session=True): 과매도(RSI=28) + 강한 호재(score=6) + 당일 양봉 반등(현재가 > 시초가) -> 트랙 B 승인
        track, reasons = evaluate_entry(
            score=6,
            article_type="catalyst",
            rsi=28.0,
            disparity=92.0,
            macd_dead_cross=True,
            market_ok=False,
            current_price=300000,
            open_price=295000,
            is_session=True,
        )
        self.assertEqual(track, "B")
        self.assertEqual(reasons, [])

        # 2) 정규장(is_session=True): 과매도지만 음봉 하락 중(현재가 <= 시초가)이면 떨어지는 칼날 방지를 위해 차단
        track_bear, reasons_bear = evaluate_entry(
            score=6,
            article_type="catalyst",
            rsi=28.0,
            disparity=92.0,
            macd_dead_cross=True,
            market_ok=False,
            current_price=292000,
            open_price=295000,
            is_session=True,
        )
        self.assertIsNone(track_bear)
        self.assertTrue(any("음봉" in r for r in reasons_bear))

        # 3) 장외 시간(is_session=False): 직전 거래일이 음봉이었더라도 '진입대기' 등록을 위해 트랙 B 승인 (익일 아침 Phase 0에서 양봉 확인)
        track_offhours, reasons_offhours = evaluate_entry(
            score=6,
            article_type="catalyst",
            rsi=34.4,
            disparity=88.5,
            macd_dead_cross=True,
            market_ok=False,
            current_price=183100,
            open_price=188100,
            is_session=False,
        )
        self.assertEqual(track_offhours, "B")
        self.assertEqual(reasons_offhours, [])

        # 4) 약한 호재(score=4)는 트랙 B 진입 차단
        track_weak, _ = evaluate_entry(
            score=4,
            article_type="catalyst",
            rsi=28.0,
            disparity=92.0,
            macd_dead_cross=True,
            market_ok=False,
            current_price=300000,
            open_price=295000
        )
        self.assertIsNone(track_weak)

    def test_market_recap_rejection(self):
        track, reasons = evaluate_entry(
            score=8,
            article_type="market_recap",
            rsi=45.0,
            disparity=100.0,
            macd_dead_cross=False,
            market_ok=True
        )
        self.assertIsNone(track)
        self.assertIn("시황/무관 기사", reasons)

    def test_gap_check_both_directions_and_fill_price(self):
        # 갭상승 +2%: 허용
        gap, can_enter = gap_check(100000, 102000, fill_price=102500)
        self.assertAlmostEqual(gap, 2.0)
        self.assertTrue(can_enter)

        # 시초가는 +0.5%였으나 실제 체결가가 +7.8% 급등한 경우: 차단
        gap, can_enter = gap_check(295500, 297000, fill_price=318500)
        self.assertFalse(can_enter)

        # 시초가 갭하락 -2.4% (마이너스 갭 한도 -1.0% 이탈): 차단
        gap_down, can_enter_down = gap_check(100000, 97600)
        self.assertAlmostEqual(gap_down, -2.4)
        self.assertFalse(can_enter_down)

        # 갭상승 +4%: 차단
        gap_up, can_enter_up = gap_check(100000, 104000)
        self.assertAlmostEqual(gap_up, 4.0)
        self.assertFalse(can_enter_up)

    def test_tp_sl_cap(self):
        # 변동성 급증 시 목표가 +4.0%, 손절가 -2.5% 상한 제한
        target, stop = compute_tp_sl(100000, 10000)
        self.assertEqual(target, 104000) # +4.0%
        self.assertEqual(stop, 97500)    # -2.5%

        # 변동성 축소 시 목표가 +3.0%, 손절가 -1.88%(반올림) 하한 유지
        target_min, stop_min = compute_tp_sl(100000, 1000)
        self.assertEqual(target_min, 103000) # +3.0%
        self.assertEqual(stop_min, 98125)    # -1.875%

    def test_resolve_exit_breakeven_ratchet_at_2pct(self):
        buy = 100000
        target = 104000
        stop = 97500

        # Bar 1: +2.1% 상승 기록 -> 브레이크이븐 트리거 (+2.0% 달성) -> 손절가가 100,300원으로 상향
        bars = [
            (100000, 102100, 99500, 101800),
            (101800, 101900, 100100, 100200) # Bar 2에서 100,100원까지 하락하면 100,300원에 '본절' 청산 발동
        ]
        res = resolve_exit(buy, target, stop, 100000, bars)
        self.assertEqual(res["reason"], "본절")
        self.assertEqual(res["exit_price"], 100300)

    def test_dedup_jaccard(self):
        title1 = "현대차, 브라질 수소 생태계 구축 박차"
        title2 = "현대차그룹 브라질서 수소 생태계 조성 추진"
        recent = [title1]
        dup, sim = find_duplicate(title2, recent, keyword="현대차", threshold=0.4)
        self.assertIsNotNone(dup)
        self.assertGreaterEqual(sim, 0.4)

    def test_cooldown(self):
        now = datetime(2026, 10, 15, 12, 0, tzinfo=KST)
        positions = [
            {
                "symbol": "005930.KS",
                "status": "청산완료",
                "close_date": "2026-10-15 09:30:00"
            }
        ]
        self.assertTrue(in_cooldown(positions, "005930.KS", now))
        self.assertFalse(in_cooldown(positions, "000660.KS", now))

    def test_virtual_portfolio_sizing_and_balance(self):
        # 1) 초기 상태 (구버전 qty=0 레거시 행은 잔고에 영향을 주지 않아야 함)
        positions = [
            {"symbol": "005930.KS", "status": "청산완료", "buy_price": 219750, "close_price": 213158, "qty": 0},
        ]
        pf = compute_portfolio_state(positions, initial_capital=20_000_000)
        self.assertEqual(pf["available_cash"], 20_000_000)
        self.assertEqual(pf["total_equity"], 20_000_000)
        self.assertEqual(pf["active_slots"], 0)

        # 2) 삼성전자(220,000원) 매수 수량 산출 -> 4,000,000 // 220,000 = 18주 (3,960,000원)
        qty, inv = compute_order_qty(220_000, pf["available_cash"], pf["active_slots"])
        self.assertEqual(qty, 18)
        self.assertEqual(inv, 3_960_000)

        # 3) 보유중 1건 + 청산완료 1건(+120,000원 수익) + 장외 진입대기 1건 반영 확인
        positions.append({
            "symbol": "005930.KS",
            "status": "보유중",
            "buy_price": 220_000,
            "qty": 18,
            "invest_amount": 3_960_000,
        })
        pnl = compute_realized_pnl(300_000, 310_000, 12)  # +120,000원
        self.assertEqual(pnl, 120_000)
        positions.append({
            "symbol": "005380.KS",
            "status": "청산완료",
            "buy_price": 300_000,
            "close_price": 310_000,
            "qty": 12,
            "pnl_krw": pnl,
        })
        positions.append({
            "symbol": "000660.KS",
            "status": "진입대기",
            "signal_price": 1_000_000,
        })

        pf2 = compute_portfolio_state(positions, initial_capital=20_000_000)
        self.assertEqual(pf2["realized_pnl"], 120_000)
        self.assertEqual(pf2["total_equity"], 20_120_000)
        self.assertEqual(pf2["invested_amount"], 3_960_000)
        self.assertEqual(pf2["available_cash"], 16_160_000)
        self.assertEqual(pf2["unreserved_cash"], 12_160_000)
        self.assertEqual(pf2["active_slots"], 1)
        self.assertEqual(pf2["pending_slots"], 1)
        self.assertEqual(pf2["reserved_slots"], 2)

        # 4) 5슬롯 모두 찬 경우 추가 진입 불가 (qty=0)
        qty_full, _ = compute_order_qty(200_000, 5_000_000, active_slots=5)
        self.assertEqual(qty_full, 0)

    def test_shadow_strategy_variants(self):
        # 1) MOM6: 양지수 상승장 + Score=6 -> BASE(>=7)는 차단, MOM6(>=6)는 트랙 A 승인
        t_base, _ = evaluate_entry(
            score=6, article_type="catalyst", rsi=45.0, disparity=99.0,
            macd_dead_cross=False, market_ok=True
        )
        t_mom6, r_mom6 = evaluate_entry(
            score=6, article_type="catalyst", rsi=45.0, disparity=99.0,
            macd_dead_cross=False, market_ok=True, momentum_score_min=6
        )
        self.assertIsNone(t_base)
        self.assertEqual(t_mom6, "A")
        self.assertEqual(r_mom6, [])

        # 2) MOM6_NO_B: 과매도 하락장 + Score=6 -> use_track_b=True는 B 승인, use_track_b=False는 차단
        t_with_b, _ = evaluate_entry(
            score=6, article_type="catalyst", rsi=30.0, disparity=90.0,
            macd_dead_cross=True, market_ok=False, current_price=200000, open_price=195000,
            momentum_score_min=6, use_track_b=True
        )
        t_no_b, _ = evaluate_entry(
            score=6, article_type="catalyst", rsi=30.0, disparity=90.0,
            macd_dead_cross=True, market_ok=False, current_price=200000, open_price=195000,
            momentum_score_min=6, use_track_b=False
        )
        self.assertEqual(t_with_b, "B")
        self.assertIsNone(t_no_b)

        # 3) MOM6_RSI55: 양지수 상승장 + Score=6 + RSI=58 -> MOM6_NO_B는 승인, MOM6_RSI55(<=55)는 차단
        t_rsi65, _ = evaluate_entry(
            score=6, article_type="catalyst", rsi=58.0, disparity=105.0,
            macd_dead_cross=False, market_ok=True,
            momentum_score_min=6, use_track_b=False, momentum_rsi_max=65
        )
        t_rsi55, _ = evaluate_entry(
            score=6, article_type="catalyst", rsi=58.0, disparity=105.0,
            macd_dead_cross=False, market_ok=True,
            momentum_score_min=6, use_track_b=False, momentum_rsi_max=55
        )
        self.assertEqual(t_rsi65, "A")
        self.assertIsNone(t_rsi55)

    def test_holiday_guard_has_today_trading_bar(self):
        # 2026-12-25(크리스마스 휴장일)에 마지막 거래 봉이 2026-12-24이면 False
        xmas = datetime(2026, 12, 25, 12, 1, tzinfo=KST)
        prev_bar = datetime(2026, 12, 24, 15, 30, tzinfo=KST)
        self.assertFalse(has_today_trading_bar(prev_bar, xmas))
        self.assertFalse(has_today_trading_bar(None, xmas))

        # 2026-12-28(정상 거래일)에 당일 봉이 있으면 True
        mon = datetime(2026, 12, 28, 10, 5, tzinfo=KST)
        today_bar = datetime(2026, 12, 28, 10, 4, tzinfo=KST)
        self.assertTrue(has_today_trading_bar(today_bar, mon))


if __name__ == "__main__":
    unittest.main()
