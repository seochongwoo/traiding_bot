"""시세 지연, 휴장일 판정, Gemini 멈춤에 대한 회귀 테스트. 네트워크와 시트에 접속하지 않습니다."""
from datetime import date, datetime, timedelta
from unittest import mock
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import analyzer
import config
import main
import market_calendar
from market_calendar import get_krx_day, in_entry_session, is_unlisted_closure
from strategy import (
    HOLDING, KST, ORDERED, PENDING, bars_to_check, build_bars, compute_portfolio_state, find_fill_bar, in_cooldown,
)

BIO = "삼성바이오로직스"
DELAY = timedelta(minutes=20)

# 2026-12-30 삼성바이오로직스 실제 5분봉 (시작, 시가, 고가, 저가, 종가) / 단위: 천원
BIO_BARS = """
09:00 1481 1505 1480 1494|09:05 1494 1505 1493 1501|09:10 1501 1502 1495 1499|09:15 1498 1508 1495 1507
09:20 1508 1514 1507 1514|09:25 1514 1514 1508 1508|09:30 1509 1519 1509 1514|09:35 1514 1525 1512 1523
09:40 1523.5 1531 1523 1526|09:45 1526 1532 1525 1532|09:50 1532 1533 1520 1526|09:55 1526 1527 1521 1526.5
10:00 1527 1533 1525 1530|10:05 1530 1530 1527 1530|10:10 1530 1530 1526 1528|10:15 1528 1529 1524.5 1529
10:20 1529 1530 1528 1529|10:25 1529 1530 1528 1530|10:30 1530 1532 1529 1532|10:35 1532 1534 1531 1533
10:40 1533 1534 1527 1528|10:45 1528 1534 1527.5 1533|10:50 1533 1535 1532 1535|10:55 1535 1538 1534 1538
11:00 1537.5 1539 1537 1539|11:05 1539 1540 1537 1539|11:10 1538 1545 1538 1545|11:15 1545 1545 1539 1541
11:20 1540 1544 1539 1542|11:25 1541 1544 1539 1543|11:30 1542 1543 1539 1542|11:35 1542 1542 1540 1541
11:40 1541 1541 1539 1539.5|11:45 1540 1540 1538 1539|11:50 1539 1540 1538 1540|11:55 1540 1542 1539 1541
12:00 1542 1545 1541 1545|12:05 1545 1545 1543 1544|12:10 1544 1544 1542 1543|12:15 1542 1544 1542 1544
12:20 1544 1545 1542 1545|12:25 1545 1547 1544 1547|12:30 1547 1556 1546 1554|12:35 1554 1565 1553 1565
12:40 1565 1567 1564 1567|12:45 1567 1567 1561 1565|12:50 1565 1565 1561 1562|12:55 1562 1562 1557 1558
13:00 1557 1561 1556 1561|13:05 1560 1562 1557 1560|13:10 1560 1566 1559 1566|13:15 1566 1572 1564 1572
"""


def at(hhmm, day=30, second=41):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, h, m, second, tzinfo=KST)


def bio_rows():
    rows = []
    for item in BIO_BARS.replace("\n", "|").split("|"):
        if item.strip():
            start, *prices = item.split()
            rows.append((at(start, second=0), *[float(p) * 1000 for p in prices]))
    return rows


def visible_bars(now, rows=None, closes=None):
    """now 시점에 20분 늦은 시세로 보이는 봉만 돌려줍니다. 진행 중인 봉은 아직 시가만 압니다."""
    seen = now - DELAY
    rows = [
        r if r[0] + timedelta(minutes=5) <= seen else (r[0], r[1], r[1], r[1], r[1])
        for r in (rows or bio_rows()) if r[0] <= seen
    ]
    close_times = {d: datetime(d.year, d.month, d.day, 15, 30, tzinfo=KST) for d in {r[0].date() for r in rows}}
    return build_bars(rows, closes or {}, close_times, now)


class FakeSheet:
    """batch_update_position이 쓰는 셀을 {행: {열: 값}}으로 모읍니다."""

    def __init__(self):
        self.cells, self.rows = {}, []

    def batch_update(self, data):
        for d in data:
            col, row = d["range"].rstrip("0123456789"), int(d["range"].lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
            self.cells.setdefault(row, {})[ord(col) - 64] = d["values"][0][0]

    def append_row(self, row):
        self.rows.append(row)

    def append_rows(self, rows):
        self.rows += rows


def position(**kw):
    p = {
        "row_num": 2, "date": "2026-12-29 15:35:34", "symbol": "207940.KS", "name": BIO, "buy_price": 0.0,
        "target_price": 0.0, "stop_loss": 0.0, "status": PENDING, "close_date": "", "close_price": 0.0,
        "highest_price": 0.0, "signal_price": 1_463_000.0, "track": "A", "last_checked": "2026-12-29 15:35:34",
        "qty": 0, "invest_amount": 0.0, "pnl_krw": None,
    }
    p.update(kw)
    return p


INDICATORS = {"current_price": 1_495_000.0, "open_price": 1_481_000.0, "rsi": 61.0, "atr": 54_622.5,
              "disparity": 106.0, "macd_dead_cross": False}


def run_orders(p, now, rows=None, closes=None, in_window=True):
    sheet = FakeSheet()
    get_bars = lambda _: visible_bars(now, rows, closes)
    main._confirm_orders(sheet, [p], now, get_bars, lambda _: INDICATORS, send_alerts=False)
    main._resolve_pending_orders(sheet, [p], now, in_window, "11:30", get_bars)
    return sheet


def run_monitor(p, now, rows=None, closes=None):
    sheet = FakeSheet()
    if p["status"] == HOLDING:
        main._monitor_active_positions(sheet, [p], [p], lambda _: visible_bars(now, rows, closes), send_alerts=False)
    return sheet


class TestDelayedBars(unittest.TestCase):

    def test_target_touch_in_late_bar_is_not_skipped(self):
        # 실제 사고 재현: 12:30 봉에서 목표가에 닿았지만 1,565,000원 익절로 기록됐던 거래
        p = position(status=HOLDING, date="2026-12-30 09:35:41", last_checked="2026-12-30 09:35:41",
                     buy_price=1_495_000.0, target_price=1_549_623.0, stop_loss=1_460_861.0,
                     highest_price=1_495_000.0, qty=2, invest_amount=2_990_000.0)
        for hhmm in ("10:05", "10:35", "11:05", "11:35", "12:05", "12:35", "13:05", "13:35"):
            if p["status"] == HOLDING:
                sheet = run_monitor(p, at(hhmm))
        self.assertEqual(p["status"], "청산완료")
        self.assertEqual(p["close_price"], 1_549_623.0)
        self.assertEqual(p["close_date"], "2026-12-30 12:30:00")
        self.assertEqual(p["pnl_krw"], 109_246)
        self.assertEqual(sheet.cells[2][8], "2026-12-30 12:30:00")

    def test_every_bar_is_checked_exactly_once(self):
        entry = at("09:00", second=0)
        cursor, seen = None, []
        for minutes in range(0, 300, 7):
            bars = bars_to_check(visible_bars(at("09:05") + timedelta(minutes=minutes)), entry, cursor)
            if bars:
                seen += [b.start for b in bars]
                cursor = bars[-1].start
        self.assertEqual(seen, [r[0] for r in bio_rows()][:len(seen)])
        self.assertGreater(len(seen), 40)

    def test_unsettled_bar_waits(self):
        bars = visible_bars(at("09:35"))
        self.assertEqual(bars[-1].start, at("09:15", second=0))
        self.assertFalse(bars[-1].settled)
        self.assertEqual([b.start.strftime("%H:%M") for b in bars_to_check(bars, None, None)], ["09:00"])

    def test_cursor_does_not_move_without_new_bars(self):
        p = position(status=HOLDING, date="2026-12-30 09:40:00", last_checked="2026-12-30 09:39:59",
                     buy_price=1_523_500.0, target_price=1_580_000.0, stop_loss=1_490_000.0, qty=2)
        sheet = run_monitor(p, at("10:05"))
        self.assertEqual(sheet.cells, {})
        self.assertEqual(p["last_checked"], "2026-12-30 09:39:59")

    def test_closing_price_covers_missing_last_half_hour(self):
        # 5분봉은 14:55에서 끊기므로 종가 급락은 종가 봉으로만 잡힌다
        rows = [(at("14:55", second=0), 100_000.0, 100_500.0, 99_800.0, 100_000.0)]
        p = position(status=HOLDING, date="2026-12-30 09:40:00", last_checked="2026-12-30 14:50:00",
                     buy_price=100_000.0, target_price=104_000.0, stop_loss=97_500.0, highest_price=100_500.0, qty=10)
        closes = {date(2026, 12, 30): 96_000.0}
        run_monitor(p, at("15:35"), rows, closes)
        self.assertEqual(p["status"], HOLDING)
        run_monitor(p, at("17:30"), rows, closes)
        self.assertEqual((p["status"], p["close_price"]), ("청산완료", 96_000.0))
        self.assertEqual(p["close_date"], "2026-12-30 15:30:00")


class TestOrderFill(unittest.TestCase):

    def test_overnight_order_uses_real_price_after_order_time(self):
        # 실제 사고 재현: 09:35에 15~20분 전 가격 1,495,000원으로 체결됐던 주문
        p = position()
        run_orders(p, at("09:05"))
        self.assertEqual(p["status"], PENDING)  # 당일 시세 전에는 판단하지 않음
        run_orders(p, at("09:35"))
        self.assertEqual(p["status"], ORDERED)
        sheet = run_orders(p, at("10:05"))
        # 09:40 시가 1,523,500원은 시그널가보다 4.1% 높아 +3% 제한에 걸린다
        self.assertEqual(p["status"], "진입취소")
        self.assertIn("+4.14%", sheet.cells[2][17])

    def test_overnight_order_within_gap_is_filled_at_next_bar_open(self):
        p = position(signal_price=1_480_000.0)
        run_orders(p, at("09:35"))
        sheet = run_orders(p, at("10:05"))
        self.assertEqual((p["status"], p["buy_price"]), (HOLDING, 1_523_500.0))
        self.assertEqual(sheet.cells[2][1], "2026-12-30 09:40:00")
        self.assertEqual(sheet.cells[2][4], 1_523_500)
        # 체결된 봉 자체도 감시 대상에 포함된다
        first = bars_to_check(visible_bars(at("10:35")), main._parse_kst(p["date"]), main._parse_kst(p["last_checked"]))[0]
        self.assertEqual(first.start, at("09:40", second=0))

    def test_session_order_is_market_order_without_gap_check(self):
        p = position(status=ORDERED, date="2026-12-30 10:05:38", last_checked="2026-12-30 10:05:38",
                     signal_price=1_450_000.0)
        run_orders(p, at("10:15"))
        self.assertEqual(p["status"], ORDERED)  # 주문 이후 봉이 아직 안 보임
        run_orders(p, at("10:35"))
        self.assertEqual((p["status"], p["buy_price"]), (HOLDING, 1_530_000.0))

    def test_order_near_close_fills_at_closing_price(self):
        rows = [(at("14:55", second=0), 100_000.0, 100_500.0, 99_800.0, 100_000.0)]
        p = position(status=ORDERED, date="2026-12-30 15:05:38", last_checked="2026-12-30 15:05:38", signal_price=100_000.0)
        closes = {date(2026, 12, 30): 100_200.0}
        run_orders(p, at("15:35"), rows, closes)
        self.assertEqual(p["status"], ORDERED)
        run_orders(p, at("17:30"), rows, closes)
        self.assertEqual((p["status"], p["buy_price"], p["date"]), (HOLDING, 100_200.0, "2026-12-30 15:30:00"))

    def test_order_never_fills_on_a_later_day(self):
        p = position(status=ORDERED, date="2026-12-29 15:05:38", last_checked="2026-12-29 15:05:38")
        self.assertIsNone(find_fill_bar(visible_bars(at("10:05")), main._parse_kst(p["last_checked"])))
        run_orders(p, at("10:05"))
        self.assertEqual(p["status"], "진입취소")

    def test_open_order_reserves_slot_and_blocks_reentry(self):
        p = position(status=ORDERED, signal_price=1_480_000.0)
        state = compute_portfolio_state([p])
        self.assertEqual((state["active_slots"], state["reserved_slots"]), (0, 1))
        self.assertLess(state["unreserved_cash"], state["available_cash"])
        self.assertTrue(in_cooldown([p], "207940.KS", at("10:05")))

    def test_pending_is_cancelled_after_morning_window(self):
        p = position()
        run_orders(p, at("11:35"), in_window=False)
        self.assertEqual(p["status"], "진입취소")


class TestKrxCalendar(unittest.TestCase):

    def test_trading_days(self):
        for day, expected in [
            (date(2026, 12, 25), False), (date(2026, 12, 30), True), (date(2026, 12, 31), False),
            (date(2027, 1, 1), False), (date(2027, 1, 2), False), (date(2027, 1, 4), True), (date(2027, 2, 8), False),
        ]:
            info = get_krx_day(day)
            self.assertTrue(info.from_calendar, "exchange_calendars를 불러오지 못했습니다")
            self.assertEqual(info.is_trading_day, expected, day)

    def test_open_right_after_the_bell(self):
        # 실제 사고 재현: 09:05에는 당일 시세가 없어 휴장으로 오판했음
        day = get_krx_day(date(2026, 12, 30))
        self.assertTrue(in_entry_session(at("09:05"), day))
        self.assertFalse(is_unlisted_closure(at("09:05"), day, has_today_bar=False))
        self.assertTrue(is_unlisted_closure(at("10:05"), day, has_today_bar=False))
        self.assertFalse(is_unlisted_closure(at("10:05"), day, has_today_bar=True))
        self.assertTrue(in_entry_session(at("15:19"), day))
        self.assertFalse(in_entry_session(at("15:35"), day))

    def test_first_trading_day_opens_at_ten(self):
        day = get_krx_day(date(2027, 1, 4))
        self.assertFalse(in_entry_session(datetime(2027, 1, 4, 9, 35, tzinfo=KST), day))
        self.assertTrue(in_entry_session(datetime(2027, 1, 4, 10, 5, tzinfo=KST), day))

    def test_falls_back_to_weekdays_without_calendar(self):
        get_krx_day.cache_clear()
        self.addCleanup(get_krx_day.cache_clear)
        with mock.patch.object(market_calendar, "_load_calendar", side_effect=ImportError("없음")):
            weekday, weekend = get_krx_day(date(2026, 12, 30)), get_krx_day(date(2027, 1, 2))
        self.assertTrue(weekday.is_trading_day)
        self.assertFalse(weekday.from_calendar)
        self.assertFalse(weekend.is_trading_day)


class TestGeminiTimeout(unittest.TestCase):

    def analyze(self, side_effect):
        model = mock.Mock()
        model.generate_content.side_effect = side_effect
        with mock.patch.object(analyzer, "GEMINI_API_KEY", "test"), \
                mock.patch.object(analyzer.genai, "configure"), \
                mock.patch.object(analyzer.genai, "GenerativeModel", return_value=model), \
                mock.patch.object(analyzer.time, "sleep") as sleep:
            return analyzer.analyze_news_sentiment(BIO, "제목", "본문"), model, sleep

    def test_request_has_short_timeout_and_recovers(self):
        ok = mock.Mock(text='{"article_type": "catalyst", "score": 5, "summary": "요약", "keywords": []}')
        result, model, _ = self.analyze([Exception("504 Deadline Exceeded"), ok])
        self.assertEqual(result["score"], 5)
        self.assertNotIn("failed", result)
        for call in model.generate_content.call_args_list:
            self.assertEqual(call.kwargs["request_options"], {"timeout": config.GEMINI_TIMEOUT_SEC, "retry": None})

    def test_one_article_cannot_use_up_the_run(self):
        result, model, sleep = self.analyze(Exception("504 Deadline Exceeded"))
        self.assertTrue(result["failed"])
        waits = sum(c.args[0] for c in sleep.call_args_list)
        worst = model.generate_content.call_count * config.GEMINI_TIMEOUT_SEC + waits
        self.assertLess(config.ANALYSIS_BUDGET_SEC + worst, 18 * 60)  # Actions 제한 20분


class TestWholeRun(unittest.TestCase):
    """run_trading_bot 전체를 가짜 시트와 시세로 한 번 돌립니다."""

    def run_bot(self, now, analysis=None, clock=None):
        sheets = {name: FakeSheet() for name in ("시트1", "Active_Positions", "Shadow_Positions")}
        news = [{"title": f"{BIO} 대형 수주", "naver_news_link": "", "original_link": "https://example.test/1", "snippet": "요약"}]
        analysis = analysis or {"score": 8, "article_type": "catalyst", "summary": "요약", "keywords": []}
        patches = dict(
            now_kst=mock.Mock(return_value=now), open_worksheet=sheets.get,
            fetch_all_positions=mock.Mock(side_effect=lambda s: []),
            fetch_sheet1_state=mock.Mock(return_value=(set(), {})),
            fetch_news_list=lambda kw, limit: news if kw == BIO else [],
            analyze_news_sentiment=mock.Mock(return_value=analysis),
            check_market_trend=lambda: (True, True), get_stock_indicators=lambda kw: INDICATORS,
            get_intraday_bars=lambda kw, now_dt: visible_bars(now_dt),
            send_discord_signal=mock.Mock(), send_discord_sell_alert=mock.Mock(), DRY_RUN=False,
        )
        fake_time = mock.Mock(monotonic=mock.Mock(side_effect=clock or (lambda: 0.0)))
        with mock.patch.multiple(main, **patches), mock.patch.object(main, "time", fake_time):
            main.run_trading_bot()
        return sheets, patches

    def test_signal_with_live_data_becomes_order_not_holding(self):
        sheets, patches = self.run_bot(at("10:05"))
        (row,) = sheets["Active_Positions"].rows
        self.assertEqual((row[3], row[6], row[15]), ("", ORDERED, "2026-12-30 10:05:41"))
        self.assertEqual({r[6] for r in sheets["Shadow_Positions"].rows}, {ORDERED})
        self.assertEqual(sheets["시트1"].rows[0][11], "Y-A")
        self.assertEqual(patches["send_discord_signal"].call_args.kwargs["price_label"], "예상가(지연 시세)")

    def test_signal_before_data_arrives_stays_pending(self):
        sheets, _ = self.run_bot(at("09:05"))
        self.assertEqual(sheets["Active_Positions"].rows[0][6], PENDING)
        self.assertEqual(sheets["시트1"].rows[0][11], "대기-A")

    def test_holiday_run_does_not_order(self):
        sheets, _ = self.run_bot(at("10:05", day=31))
        self.assertEqual(sheets["Active_Positions"].rows[0][6], PENDING)

    def test_failed_analysis_is_retried_later(self):
        sheets, _ = self.run_bot(at("10:05"), {"score": 0, "article_type": "irrelevant", "summary": "", "keywords": [], "failed": True})
        self.assertEqual(sheets["시트1"].rows, [])

    def test_stops_analysing_when_out_of_time(self):
        ticks = iter([0.0])
        sheets, patches = self.run_bot(at("10:05"), clock=lambda: next(ticks, config.ANALYSIS_BUDGET_SEC + 1.0))
        patches["analyze_news_sentiment"].assert_not_called()
        self.assertEqual(sheets["시트1"].rows, [])


if __name__ == "__main__":
    unittest.main()
