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
    PENDING_FILL_DEADLINE_HHMM,
    MAX_POSITION_SLOTS, SLOT_BUDGET, ANALYSIS_BUDGET_SEC,
    SHADOW_SHEET_NAME, SHADOW_STRATEGIES
)
from crawler import fetch_news_list, get_news_content
from db import (
    open_worksheet, fetch_sheet1_state, fetch_all_positions,
    batch_update_position, liquidate_position,
    add_active_position, append_news_records
)
from analyzer import analyze_news_sentiment
from notifier import send_discord_signal, send_discord_sell_alert
from chart import get_stock_indicators, check_market_trend, get_intraday_bars
from market_calendar import get_krx_day, in_entry_session, is_unlisted_closure
from strategy import (
    now_kst, is_pending_fill_window, has_today_trading_bar, evaluate_entry, compute_tp_sl,
    bars_to_check, find_fill_bar, PENDING, ORDERED, HOLDING,
    gap_check, resolve_exit, in_cooldown, compute_portfolio_state, compute_order_qty,
    compute_realized_pnl, KST
)
from dedup import find_duplicate

TIME_FMT = "%Y-%m-%d %H:%M:%S"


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


def _parse_kst(value: str):
    try:
        return datetime.strptime((value or "").strip(), TIME_FMT).replace(tzinfo=KST)
    except ValueError:
        return None


def _cancel_order(sheet, p, now_str, reason, label):
    print(f"   🚫 [{label} 진입 취소] {p['name']}: {reason}")
    batch_update_position(sheet, p["row_num"], {7: "진입취소", 16: now_str, 17: reason})
    p["status"] = "진입취소"


def _confirm_orders(
    sheet,
    all_positions,
    current_kst,
    get_cached_bars,
    get_cached_indicators,
    send_alerts=True,
    label="BASE",
):
    """
    '체결대기' 주문을 주문 시각 이후 처음 시작한 봉의 시가로 체결합니다.
    시세가 약 20분 늦으므로 주문한 실행이 아니라 다음 실행에서 체결가가 정해집니다.
    """
    now_str = current_kst.strftime(TIME_FMT)
    orders = [p for p in all_positions if p["status"] == ORDERED]
    print(f"[{label}] Found {len(orders)} orders waiting for a fill price.")

    for p in orders:
        name = p["name"]
        created_dt = _parse_kst(p["date"])
        order_dt = _parse_kst(p["last_checked"]) or created_dt
        if order_dt is None:
            _cancel_order(sheet, p, now_str, "주문 시각을 읽을 수 없음", label)
            continue

        bars = get_cached_bars(name)
        bar = find_fill_bar(bars, order_dt)
        if bar is None:
            expired = current_kst - order_dt > timedelta(hours=PENDING_MAX_AGE_HOURS)
            day_over = bool(bars) and bars[-1].start.date() > order_dt.date()
            if expired or day_over:
                _cancel_order(sheet, p, now_str, "주문 이후 당일 시세가 없어 체결 불가", label)
            else:
                print(f"   -> {name}: {order_dt:%H:%M:%S} 주문 이후 시세가 아직 없음. 다음 실행에서 확인.")
            continue

        fill_price = bar.open
        sig_price = p["signal_price"]
        fill_gap_pct = (fill_price / sig_price - 1) * 100 if sig_price else 0.0

        # 장외 시그널로 낸 주문은 실제 체결가로 갭을 다시 검사 (정규장 시그널은 시장가 주문이라 검사하지 않음)
        is_overnight = created_dt is not None and created_dt < order_dt
        if is_overnight and sig_price and not gap_check(sig_price, fill_price)[1]:
            _cancel_order(
                sheet, p, now_str,
                f"체결가 갭 이탈 ({bar.start:%H:%M} {fill_price:,.0f}원, {fill_gap_pct:+.2f}%)", label,
            )
            continue

        chart_data = get_cached_indicators(name)
        if not chart_data:
            print(f"   -> {name}: 지표 조회 실패. 다음 실행에서 확인.")
            continue

        portfolio = compute_portfolio_state(all_positions)
        qty, invest_amount = compute_order_qty(fill_price, portfolio["available_cash"], portfolio["active_slots"])
        if qty <= 0:
            _cancel_order(
                sheet, p, now_str,
                f"예수금/슬롯 부족 취소 (가용 {portfolio['available_cash']:,.0f}원, "
                f"슬롯 {portfolio['active_slots']}/{MAX_POSITION_SLOTS})", label,
            )
            continue

        target, stop = compute_tp_sl(fill_price, chart_data["atr"])
        fill_str = bar.start.strftime(TIME_FMT)
        # 체결된 봉부터 감시하도록, 마지막 확인 시각은 체결 직전으로 둡니다.
        cursor_str = (bar.start - timedelta(seconds=1)).strftime(TIME_FMT)
        p.update({
            "date": fill_str, "last_checked": cursor_str, "status": HOLDING, "buy_price": fill_price,
            "target_price": target, "stop_loss": stop, "highest_price": fill_price,
            "qty": qty, "invest_amount": invest_amount,
        })
        portfolio = compute_portfolio_state(all_positions)
        batch_update_position(sheet, p["row_num"], {
            1: fill_str, 4: round(fill_price), 5: target, 6: stop, 7: HOLDING,
            12: round(fill_price), 13: 0.0, 16: cursor_str,
            17: f"체결 (시그널가 대비 {fill_gap_pct:+.2f}%)",
            18: qty, 19: round(invest_amount), 21: portfolio["total_equity"],
        })
        print(
            f"   ✅ [{label} 체결 완료] {name} {bar.start:%H:%M} 봉 시가 {fill_price:,.0f}원 x {qty}주 "
            f"({invest_amount:,.0f}원) | Target: {target:,.0f} | Stop: {stop:,.0f} | "
            f"잔여예수금: {portfolio['available_cash']:,.0f}원"
        )
        if send_alerts and not DRY_RUN:
            send_discord_signal(
                keyword=name,
                title=f"[주문 체결] {name}",
                url="https://finance.naver.com",
                score=7,
                summary=(
                    f"- 주문 시각: {order_dt:%m-%d %H:%M}\n"
                    f"- 체결: {bar.start:%m-%d %H:%M} 봉 시가 {fill_price:,.0f}원 "
                    f"({qty}주 / 총 {invest_amount:,.0f}원)\n"
                    f"- 시그널가 대비: {fill_gap_pct:+.2f}%"
                ),
                keywords=[name, "주문체결", p["track"]],
                buy_price=fill_price,
                target_price=target,
                stop_loss=stop,
                rsi=chart_data["rsi"],
                atr=chart_data["atr"],
                track=p["track"],
                qty=qty,
                invest_amount=invest_amount,
                available_cash=portfolio["available_cash"],
                total_equity=portfolio["total_equity"],
            )


def _resolve_pending_orders(
    sheet,
    all_positions,
    current_kst,
    in_fill_window,
    deadline_str,
    get_cached_bars,
    label="BASE",
):
    """장외 '진입대기' 시그널을 오전 체결창 안에서 검증해 주문('체결대기')을 내거나 취소합니다."""
    now_str = current_kst.strftime(TIME_FMT)
    pending = [p for p in all_positions if p["status"] == PENDING]
    print(f"[{label}] Found {len(pending)} pending orders.")

    for p in pending:
        name = p["name"]
        sig_price = p["signal_price"] or p["buy_price"]
        print(f"\n[{label}] Evaluating pending order: {name} (Signal: {sig_price:,.0f}원)")

        # 1. 생성 시각 기준 최대 보관 시간(주말 포함) 경과 시 만료
        created_dt = _parse_kst(p["date"])
        if created_dt and current_kst - created_dt > timedelta(hours=PENDING_MAX_AGE_HOURS):
            _cancel_order(sheet, p, now_str, "시간초과 만료", label)
            continue

        # 2. 오전 체결창이 지났다면 오후 뒤늦은 고점 추격을 막기 위해 취소
        if not in_fill_window:
            _cancel_order(sheet, p, now_str, f"오전장 체결 시간({deadline_str}) 경과 취소", label)
            continue

        # 3. 당일 시세가 아직 안 들어왔으면 전일 값으로 판단하지 않고 기다림
        today_bars = [b for b in get_cached_bars(name) if b.start.date() == current_kst.date()]
        if not today_bars or not sig_price:
            print(f"   -> {name}: 당일 시세가 아직 없음. 진입대기 유지.")
            continue

        today_open, current_price = today_bars[0].open, today_bars[-1].close
        gap_pct, can_enter = gap_check(sig_price, today_open, fill_price=max(today_open, current_price))
        if not can_enter:
            _cancel_order(
                sheet, p, now_str,
                f"시초가/현재가 갭 이탈 (시초 {gap_pct:+.2f}%, 현재 {(current_price / sig_price - 1) * 100:+.2f}%)", label,
            )
            continue
        if p.get("track") == "B" and current_price <= today_open:
            _cancel_order(
                sheet, p, now_str,
                f"트랙B 시초가 대비 양봉 미확인 ({current_price:,.0f}원 <= 시초가 {today_open:,.0f}원)", label,
            )
            continue

        p["status"], p["last_checked"] = ORDERED, now_str
        batch_update_position(sheet, p["row_num"], {
            7: ORDERED, 16: now_str, 17: f"주문 접수 (시초가 갭 {gap_pct:+.2f}%)",
        })
        print(f"   📝 [{label} 주문 접수] {name} | 시초가 {today_open:,.0f}원 ({gap_pct:+.2f}%) | 체결가는 다음 실행에서 확정")


def _monitor_active_positions(
    sheet,
    active_positions,
    all_positions,
    get_cached_bars,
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

        entry_dt = _parse_kst(pos.get("date"))
        last_bar_dt = _parse_kst(pos.get("last_checked"))
        bars = bars_to_check(get_cached_bars(keyword), entry_dt, last_bar_dt)
        if not bars:
            print("   새로 확정된 봉이 없음. 다음 실행에서 확인.")
            continue

        res = resolve_exit(buy_price, target_price, stop_loss, highest_price, [b[1:5] for b in bars])
        exit_price = res["exit_price"]
        reason = res["reason"]
        new_highest = res["highest"]
        new_stop = res["stop"]
        checked_str = bars[-1].start.strftime(TIME_FMT)
        print(f"   확인한 봉: {bars[0].start:%m-%d %H:%M} ~ {bars[-1].start:%m-%d %H:%M} ({len(bars)}개)")

        updates = {16: checked_str}
        if new_highest > highest_price:
            highest_rate = ((new_highest - buy_price) / buy_price) * 100 if buy_price > 0 else 0.0
            print(f"   🏆 New high recorded for {keyword}: {new_highest:,.0f}원 ({highest_rate:+.2f}%)")
            updates.update({12: round(new_highest), 13: round(highest_rate, 2)})
            pos["highest_price"] = new_highest
            pos["highest_rate"] = highest_rate

        if new_stop > stop_loss:
            print(f"   🛡️ Breakeven ratchet triggered: Stop loss raised to {new_stop:,.0f}원")
            updates.update({6: new_stop, 17: "본절 스탑 활성화"})
            pos["stop_loss"] = new_stop

        if sheet and not DRY_RUN:
            batch_update_position(sheet, row_num, updates)
        pos["last_checked"] = checked_str

        if exit_price is not None:
            is_profit = (reason == "익절")
            return_rate = ((exit_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0.0
            pnl_krw = compute_realized_pnl(buy_price, exit_price, qty) if qty > 0 else None
            exit_str = bars[res["bar_index"]].start.strftime(TIME_FMT)

            pos["status"] = "청산완료"
            pos["close_date"] = exit_str
            pos["close_price"] = exit_price
            pos["pnl_krw"] = pnl_krw

            portfolio = compute_portfolio_state(all_positions)
            pnl_str = f" | 실현손익: {pnl_krw:+,.0f}원" if pnl_krw is not None else ""
            print(
                f"   🔔 [{label} 청산 발동] {keyword} | {exit_str} | Reason: {reason} | "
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
                        close_date=exit_str,
                        close_price=exit_price,
                        reason=reason,
                        return_rate=return_rate,
                        pnl_krw=pnl_krw,
                        account_balance=portfolio["total_equity"] if qty > 0 else None,
                    )
        else:
            print(f"   Holding position: Exit conditions not met. Current stop: {new_stop:,.0f}원")


def run_trading_bot():
    run_started = time.monotonic()
    current_kst = now_kst()
    current_kst_str = current_kst.strftime(TIME_FMT)
    deadline_str = f"{PENDING_FILL_DEADLINE_HHMM[0]:02d}:{PENDING_FILL_DEADLINE_HHMM[1]:02d}"

    # 동일 턴 내 종목별 시세 중복 조회 방지용 메모리 캐시
    chart_cache = {}
    bars_cache = {}

    def get_cached_indicators(kw: str):
        if kw not in chart_cache:
            chart_cache[kw] = get_stock_indicators(kw)
        return chart_cache[kw]

    def get_cached_bars(kw: str):
        if kw not in bars_cache:
            bars_cache[kw] = get_intraday_bars(kw, now_dt=current_kst)
        return bars_cache[kw]

    # 휴장 여부와 개장 시각은 거래소 달력으로, 당일 시세가 들어왔는지는 기준 종목 봉으로 따로 판단
    krx_day = get_krx_day(current_kst.date())
    is_session = in_entry_session(current_kst, krx_day)
    has_today_bar = False
    if is_session:
        ref_bars = get_cached_bars(TARGET_KEYWORDS[0])
        has_today_bar = has_today_trading_bar(ref_bars[-1].start if ref_bars else None, current_kst)

    if not krx_day.is_trading_day:
        session_label = "KRX 휴장일 (신규 진입은 진입대기로 전환)"
    elif not is_session:
        session_label = "장외 시간 (신규 진입은 진입대기로 전환)"
    elif is_unlisted_closure(current_kst, krx_day, has_today_bar):
        is_session = False
        session_label = "달력에 없는 휴장 또는 시세 장애 의심 (당일 시세 없음) -> 장외 모드"
    elif not has_today_bar:
        session_label = "정규장 운영시간, 당일 시세 수신 전 (신규 진입은 진입대기로 전환)"
    else:
        session_label = "정규장 운영시간"
    in_fill_window = is_session and is_pending_fill_window(current_kst)

    print("==================================================")
    print(f"Starting Serverless AI Trading Bot at {current_kst_str} KST")
    print(f"Session Status: {session_label}")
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

    # Phase 0 체결 직후 같은 턴 Phase 1에서 자폭 손절되지 않도록 기존 보유 포지션만 미리 분리
    active_positions = [p for p in all_positions if p["status"] == "보유중"]
    shadow_active_positions = {
        sid: [p for p in rows if p["status"] == "보유중"]
        for sid, rows in shadow_positions.items()
    }

    # --------------------------------------------------
    # ⏳ Phase 0: 접수된 주문의 체결가 확정 + 장외 진입대기 시그널 검증 (BASE + Shadow)
    # --------------------------------------------------
    order_books = []
    if pos_sheet:
        order_books.append((pos_sheet, all_positions, "BASE"))
    if shadow_sheet:
        order_books += [
            (shadow_sheet, shadow_positions[cfg["id"]], f"SHADOW:{cfg['id']}") for cfg in SHADOW_STRATEGIES
        ]
    print("\n==================================================")
    print("⏳ Phase 0: Confirming Fills & Resolving Pending Orders")
    print("==================================================")
    for sheet, rows, label in order_books:
        # 장 마감 무렵 낸 주문은 장외 실행에서 체결가가 정해지므로 시간대와 무관하게 확인
        _confirm_orders(
            sheet, rows, current_kst, get_cached_bars, get_cached_indicators,
            send_alerts=(label == "BASE"), label=label,
        )
        if is_session:
            _resolve_pending_orders(
                sheet, rows, current_kst, in_fill_window, deadline_str, get_cached_bars, label=label,
            )

    # --------------------------------------------------
    # 🔄 Phase 1: 보유 종목 감시 및 청산 (BASE + Shadow)
    # --------------------------------------------------
    print("\n==================================================")
    print("🔄 Phase 1: Monitoring & Liquidating Active Positions")
    print("==================================================")
    _monitor_active_positions(
        pos_sheet, active_positions, all_positions,
        get_cached_bars, send_alerts=True, label="BASE",
    )
    if shadow_sheet:
        for cfg in SHADOW_STRATEGIES:
            sid = cfg["id"]
            _monitor_active_positions(
                shadow_sheet, shadow_active_positions[sid], shadow_positions[sid],
                get_cached_bars, send_alerts=False, label=f"SHADOW:{sid}",
            )

    # --------------------------------------------------
    # 🔄 Phase 2: 신규 종목 탐색 및 진입 (BASE + Shadow 병렬 평가)
    # --------------------------------------------------
    print("\n==================================================")
    print("🔄 Phase 2: Scanning & Entering New Positions")
    print("==================================================")

    # 당일 시세가 없으면 전일 가격으로 정규장 주문을 내지 않고 장외 시그널처럼 다음 실행에서 검증
    is_session = is_session and has_today_bar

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

    out_of_time = False
    for keyword in TARGET_KEYWORDS:
        if out_of_time:
            break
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

            if time.monotonic() - run_started > ANALYSIS_BUDGET_SEC:
                print(f"⏱️ 실행 시간이 {ANALYSIS_BUDGET_SEC // 60}분을 넘어 남은 기사는 다음 실행으로 넘깁니다.")
                out_of_time = True
                break

            print(f"\nProcessing new article: '{title}'")
            print(f"URL: {url_identifier}")

            news_content = ""
            if item["naver_news_link"]:
                news_content = get_news_content(item["naver_news_link"])
            if not news_content:
                news_content = item["snippet"]

            # Gemini AI 분석 (딱 1회 호출 후 BASE 및 모든 Shadow 전략에서 재사용)
            analysis = analyze_news_sentiment(keyword, title, news_content)
            if analysis.get("failed"):
                print("   -> [분석 실패] 기록하지 않고 다음 실행에서 다시 시도합니다.")
                continue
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
                usable_cash, used_slots = portfolio["unreserved_cash"], portfolio["reserved_slots"]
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
                        "status": ORDERED,
                        "date": current_kst_str,
                        "signal_price": current_price,
                    })
                    portfolio = compute_portfolio_state(all_positions)

                    print(
                        f"📝 [BASE 주문 접수 - Track {track}] {keyword} 예상 {current_price:,.0f}원 x {order_qty}주 "
                        f"({invest_amount:,.0f}원) | Target: {target_price:,.0f} | Stop: {stop_loss:,.0f} | "
                        f"미예약 예수금: {portfolio['unreserved_cash']:,.0f}원"
                    )

                    if not DRY_RUN:
                        send_discord_signal(
                            keyword=keyword,
                            title=f"[주문 접수, 체결가는 다음 실행에서 확정] {title}",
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
                            available_cash=portfolio["unreserved_cash"],
                            total_equity=portfolio["total_equity"],
                            price_label="예상가(지연 시세)",
                        )
                        if pos_sheet:
                            add_active_position(
                                sheet=pos_sheet,
                                date_str=current_kst_str,
                                symbol=symbol,
                                name=keyword,
                                buy_price=0.0,
                                target_price=target_price,
                                stop_loss=stop_loss,
                                status=ORDERED,
                                signal_price=current_price,
                                track=track,
                                note="정규장 주문 접수",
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
                    s_qty, s_invest = compute_order_qty(
                        current_price, s_portfolio["unreserved_cash"], s_portfolio["reserved_slots"]
                    )
                    if s_qty <= 0:
                        s_track = None

                if s_track:
                    s_target, s_stop = compute_tp_sl(current_price, atr)
                    if is_session:
                        s_positions.append({
                            "symbol": symbol,
                            "name": keyword,
                            "status": ORDERED,
                            "date": current_kst_str,
                            "signal_price": current_price,
                            "strategy_id": sid,
                        })
                        print(
                            f"   🧪 [SHADOW:{sid} 주문 접수 - Track {s_track}] {keyword} 예상 {current_price:,.0f}원 "
                            f"x {s_qty}주 ({s_invest:,.0f}원)"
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
                                status=ORDERED,
                                signal_price=current_price,
                                track=s_track,
                                note=f"정규장 주문 접수 ({cfg['label']})",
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
