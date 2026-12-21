import gspread
from config import GOOGLE_SERVICE_ACCOUNT_INFO, GOOGLE_SPREADSHEET_ID

def get_sheets_client():
    """
    구글 서비스 계정 자격 증명을 바탕으로 gspread 클라이언트를 반환합니다.
    """
    if not GOOGLE_SERVICE_ACCOUNT_INFO:
        print("Warning: GOOGLE_SERVICE_ACCOUNT_JSON env var is missing.")
        return None
        
    try:
        gc = gspread.service_account_from_dict(GOOGLE_SERVICE_ACCOUNT_INFO)
        return gc
    except Exception as e:
        print(f"Exception during Google sheets authentication: {e}")
        return None

def open_worksheet(tab_name: str):
    """
    설정된 GOOGLE_SPREADSHEET_ID와 워크시트 탭 이름을 사용하여 구글 시트 탭을 엽니다.
    해당 탭이 존재하지 않으면 새로 생성하고 기본 헤더를 초기화합니다.
    """
    gc = get_sheets_client()
    if not gc:
        return None
        
    if not GOOGLE_SPREADSHEET_ID:
        print("Warning: GOOGLE_SPREADSHEET_ID env var is missing.")
        return None
        
    try:
        sh = gc.open_by_key(GOOGLE_SPREADSHEET_ID)
        
        # 탭 열기 시도, 없으면 추가
        try:
            sheet = sh.worksheet(tab_name)
        except gspread.exceptions.WorksheetNotFound:
            print(f"Worksheet '{tab_name}' not found. Creating a new one...")
            sheet = sh.add_worksheet(title=tab_name, rows="1000", cols="25")
        
        # 비어있으면 헤더 작성
        row1 = sheet.row_values(1)
        if not row1:
            if tab_name == "시트1":
                headers = [
                    "일시", "검색 키워드", "뉴스 제목", "URL", "AI 스코어", 
                    "AI 요약", "주요 키워드", "RSI", "이격도", "MACD 상태", 
                    "진입가기준", "진입여부", "1일후수익률", "3일후수익률", "5일후수익률", "최종결과"
                ]
            elif tab_name == "Active_Positions":
                headers = [
                    "진입일자", "종목코드", "종목명", "매수가", "목표가", 
                    "손절가", "상태", "청산일자", "청산가", "청산사유", 
                    "수익률(%)", "최고가도달", "최고가도달률(%)",
                    "시그널가", "진입트랙", "최종점검시각", "비고",
                    "매수수량", "매수금액", "실현손익(원)", "계좌잔고(원)"
                ]
            elif tab_name == "Shadow_Positions":
                headers = [
                    "진입일자", "종목코드", "종목명", "매수가", "목표가", 
                    "손절가", "상태", "청산일자", "청산가", "청산사유", 
                    "수익률(%)", "최고가도달", "최고가도달률(%)",
                    "시그널가", "진입트랙", "최종점검시각", "비고",
                    "매수수량", "매수금액", "실현손익(원)", "계좌잔고(원)",
                    "전략ID"
                ]
            else:
                headers = []
                
            if headers:
                sheet.append_row(headers)
            
        return sheet
    except Exception as e:
        print(f"Exception while opening spreadsheet tab '{tab_name}': {e}")
        return None

def fetch_existing_urls(sheet) -> set:
    """
    시트1 탭의 4번째 열(URL)에 기록된 기존 URL 목록을 수집하여 반환합니다.
    """
    if not sheet:
        return set()
        
    try:
        urls = sheet.col_values(4)
        if len(urls) <= 1:
            return set()
        return set(urls[1:])
    except Exception as e:
        print(f"Exception while fetching existing URLs: {e}")
        return set()

def fetch_sheet1_state(sheet, hours: int = 12):
    """
    시트1 전체를 단 1회만 읽어서 (existing_urls: set, recent_titles_by_kw: dict)를 동시에 반환합니다.
    키워드별로 시트1 전체를 5~6회 반복 다운로드하던 API 병목을 제거합니다.
    """
    existing_urls = set()
    recent_titles_by_kw = {}
    if not sheet:
        return existing_urls, recent_titles_by_kw

    try:
        from datetime import datetime, timedelta, timezone
        kst = timezone(timedelta(hours=9))
        cutoff = datetime.now(timezone.utc).astimezone(kst) - timedelta(hours=hours)
        all_vals = sheet.get_all_values()
        if len(all_vals) <= 1:
            return existing_urls, recent_titles_by_kw

        for row in all_vals[1:]:
            if len(row) >= 4 and row[3].strip():
                existing_urls.add(row[3].strip())

        for row in reversed(all_vals[1:]):
            if len(row) < 3:
                continue
            date_str = row[0].strip()
            kw = row[1].strip()
            title = row[2].strip()
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=kst)
                if dt < cutoff:
                    break
                recent_titles_by_kw.setdefault(kw, []).append(title)
            except ValueError:
                continue

        return existing_urls, recent_titles_by_kw
    except Exception as e:
        print(f"Warning: Failed to fetch sheet1 state in one pass: {e}")
        return existing_urls, recent_titles_by_kw

def append_news_record(sheet, datetime_str: str, keyword: str, title: str, url: str, score: int, 
                       summary: str, keywords: list, rsi=None, disparity=None, macd_dead_cross=None, 
                       entry_price=None, entry_yn: str = "N") -> bool:
    """
    분석 완료된 뉴스 한 건과 보조지표, 진입기준가 및 진입여부 데이터를 시트1 스프레드시트 탭에 행으로 추가합니다.
    """
    if not sheet:
        return False
        
    try:
        keywords_str = ", ".join(keywords) if isinstance(keywords, list) else str(keywords)
        
        # 보조지표 포맷팅
        rsi_val = round(rsi, 2) if rsi is not None else ""
        disparity_val = round(disparity, 2) if disparity is not None else ""
        macd_val = "데드크로스(하락)" if macd_dead_cross is True else ("골든크로스(상승)" if macd_dead_cross is False else "")
        entry_price_val = round(entry_price, 2) if entry_price is not None else ""
        
        # 진입가기준(Col 11) 및 진입여부(Col 12) 추가, 1일/3일/5일 수익률(Col 13-15) 및 최종결과(Col 16)는 빈칸 설정
        row = [
            datetime_str, keyword, title, url, score, 
            summary, keywords_str, rsi_val, disparity_val, macd_val, 
            entry_price_val, entry_yn, "", "", "", ""
        ]
        sheet.append_row(row)
        return True
    except Exception as e:
        print(f"Exception while appending news record to sheet: {e}")
        return False

def col_to_letter(col_idx: int) -> str:
    """1-indexed 열 번호를 Excel 열 문자(A, B, ..., Z, AA, AB...)로 변환합니다."""
    result = ""
    while col_idx > 0:
        col_idx, remainder = divmod(col_idx - 1, 26)
        result = chr(65 + remainder) + result
    return result

def batch_update_position(sheet, row_num: int, col_dict: dict) -> bool:
    """
    한 행의 여러 열을 단 1회의 Google Sheets API 호출로 업데이트합니다.
    col_dict: {열번호(1-indexed): 값}
    """
    if not sheet or not col_dict:
        return False
    try:
        data = []
        for col_idx, val in col_dict.items():
            col_letter = col_to_letter(col_idx)
            cell_range = f"{col_letter}{row_num}"
            data.append({"range": cell_range, "values": [[val]]})
        sheet.batch_update(data)
        return True
    except Exception as e:
        print(f"Exception during batch_update_position at row {row_num}: {e}")
        return False

def append_news_records(sheet, rows: list) -> bool:
    """
    여러 건의 뉴스 분석 레코드를 단 1회의 호출로 스프레드시트에 추가합니다.
    """
    if not sheet or not rows:
        return False
    try:
        sheet.append_rows(rows)
        return True
    except Exception as e:
        print(f"Exception while append_news_records: {e}")
        return False

def fetch_recent_titles(sheet, keyword: str, hours: int = 12) -> list:
    """
    시트1에서 최근 N시간 내에 수집된 해당 키워드의 뉴스 제목 목록을 반환합니다 (의미 중복 필터링용).
    """
    _, recent_by_kw = fetch_sheet1_state(sheet, hours=hours)
    return recent_by_kw.get(keyword, [])

def _safe_float(val: str, default=0.0):
    val_s = val.strip().replace(",", "") if val else ""
    if not val_s:
        return default
    try:
        return float(val_s)
    except ValueError:
        return default

def _safe_int(val: str, default=0):
    val_s = val.strip().replace(",", "") if val else ""
    if not val_s:
        return default
    try:
        return int(float(val_s))
    except ValueError:
        return default

def fetch_all_positions(sheet) -> list:
    """
    Active_Positions 탭에서 모든 행(상태 무관)을 가져옵니다.
    진입대기, 보유중, 청산완료를 모두 포함하여 쿨다운, 대기 주문 체결, 가상 계좌 계산에 활용합니다.
    """
    positions = []
    if not sheet:
        return positions
    try:
        all_rows = sheet.get_all_values()
        if len(all_rows) <= 1:
            return positions
        for idx, row in enumerate(all_rows[1:], start=2):
            while len(row) < 22:
                row.append("")
            positions.append({
                "row_num": idx,
                "date": row[0].strip(),
                "symbol": row[1].strip(),
                "name": row[2].strip(),
                "buy_price": _safe_float(row[3], 0.0),
                "target_price": _safe_float(row[4], 0.0),
                "stop_loss": _safe_float(row[5], 0.0),
                "status": row[6].strip(),
                "close_date": row[7].strip(),
                "close_price": _safe_float(row[8], 0.0),
                "reason": row[9].strip(),
                "return_rate": _safe_float(row[10], 0.0),
                "highest_price": _safe_float(row[11], 0.0),
                "highest_rate": _safe_float(row[12], 0.0),
                "signal_price": _safe_float(row[13], 0.0),
                "track": row[14].strip(),
                "last_checked": row[15].strip(),
                "note": row[16].strip(),
                "qty": _safe_int(row[17], 0),
                "invest_amount": _safe_float(row[18], 0.0),
                "pnl_krw": _safe_float(row[19], None),
                "account_balance": _safe_float(row[20], None),
                "strategy_id": row[21].strip(),
            })
        return positions
    except Exception as e:
        print(f"Exception while fetching all positions: {e}")
        return positions

def fetch_active_positions(sheet) -> list:
    """
    Active_Positions 탭에서 현재 '보유중' 상태인 종목 리스트를 가져옵니다.
    """
    all_pos = fetch_all_positions(sheet)
    return [p for p in all_pos if p["status"] == "보유중"]

def liquidate_position(
    sheet,
    row_num: int,
    close_date: str,
    close_price: float,
    reason: str,
    return_rate: float,
    pnl_krw: float = None,
    account_balance: float = None,
) -> bool:
    """
    포지션 청산 시 관련 정보(실현손익, 계좌잔고 포함)를 단 1회의 batch_update로 입력하고 상태를 '청산완료'로 변경합니다.
    """
    update_dict = {
        7: "청산완료",
        8: close_date,
        9: round(close_price),
        10: reason,
        11: round(return_rate, 2),
        16: close_date,
    }
    if pnl_krw is not None:
        update_dict[20] = round(pnl_krw)
    if account_balance is not None:
        update_dict[21] = round(account_balance)
    return batch_update_position(sheet, row_num, update_dict)

def update_position_highest(sheet, row_num: int, highest_price: float, highest_rate: float, last_checked: str = "") -> bool:
    """
    최고가 및 최고가도달률을 업데이트합니다.
    """
    update_data = {
        12: round(highest_price),
        13: round(highest_rate, 2)
    }
    if last_checked:
        update_data[16] = last_checked
    return batch_update_position(sheet, row_num, update_data)

def add_active_position(
    sheet,
    date_str: str,
    symbol: str,
    name: str,
    buy_price: float,
    target_price: float,
    stop_loss: float,
    status: str = "보유중",
    signal_price: float = 0.0,
    track: str = "A",
    note: str = "",
    qty: int = 0,
    invest_amount: float = 0.0,
    account_balance: float = None,
    strategy_id: str = "",
) -> bool:
    """
    새로 진입/대기하는 종목 정보를 Active_Positions(21컬럼) 또는 Shadow_Positions(22컬럼) 탭에 행으로 추가합니다.
    """
    if not sheet:
        return False
    try:
        # 21(+1)개 컬럼 매핑:
        # 1:진입일자 | 2:종목코드 | 3:종목명 | 4:매수가 | 5:목표가 | 6:손절가 | 7:상태 | 8:청산일자 | 9:청산가 | 10:청산사유
        # 11:수익률(%) | 12:최고가도달 | 13:최고가도달률(%) | 14:시그널가 | 15:진입트랙 | 16:최종점검시각 | 17:비고
        # 18:매수수량 | 19:매수금액 | 20:실현손익(원) | 21:계좌잔고(원) | (22:전략ID)
        hp = buy_price if status == "보유중" else 0.0
        row = [
            date_str,
            symbol,
            name,
            round(buy_price) if buy_price else "",
            round(target_price) if target_price else "",
            round(stop_loss) if stop_loss else "",
            status,
            "",
            "",
            "",
            "",
            round(hp) if hp else "",
            0.0 if status == "보유중" else "",
            round(signal_price) if signal_price else round(buy_price),
            track,
            date_str,
            note,
            qty if qty > 0 else "",
            round(invest_amount) if invest_amount > 0 else "",
            "",
            round(account_balance) if account_balance is not None else "",
        ]
        if strategy_id:
            row.append(strategy_id)
        sheet.append_row(row)
        return True
    except Exception as e:
        print(f"Exception while adding active position to sheet: {e}")
        return False

if __name__ == "__main__":
    # 로컬 개발 환경에서 스프레드시트 탭 분리 연동 테스트
    print("Testing spreadsheet multi-tab connection...")
    news_sheet = open_worksheet("시트1")
    pos_sheet = open_worksheet("Active_Positions")
    
    if news_sheet and pos_sheet:
        print("Success! Both 시트1 and Active_Positions tabs are configured.")
        active_pos = fetch_active_positions(pos_sheet)
        print(f"Current active positions count: {len(active_pos)}")
        for pos in active_pos:
            print(pos)
    else:
        print("Failed to open sheets. Please check authorization or spreadsheet ID.")
