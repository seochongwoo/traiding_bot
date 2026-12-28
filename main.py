import sys
import os
import io
import time
from datetime import datetime, timedelta

# Windows 콘솔 환경(cp949)에서 유니코드/이모지 출력 에러 방지
if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    except Exception:
        pass

# --dry-run 플래그 처리
if "--dry-run" in sys.argv:
    os.environ["DRY_RUN"] = "1"

from config import (
    TARGET_KEYWORDS, MAX_NEWS_PER_KEYWORD, KEYWORD_SYNONYMS, TICKER_MAP, 
    DRY_RUN, DEDUP_WINDOW_HOURS, DEDUP_JACCARD, PENDING_MAX_AGE_HOURS,
    PENDING_FILL_DEADLINE_HHMM, MIN_GAP_PCT, MAX_GAP_UP_PCT,
    INITIAL_CAPITAL, MAX_POSITION_SLOTS, SLOT_BUDGET,
    SHADOW_SHEET_NAME, SHADOW_STRATEGIES
)
from crawler import fetch_news_list, get_news_content
from db import (
    open_worksheet, fetch_sheet1_state, fetch_all_positions,
    batch_update_position, liquidate_position, update_position_highest,
    add_active_position, append_news_records
)
from analyzer import analyze_news_sentiment
from notifier import send_discord_signal, send_discord_sell_alert
from chart import get_stock_indicators, check_market_trend, get_intraday_bars, get_today_open, is_krx_open_today
from strategy import (
    now_kst, is_session_time, is_pending_fill_window, evaluate_entry, compute_tp_sl,
    gap_check, resolve_exit, in_cooldown, compute_portfolio_state, compute_order_qty,
    compute_realized_pnl, KST
)
from dedup import find_duplicate


def print_portfolio_banner(portfolio: dict, label: str = "가상 계좌 현황"):
    pending_info = f", 대기예약 {portfolio.get('pending_slots', 0)}건" if portfolio.get("pending_slots") else ""
    print(f"\n💼 [{label}] (원금 {portfolio['initial_capital']:,.0f}원 | 종목당 한도 {SLOT_BUDGET:,.0f}원)")
    print(
        f"   - 총자산(확정기준): {portfolio['total_equity']:,.0f}원 "
        f"(누적 실현손익: {portfolio['realized_pnl']:+,.0f}원 / {portfolio['total_return_pct']:+.2f}%)"
    )
    print(
        f"   - 가용 예수금: {portfolio['available_cash']:,.0f}원 | "
        f"보유 매수원금: {portfolio['invested_amount']:,.0f}원 "
        f"(슬롯: {portfolio['active_slots']}/{MAX_POSITION_SLOTS}{pending_info})"
    )


def _resolve_pending_orders(
    sheet,
    all_positions,
    current_kst,
    current_kst_str,
    in_fill_window,
    deadline_str,
    get_cached_indicators,
    get_cached_open,
    send_alerts=True,
    label="BASE",
):
    """장외 진입대기 주문을 정규장 오전 체결창 내에서 검증해 체결/취소합니다."""
    pending = [p for p in all_positions if p["status"] == "진입대기"]
    print(f"[{label}] Found {len(pending)} pending orders.")

    for p in pending:
        name = p["name"]
        row_num = p["row_num"]
        sig_price = p["signal_price"] or p["buy_price"]
        print(f"\n[{label}] Evaluating pending order: {name} (Signal: {sig_price:,.0f}원)")

        # 1. 생성 시각 기준 최대 보관 시간(96h, 주말 포함) 경과 시 만료
        try:
            created_dt = datetime.strptime(p["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            if current_kst - created_dt > timedelta(hours=PENDING_MAX_AGE_HOURS):
                print(f"   -> Expired (> {PENDING_MAX_AGE_HOURS}h). Cancelling pending order.")
                batch_update_position(sheet, row_num, {
                    7: "진입취소",
                    16: current_kst_str,
                    17: "시간초과 만료"
                })
                p["status"] = "진입취소"
                continue
        except Exception:
            pass

        # 2. 오전장 체결 허용 시간(09:00 ~ 11:30 KST)이 지났다면 오후 뒤늦은 고점 추격 체결을 막기 위해 취소 처리
        if not in_fill_window:
            print(f"   -> Past morning fill window (09:00~{deadline_str} KST). Cancelling stale pending order.")
            batch_update_position(sheet, row_num, {
                7: "진입취소",
                16: current_kst_str,
                17: f"오전장 체결 시간({deadline_str}) 경과 취소"
            })
            p["status"] = "진입취소"
            continue

        today_open = get_cached_open(name)
        chart_data = get_cached_indicators(name)
        if not today_open or not chart_data:
            print(f"   -> Failed to fetch opening/current price for {name}. Keeping pending.")
            continue

        current_price = chart_data["current_price"]
        fill_price = max(today_open, current_price)
        gap_pct, can_enter = gap_check(sig_price, today_open, fill_price=fill_price)
        fill_gap_pct = (fill_price / sig_price - 1) * 100

        # 트랙 B 대기주문인 경우 시초가 대비 양봉 반등(current_price > today_open)이 확인되지 않으면 체결 거부
        track_b_bearish = (p.get("track") == "B" and current_price <= today_open)
        if track_b_bearish:
            can_enter = False

        portfolio = compute_portfolio_state(all_positions)
        qty, invest_amount = compute_order_qty(
            fill_price, portfolio["available_cash"], portfolio["active_slots"]
        )
        insufficient_budget = (can_enter and qty <= 0)
        if insufficient_budget:
            can_enter = False

        print(
            f"   -> Today Open: {today_open:,.0f}원 ({gap_pct:+.2f}%) | "
            f"Fill Price: {fill_price:,.0f}원 ({fill_gap_pct:+.2f}%) | "
            f"Order Qty: {qty}주 ({invest_amount:,.0f}원) | Can Enter: {can_enter}"
        )

        if can_enter:
            new_target, new_stop = compute_tp_sl(fill_price, chart_data["atr"])
            note_str = f"체결 (시초가 갭 {gap_pct:+.2f}%)"

            p["date"] = current_kst_str
            p["last_checked"] = current_kst_str
            p["status"] = "보유중"
            p["buy_price"] = fill_price
            p["target_price"] = new_target
            p["stop_loss"] = new_stop
            p["highest_price"] = fill_price
            p["qty"] = qty
            p["invest_amount"] = invest_amount

            portfolio = compute_portfolio_state(all_positions)

            batch_update_position(sheet, row_num, {
                1: current_kst_str,
                4: round(fill_price),
                5: round(new_target),
                6: round(new_stop),
                7: "보유중",
                12: round(fill_price),
                13: 0.0,
                16: current_kst_str,
                17: note_str,
                18: qty,
                19: round(invest_amount),
                21: portfolio["total_equity"],
            })

            print(
                f"   ✅ [{label} 체결 완료] {name} at {fill_price:,.0f}원 x {qty}주 ({invest_amount:,.0f}원) | "
                f"Target: {new_target:,.0f} | Stop: {new_stop:,.0f} | 잔여예수금: {portfolio['available_cash']:,.0f}원"
            )
            if send_alerts and not DRY_RUN:
                send_discord_signal(
                    keyword=name,
                    title=f"[대기주문 정규장 체결] {name}",
                    url="https://finance.naver.com",
                    score=7,
                    summary=(
                        f"- 전일 장외 발생 주문이 오전 정규장 시초가({today_open:,.0f}원) 검증 후 체결됨\n"
                        f"- 시초가 갭: {gap_pct:+.2f}% (허용범위 {MIN_GAP_PCT:+.1f}%~{MAX_GAP_UP_PCT:+.1f}%)\n"
                        f"- 체결가: {fill_price:,.0f}원 ({qty}주 / 총 {invest_amount:,.0f}원)"
                    ),
                    keywords=[name, "대기체결", p["track"]],
                    buy_price=fill_price,
                    target_price=new_target,
                    stop_loss=new_stop,
                    rsi=chart_data["rsi"],
                    atr=chart_data["atr"],
                    track=p["track"],
                    qty=qty,
                    invest_amount=invest_amount,
                    available_cash=portfolio["available_cash"],
                    total_equity=portfolio["total_equity"],
                )
        else:
            if insufficient_budget:
                reason_detail = (
                    f"예수금/슬롯 부족 취소 (가용 {portfolio['available_cash']:,.0f}원, "
                    f"슬롯 {portfolio['active_slots']}/{MAX_POSITION_SLOTS})"
                )
            elif track_b_bearish:
                reason_detail = f"트랙B 시초가 대비 양봉 미확인 ({current_price:,.0f}원 <= 시초가 {today_open:,.0f}원)"
            elif gap_pct < MIN_GAP_PCT:
                reason_detail = f"시초가 갭하락 이탈 ({gap_pct:+.2f}% < {MIN_GAP_PCT:+.1f}%)"
            else:
                reason_detail = f"시초가/체결가 과대 갭상승 (시초 {gap_pct:+.2f}%, 체결 {fill_gap_pct:+.2f}%)"

            print(f"   🚫 [{label} 체결 취소] {reason_detail}")
            batch_update_position(sheet, row_num, {
                7: "진입취소",
                16: current_kst_str,
                17: reason_detail
            })
            p["status"] = "진입취소"


def _monitor_active_positions(
    sheet,
    active_positions,
    all_positions,
    current_kst_str,
    get_cached_indicators,
    send_alerts=True,
    label="BASE",
):
    """기존 보유중이던 포지션의 장중 5분봉 High/Low 터치 및 본절 스탑/청산을 처리합니다."""
    print(f"[{label}] Found {len(active_positions)} pre-existing active positions to monitor.")

    for pos in active_positions:
        keyword = pos["name"]
        symbol = pos["symbol"]
        row_num = pos["row_num"]
        buy_price = pos["buy_price"]
        target_price = pos["target_price"]
        stop_loss = pos["stop_loss"]
        highest_price = pos["highest_price"]
        qty = int(pos.get("qty") or 0)

        qty_label = f" | Qty: {qty}주" if qty > 0 else " | (구버전 수량미지정)"
        print(f"\n[{label}] Checking: {keyword} ({symbol}) | Entry: {buy_price:,.0f}{qty_label} | Target: {target_price:,.0f} | Stop: {stop_loss:,.0f}")

        # 마지막 점검 시각(또는 진입 시각) 파싱 — 반드시 진입 시각 이후의 봉만 조회하도록 보장
        last_dt = None
        entry_dt = None
        if pos.get("date"):
            try:
                entry_dt = datetime.strptime(pos["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except Exception:
                pass
        if pos.get("last_checked"):
            try:
                last_dt = datetime.strptime(pos["last_checked"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            except Exception:
                pass
        if entry_dt and (not last_dt or last_dt < entry_dt):
            last_dt = entry_dt

        bars = get_intraday_bars(keyword, since_dt=last_dt)
        chart_data = get_cached_indicators(keyword)
        if not bars and chart_data:
            cp = chart_data["current_price"]
            bars = [(cp, cp, cp, cp)]

        if not bars:
            print(f"Warning: No price bars available for {keyword}. Skipping.")
            continue

        res = resolve_exit(buy_price, target_price, stop_loss, highest_price, bars)
        exit_price = res["exit_price"]
        reason = res["reason"]
        new_highest = res["highest"]
        new_stop = res["stop"]

        if new_highest > highest_price or new_highest == 0.0:
            highest_rate = ((new_highest - buy_price) / buy_price) * 100 if buy_price > 0 else 0.0
            print(f"   🏆 New high recorded for {keyword}: {new_highest:,.0f}원 ({highest_rate:+.2f}%)")
            if sheet and not DRY_RUN:
                update_position_highest(sheet, row_num, new_highest, highest_rate, last_checked=current_kst_str)
            pos["highest_price"] = new_highest
            pos["highest_rate"] = highest_rate

        if new_stop > stop_loss:
            print(f"   🛡️ Breakeven ratchet triggered: Stop loss raised to {new_stop:,.0f}원")
            if sheet and not DRY_RUN:
                batch_update_position(sheet, row_num, {6: new_stop, 17: "본절 스탑 활성화"})
            pos["stop_loss"] = new_stop

        if exit_price is not None:
            is_profit = (reason == "익절")
            return_rate = ((exit_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0.0
            pnl_krw = compute_realized_pnl(buy_price, exit_price, qty) if qty > 0 else None

            pos["status"] = "청산완료"
            pos["close_date"] = current_kst_str
            pos["close_price"] = exit_price
            pos["pnl_krw"] = pnl_krw

            portfolio = compute_portfolio_state(all_positions)
            pnl_str = f" | 실현손익: {pnl_krw:+,.0f}원" if pnl_krw is not None else ""
            print(
                f"   🔔 [{label} 청산 발동] {keyword} | Reason: {reason} | "
                f"Price: {exit_price:,.0f}원 ({return_rate:+.2f}%){pnl_str} | "
                f"총자산: {portfolio['total_equity']:,.0f}원"
            )

            if not DRY_RUN:
                if send_alerts:
                    send_discord_sell_alert(
                        keyword=keyword,
                        symbol=symbol,
                        buy_price=buy_price,
                        sell_price=exit_price,
                        target_price=target_price,
                        stop_loss=new_stop,
                        is_profit=is_profit,
                        reason_str=reason,
                        qty=qty,
                        pnl_krw=pnl_krw,
                        available_cash=portfolio["available_cash"],
                        total_equity=portfolio["total_equity"],
                    )
                if sheet:
                    liquidate_position(
                        sheet=sheet,
                        row_num=row_num,
                        close_date=current_kst_str,
                        close_price=exit_price,
                        reason=reason,
                        return_rate=return_rate,
                        pnl_krw=pnl_krw,
                        account_balance=portfolio["total_equity"] if qty > 0 else None,
                    )
        else:
            print(f"   Holding position: Exit conditions not met. Current stop: {new_stop:,.0f}원")
            if sheet and not DRY_RUN:
                batch_update_position(sheet, row_num, {16: current_kst_str})

        time.sleep(0.5)


def run_trading_bot():
    current_kst = now_kst()
    is_session = is_session_time(current_kst)
    in_fill_window = is_pending_fill_window(current_kst)
    current_kst_str = current_kst.strftime("%Y-%m-%d %H:%M:%S")
    deadline_str = f"{PENDING_FILL_DEADLINE_HHMM[0]:02d}:{PENDING_FILL_DEADLINE_HHMM[1]:02d}"

    # 평일 정규장 시간이더라도 KRX 공휴일(크리스마스, 설/추석, 신정, 대체공휴일 등)이면 장외 모드로 전환
    holiday_closed = False
    if is_session:
        if not is_krx_open_today(now_dt=current_kst):
            is_session = False
            in_fill_window = False
            holiday_closed = True

    print("==================================================")
    print(f"Starting Serverless AI Trading Bot at {current_kst_str} KST")
    if holiday_closed:
        print("Session Status: KRX 휴장일 감지 (당일 거래 봉 없음) -> 장외 모드로 전환 (신규 진입은 진입대기)")
    else:
        print(f"Session Status: {'정규장 운영시간' if is_session else '장외 시간 (신규 진입은 진입대기로 전환)'}")
    print(f"Parallel Shadow Strategies: {[s['id'] for s in SHADOW_STRATEGIES]}")
    if DRY_RUN:
        print("⚡ [DRY RUN MODE] 시트 및 디스코드 쓰기를 건너뜁니다.")
    print("==================================================")

    pos_sheet = open_worksheet("Active_Positions") if not DRY_RUN else None
    all_positions = fetch_all_positions(pos_sheet) if pos_sheet else []

    shadow_sheet = open_worksheet(SHADOW_SHEET_NAME) if (not DRY_RUN and SHADOW_STRATEGIES) else None
    shadow_all_rows = fetch_all_positions(shadow_sheet) if shadow_sheet else []
    shadow_positions = {
        cfg["id"]: [p for p in shadow_all_rows if p.get("strategy_id") == cfg["id"]]
        for cfg in SHADOW_STRATEGIES
    }

    portfolio = compute_portfolio_state(all_positions)
    print_portfolio_banner(portfolio, label="BASE 시작 시점 가상 계좌 현황")
    for cfg in SHADOW_STRATEGIES:
        sid = cfg["id"]
        print_portfolio_banner(compute_portfolio_state(shadow_positions[sid]), label=f"SHADOW:{sid} 시작 현황")

    # 동일 턴 내 종목별 차트 지표/시초가 중복 조회 방지용 메모리 캐시
    chart_cache = {}
    open_cache = {}

    def get_cached_indicators(kw: str):
        if kw not in chart_cache:
            chart_cache[kw] = get_stock_indicators(kw)
        return chart_cache[kw]

    def get_cached_open(kw: str):
        if kw not in open_cache:
            open_cache[kw] = get_today_open(kw)
        return open_cache[kw]

    # Phase 0 체결 직후 같은 턴 Phase 1에서 자폭 손절되지 않도록 기존 보유 포지션만 미리 분리
    active_positions = [p for p in all_positions if p["status"] == "보유중"]
    shadow_active_positions = {
        sid: [p for p in rows if p["status"] == "보유중"]
        for sid, rows in shadow_positions.items()
    }

    # --------------------------------------------------
    # ⏳ Phase 0: 장외 진입대기 주문 체결 판단 (BASE + Shadow)
    # --------------------------------------------------
    if is_session and (pos_sheet or shadow_sheet):
        print("\n==================================================")
        print("⏳ Phase 0: Resolving Pending Orders (진입대기 체결 판단)")
        print("==================================================")
        if pos_sheet:
            _resolve_pending_orders(
                pos_sheet, all_positions, current_kst, current_kst_str,
                in_fill_window, deadline_str, get_cached_indicators, get_cached_open,
                send_alerts=True, label="BASE",
            )
        if shadow_sheet:
            for cfg in SHADOW_STRATEGIES:
                sid = cfg["id"]
                _resolve_pending_orders(
                    shadow_sheet, shadow_positions[sid], current_kst, current_kst_str,
                    in_fill_window, deadline_str, get_cached_indicators, get_cached_open,
                    send_alerts=False, label=f"SHADOW:{sid}",
                )

    # --------------------------------------------------
    # 🔄 Phase 1: 보유 종목 감시 및 청산 (BASE + Shadow)
    # --------------------------------------------------
    print("\n==================================================")
    print("🔄 Phase 1: Monitoring & Liquidating Active Positions")
    print("==================================================")
    _monitor_active_positions(
        pos_sheet, active_positions, all_positions, current_kst_str,
        get_cached_indicators, send_alerts=True, label="BASE",
    )
    if shadow_sheet:
        for cfg in SHADOW_STRATEGIES:
            sid = cfg["id"]
            _monitor_active_positions(
                shadow_sheet, shadow_active_positions[sid], shadow_positions[sid],
                current_kst_str, get_cached_indicators, send_alerts=False, label=f"SHADOW:{sid}",
            )

    # --------------------------------------------------
    # 🔄 Phase 2: 신규 종목 탐색 및 진입 (BASE + Shadow 병렬 평가)
    # --------------------------------------------------
    print("\n==================================================")
    print("🔄 Phase 2: Scanning & Entering New Positions")
    print("==================================================")

    print("Checking overall market trend index filter...")
    kospi_ok, nasdaq_ok = check_market_trend()
    market_ok = bool(kospi_ok and nasdaq_ok)
    if not market_ok:
        print(f"⚠️ [대세 하락장 상태 감지] KOSPI: {kospi_ok} | NASDAQ: {nasdaq_ok}")
        print("Market is in a downtrend. Track A momentum is blocked; Track B requires Score>=6 + RSI<=35 + session bullish rebound.")
    else:
        print("✅ [시장 상승세 판정] KOSPI와 NASDAQ이 모두 20일선 위에 있습니다.")

    news_sheet = open_worksheet("시트1") if not DRY_RUN else None
    existing_urls, recent_titles_by_kw = (
        fetch_sheet1_state(news_sheet, hours=DEDUP_WINDOW_HOURS) if news_sheet else (set(), {})
    )
    print(f"Loaded {len(existing_urls)} existing URLs from '시트1' in a single pass.")

    new_articles_count = 0
    new_entries_count = 0
    shadow_entries_count = {cfg["id"]: 0 for cfg in SHADOW_STRATEGIES}

    for keyword in TARGET_KEYWORDS:
        symbol = TICKER_MAP.get(keyword, "")
        print(f"\nTargeting Keyword: '{keyword}' ({symbol})")

        recent_titles = recent_titles_by_kw.get(keyword, [])
        news_items = fetch_news_list(keyword, limit=MAX_NEWS_PER_KEYWORD)
        print(f"Found {len(news_items)} news items for '{keyword}'. Recent titles for dedup: {len(recent_titles)}")

        rows_to_append = []

        for item in news_items:
            url_identifier = item["naver_news_link"] if item["naver_news_link"] else item["original_link"]
            title = item["title"]

            if url_identifier in existing_urls:
                continue

            synonyms = KEYWORD_SYNONYMS.get(keyword, [keyword])
            has_keyword = any(syn in title for syn in synonyms)
            if not has_keyword:
                print(f"   -> [필터링 스킵] 관련 키워드 없음: '{title}'")
                continue

            dup_title, sim = find_duplicate(title, recent_titles, keyword, synonyms=synonyms, threshold=DEDUP_JACCARD)
            if dup_title:
                print(f"   -> [의미 중복 스킵] 유사도 {sim:.2f}: '{title}' vs '{dup_title}'")
                existing_urls.add(url_identifier)
                continue

            print(f"\nProcessing new article: '{title}'")
            print(f"URL: {url_identifier}")

            news_content = ""
            if item["naver_news_link"]:
                news_content = get_news_content(item["naver_news_link"])
            if not news_content:
                news_content = item["snippet"]

            # Gemini AI 분석 (딱 1회 호출 후 BASE 및 모든 Shadow 전략에서 재사용)
            analysis = analyze_news_sentiment(keyword, title, news_content)
            score = analysis["score"]
            summary = analysis["summary"]
            extracted_keywords = analysis["keywords"]
            article_type = analysis.get("article_type", "catalyst")

            print(f"Analysis result -> Score: {score:+}, Type: {article_type}, Summary: {summary[:60]}...")

            chart_data = get_cached_indicators(keyword)
            rsi = chart_data["rsi"] if chart_data else None
            atr = chart_data["atr"] if chart_data else None
            disparity = chart_data["disparity"] if chart_data else None
            macd_dead_cross = chart_data["macd_dead_cross"] if chart_data else None
            current_price = chart_data["current_price"] if chart_data else 0.0
            open_price = chart_data.get("open_price") if chart_data else None

            # --- BASE 전략 평가 ---
            track, reasons = evaluate_entry(
                score, article_type, rsi, disparity, macd_dead_cross, market_ok,
                current_price=current_price, open_price=open_price, is_session=is_session
            )
            if in_cooldown(all_positions, symbol, current_kst):
                reasons.append("이미 보유/대기/쿨다운")
                track = None

            portfolio = compute_portfolio_state(all_positions)
            order_qty, invest_amount = 0, 0
            if track:
                usable_cash = portfolio["available_cash"] if is_session else portfolio["unreserved_cash"]
                used_slots = portfolio["active_slots"] if is_session else portfolio["reserved_slots"]
                order_qty, invest_amount = compute_order_qty(current_price, usable_cash, used_slots)
                if order_qty <= 0:
                    reasons.append(
                        f"예수금/슬롯 부족(가용 {usable_cash:,.0f}원, 슬롯 {used_slots}/{MAX_POSITION_SLOTS})"
                    )
                    track = None

            entry_yn = "N"
            if track:
                target_price, stop_loss = compute_tp_sl(current_price, atr)

                if is_session:
                    entry_yn = f"Y-{track}"
                    all_positions.append({
                        "symbol": symbol,
                        "name": keyword,
                        "status": "보유중",
                        "date": current_kst_str,
                        "buy_price": current_price,
                        "qty": order_qty,
                        "invest_amount": invest_amount,
                    })
                    portfolio = compute_portfolio_state(all_positions)

                    print(
                        f"🚀 [BASE BUY - Track {track}] {keyword} at {current_price:,.0f}원 x {order_qty}주 "
                        f"({invest_amount:,.0f}원) | Target: {target_price:,.0f} | Stop: {stop_loss:,.0f} | "
                        f"잔여예수금: {portfolio['available_cash']:,.0f}원"
                    )

                    if not DRY_RUN:
                        send_discord_signal(
                            keyword=keyword,
                            title=title,
                            url=url_identifier,
                            score=score,
                            summary=summary,
                            keywords=extracted_keywords,
                            buy_price=current_price,
                            target_price=target_price,
                            stop_loss=stop_loss,
                            rsi=rsi,
                            atr=atr,
                            track=track,
                            qty=order_qty,
                            invest_amount=invest_amount,
                            available_cash=portfolio["available_cash"],
                            total_equity=portfolio["total_equity"],
                        )
                        if pos_sheet:
                            add_active_position(
                                sheet=pos_sheet,
                                date_str=current_kst_str,
                                symbol=symbol,
                                name=keyword,
                                buy_price=current_price,
                                target_price=target_price,
                                stop_loss=stop_loss,
                                status="보유중",
                                signal_price=current_price,
                                track=track,
                                note="정규장 진입",
                                qty=order_qty,
                                invest_amount=invest_amount,
                                account_balance=portfolio["total_equity"],
                            )
                    new_entries_count += 1
                else:
                    entry_yn = f"대기-{track}"
                    print(
                        f"⏳ [BASE Pending - Track {track}] {keyword} at Signal {current_price:,.0f}원 "
                        f"(예상 {order_qty}주 / 장외 발생)"
                    )

                    if pos_sheet and not DRY_RUN:
                        add_active_position(
                            sheet=pos_sheet,
                            date_str=current_kst_str,
                            symbol=symbol,
                            name=keyword,
                            buy_price=0.0,
                            target_price=target_price,
                            stop_loss=stop_loss,
                            status="진입대기",
                            signal_price=current_price,
                            track=track,
                            note="장외 발생",
                        )
                    all_positions.append({
                        "symbol": symbol,
                        "name": keyword,
                        "status": "진입대기",
                        "date": current_kst_str,
                        "signal_price": current_price,
                    })
                    new_entries_count += 1
            else:
                entry_yn = f"N ({', '.join(reasons)})"
                if score >= 3:
                    print(f"Entry Blocked [BASE]: {entry_yn}")

            # --- 병렬 실험(Shadow) 전략 동시 평가 (추가 API 호출 0회) ---
            for cfg in SHADOW_STRATEGIES:
                sid = cfg["id"]
                s_positions = shadow_positions[sid]
                s_track, s_reasons = evaluate_entry(
                    score, article_type, rsi, disparity, macd_dead_cross, market_ok,
                    current_price=current_price, open_price=open_price, is_session=is_session,
                    momentum_score_min=cfg["momentum_score_min"],
                    use_track_b=cfg["use_track_b"],
                    momentum_rsi_max=cfg.get("momentum_rsi_max"),
                )
                if in_cooldown(s_positions, symbol, current_kst):
                    s_reasons.append("이미 보유/대기/쿨다운")
                    s_track = None

                s_portfolio = compute_portfolio_state(s_positions)
                s_qty, s_invest = 0, 0
                if s_track:
                    s_usable = s_portfolio["available_cash"] if is_session else s_portfolio["unreserved_cash"]
                    s_slots = s_portfolio["active_slots"] if is_session else s_portfolio["reserved_slots"]
                    s_qty, s_invest = compute_order_qty(current_price, s_usable, s_slots)
                    if s_qty <= 0:
                        s_track = None

                if s_track:
                    s_target, s_stop = compute_tp_sl(current_price, atr)
                    if is_session:
                        s_positions.append({
                            "symbol": symbol,
                            "name": keyword,
                            "status": "보유중",
                            "date": current_kst_str,
                            "buy_price": current_price,
                            "qty": s_qty,
                            "invest_amount": s_invest,
                            "strategy_id": sid,
                        })
                        s_portfolio = compute_portfolio_state(s_positions)
                        print(
                            f"   🧪 [SHADOW:{sid} BUY - Track {s_track}] {keyword} at {current_price:,.0f}원 "
                            f"x {s_qty}주 ({s_invest:,.0f}원)"
                        )
                        if shadow_sheet and not DRY_RUN:
                            add_active_position(
                                sheet=shadow_sheet,
                                date_str=current_kst_str,
                                symbol=symbol,
                                name=keyword,
                                buy_price=current_price,
                                target_price=s_target,
                                stop_loss=s_stop,
                                status="보유중",
                                signal_price=current_price,
                                track=s_track,
                                note=f"정규장 진입 ({cfg['label']})",
                                qty=s_qty,
                                invest_amount=s_invest,
                                account_balance=s_portfolio["total_equity"],
                                strategy_id=sid,
                            )
                    else:
                        s_positions.append({
                            "symbol": symbol,
                            "name": keyword,
                            "status": "진입대기",
                            "date": current_kst_str,
                            "signal_price": current_price,
                            "strategy_id": sid,
                        })
                        print(
                            f"   🧪 [SHADOW:{sid} Pending - Track {s_track}] {keyword} "
                            f"at Signal {current_price:,.0f}원 (장외 발생)"
                        )
                        if shadow_sheet and not DRY_RUN:
                            add_active_position(
                                sheet=shadow_sheet,
                                date_str=current_kst_str,
                                symbol=symbol,
                                name=keyword,
                                buy_price=0.0,
                                target_price=s_target,
                                stop_loss=s_stop,
                                status="진입대기",
                                signal_price=current_price,
                                track=s_track,
                                note=f"장외 발생 ({cfg['label']})",
                                strategy_id=sid,
                            )
                    shadow_entries_count[sid] += 1

            keywords_str = ", ".join(extracted_keywords) if isinstance(extracted_keywords, list) else str(extracted_keywords)
            macd_str = "데드크로스(하락)" if macd_dead_cross is True else ("골든크로스(상승)" if macd_dead_cross is False else "")

            row_data = [
                current_kst_str, keyword, title, url_identifier, score,
                summary, keywords_str,
                round(rsi, 2) if rsi is not None else "",
                round(disparity, 2) if disparity is not None else "",
                macd_str,
                round(current_price) if current_price else "",
                entry_yn,
                "", "", "", ""
            ]
            rows_to_append.append(row_data)

            existing_urls.add(url_identifier)
            recent_titles.append(title)
            new_articles_count += 1

            time.sleep(4.5)

        if rows_to_append and news_sheet and not DRY_RUN:
            append_news_records(news_sheet, rows_to_append)
            print(f"Recorded {len(rows_to_append)} news articles to '시트1' in one batch.")

    print("\n==================================================")
    print("Execution Finished Summary:")
    print(f"- Total new articles analyzed: {new_articles_count}")
    print(f"- BASE new positions/orders: {new_entries_count}")
    print(f"- SHADOW new positions/orders: {shadow_entries_count}")
    print_portfolio_banner(compute_portfolio_state(all_positions), label="BASE 종료 시점 요약")
    for cfg in SHADOW_STRATEGIES:
        sid = cfg["id"]
        print_portfolio_banner(compute_portfolio_state(shadow_positions[sid]), label=f"SHADOW:{sid} 종료 요약")
    print("==================================================")


if __name__ == "__main__":
    run_trading_bot()
