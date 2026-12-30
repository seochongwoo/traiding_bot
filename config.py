import os
import json
from dotenv import load_dotenv

# 로컬 개발 시 .env 파일 로드
load_dotenv()

# API Keys & Credentials
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# Discord Webhooks (단일 DISCORD_WEBHOOK_URL 환경변수도 호환)
DISCORD_WEBHOOK_GENERAL = os.getenv("DISCORD_WEBHOOK_GENERAL") or os.getenv("DISCORD_WEBHOOK_URL")
DISCORD_WEBHOOK_SELL = os.getenv("DISCORD_WEBHOOK_SELL") or os.getenv("DISCORD_WEBHOOK_URL")
GOOGLE_SPREADSHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID")

# 구글 서비스 계정 JSON 파싱
GOOGLE_SERVICE_ACCOUNT_RAW = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
GOOGLE_SERVICE_ACCOUNT_INFO = None

if GOOGLE_SERVICE_ACCOUNT_RAW:
    try:
        GOOGLE_SERVICE_ACCOUNT_INFO = json.loads(GOOGLE_SERVICE_ACCOUNT_RAW)
    except Exception as e:
        print(f"Warning: Failed to parse GOOGLE_SERVICE_ACCOUNT_JSON: {e}")

# 트레이딩 봇 상세 설정
TARGET_KEYWORDS = [
    "삼성전자", "SK하이닉스", "LG에너지솔루션", "삼성바이오로직스", "현대차",
    "GS건설", "신한지주", "KB금융"
]
SIGNAL_THRESHOLD = 7
MAX_NEWS_PER_KEYWORD = 5  # 실행당 각 키워드별 탐색할 최신 뉴스 개수

# 키워드 매칭 필터용 동의어 사전 (제목에 이 단어 중 하나라도 포함되어야 AI 분석을 실행함)
KEYWORD_SYNONYMS = {
    "삼성전자": ["삼성전자", "삼성", "삼전"],
    "SK하이닉스": ["SK하이닉스", "하이닉스", "하닉"],
    "LG에너지솔루션": ["LG에너지솔루션", "LG엔솔", "엔솔"],
    "삼성바이오로직스": ["삼성바이오로직스", "삼바", "삼성바이오"],
    "현대차": ["현대차", "현대자동차", "현대"],
    "GS건설": ["GS건설", "지에스건설", "자이"],
    "신한지주": ["신한지주", "신한금융", "신한은행"],
    "KB금융": ["KB금융", "KB금융지주", "국민은행", "KB국민"],
}

# 야후 파이낸스 Ticker 매핑 사전
TICKER_MAP = {
    "삼성전자": "005930.KS",
    "SK하이닉스": "000660.KS",
    "LG에너지솔루션": "373220.KS",
    "삼성바이오로직스": "207940.KS",
    "현대차": "005380.KS",
    "GS건설": "006360.KS",
    "신한지주": "055550.KS",
    "KB금융": "105560.KS",
}

# 설거지(고점 물림) 방지 필터 설정값
RSI_HIGH_LIMIT = 75
DISPARITY_LIMIT = 120

# 신규 매수 필터 설정값 (구버전 단일 필터 - 현재 진입 로직에서는 사용하지 않음)
RSI_BUY_LIMIT = 50

# 실행 모드 (python main.py --dry-run 시 시트/디스코드 쓰기 생략)
DRY_RUN = os.getenv("DRY_RUN") == "1"

# 정규장 시간 (KST) - 이 시간 밖의 시그널은 '진입대기'로 기록 후 다음 정규장에서 체결 판단
MARKET_OPEN_HHMM = (9, 0)
MARKET_ENTRY_CUTOFF_HHMM = (15, 20)
MARKET_CLOSE_HHMM = (15, 30)           # 거래소 달력을 못 쓸 때만 사용하는 기본 폐장 시각
ENTRY_CUTOFF_BEFORE_CLOSE_MIN = 10     # 폐장 이 시간 전부터는 장외로 취급
NO_DATA_CLOSURE_MIN = 60               # 개장 후 이 시간이 지나도 당일 시세가 없으면 임시 휴장으로 간주

# 시세 지연 대응 (야후 KRX 시세는 약 20분 늦음)
BAR_MINUTES = 5
BAR_SETTLE_MIN = 30                    # 봉이 끝나고 이 시간이 지나야 고가/저가가 확정된 것으로 봄

# 실행 시간 관리 (GitHub Actions 제한 20분)
GEMINI_TIMEOUT_SEC = 60                # 1회 요청 최대 대기 (라이브러리 기본값은 600초)
ANALYSIS_BUDGET_SEC = 12 * 60          # 실행 시작 후 이 시간이 지나면 새 기사 분석을 멈추고 다음 실행으로 넘김
PENDING_FILL_DEADLINE_HHMM = (11, 30)  # GitHub Actions 오전 큐 지연 대응 (09:00~11:30 체결 허용, 가격 갭 필터 병행)
PENDING_MAX_AGE_HOURS = 96             # 주말 포함 대기주문 최대 보관 시간 (첫 정규장 마감 경과 시 만료)
MIN_GAP_PCT = -1.0                     # 시그널가 대비 시초가 갭하락이 이 값 미만이면 진입취소 (칼날 잡기 방지)
MAX_GAP_UP_PCT = 3.0                   # 시그널가 대비 시초가/체결가 갭상승이 이 값 초과면 진입취소

# 트랙 A: 호재 모멘텀 돌파
MOMENTUM_SCORE_MIN = 7
MOMENTUM_RSI_MAX = 65
MOMENTUM_DISPARITY_MAX = 115

# 트랙 B: 과매도 눌림목 역발상 (강한 호재 + 정규장 체결 시 당일 양봉 반등 확인 필수)
CONTRARIAN_RSI_MAX = 35
CONTRARIAN_SCORE_MIN = 6

# 리스크 관리 (목표가 +3.0~4.0% 현실화, +2.0% 도달 시 본절 스탑 가동)
TARGET_PCT_MIN, TARGET_PCT_MAX = 3.0, 4.0
STOP_PCT_MIN, STOP_PCT_MAX = 1.8, 2.5
BREAKEVEN_TRIGGER_PCT = 2.0   # 최고 수익률이 이 값 이상이면 손절가를 본절로 상향
BREAKEVEN_STOP_MULT = 1.003   # 본절 + 수수료
REENTRY_COOLDOWN_HOURS = 24

# 중복 기사 제거
DEDUP_JACCARD = 0.4
DEDUP_WINDOW_HOURS = 12

# 가상 계좌 (Paper Trading Portfolio) 설정 — 초기 원금 2,000만원 / 5슬롯 균등 배분
INITIAL_CAPITAL = 20_000_000          # 초기 가상 원금 (2,000만원)
MAX_POSITION_SLOTS = 5                # 최대 동시 보유 종목 수 (5종목)
SLOT_BUDGET = INITIAL_CAPITAL // MAX_POSITION_SLOTS  # 종목당 1회 최대 매수 한도 (400만원)
FEE_TAX_RATE = 0.002                  # 매도 시 수수료+제세금율 (약 0.20%)

# 병렬 실험(Shadow Trading) 설정 — 추가 API 호출 없이 동일 뉴스/지표 결과를 독립 가상계좌에 동시 기록
# Active_Positions는 기존 BASE(양지수, A>=7, B>=6) 그대로 유지
SHADOW_SHEET_NAME = "Shadow_Positions"
SHADOW_STRATEGIES = [
    {
        "id": "MOM6",
        "label": "양지수+트랙A>=6+트랙B>=6",
        "momentum_score_min": 6,
        "use_track_b": True,
    },
    {
        "id": "MOM6_NO_B",
        "label": "양지수+트랙A>=6(트랙B제외)",
        "momentum_score_min": 6,
        "use_track_b": False,
    },
    {
        "id": "MOM6_RSI55",
        "label": "양지수+트랙A>=6+RSI<=55(트랙B제외)",
        "momentum_score_min": 6,
        "use_track_b": False,
        "momentum_rsi_max": 55,
    },
]
