# ================== IMPORT ==================
import asyncio
import datetime
import io
import os
import random
import sqlite3
import time
from threading import Thread

import discord
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.font_manager as fm
from discord.ext import commands, tasks
from flask import Flask, jsonify

# ── 한글 폰트 설정 (차트에 한글이 깨져 나오는 문제 방지) ──
_KOREAN_FONT_CANDIDATES = ["Malgun Gothic", "NanumGothic", "AppleGothic", "NanumBarunGothic", "Noto Sans CJK KR"]

def _setup_korean_font() -> str | None:
    available = {f.name for f in fm.fontManager.ttflist}
    for name in _KOREAN_FONT_CANDIDATES:
        if name in available:
            matplotlib.rcParams["font.family"] = name
            matplotlib.rcParams["axes.unicode_minus"] = False
            return name
    matplotlib.rcParams["axes.unicode_minus"] = False
    return None

_KOREAN_FONT = _setup_korean_font()
if not _KOREAN_FONT:
    print("[차트] ⚠️ 한글 폰트를 찾지 못했습니다. 차트의 한글(종목명 등)이 □□□로 깨져 보일 수 있습니다. "
          "리눅스 배포 환경이라면 `apt-get install -y fonts-nanum` 을 Dockerfile/빌드 스크립트에 추가하고 재배포하세요.")

# ================== CONFIG ==================
TOKEN           = os.getenv("TOKEN")
DAILY_MONEY     = 500_000
SALARY_AMOUNT   = 100_000
SALARY_COOLDOWN = 10
MAX_AMOUNT      = 10_000_000_000

OWNER_IDS: set[int] = {
    int(x.strip())
    for x in os.getenv("OWNER_ID", "").split(",")
    if x.strip().isdigit()
}

def is_owner(uid: int) -> bool:
    return uid in OWNER_IDS

salary_cd: dict[int, float] = {}

# ⚠️ 수정: init_db()와 restore_default_stocks() 두 곳에 같은 딕셔너리가 중복 정의되어 있어서
#    한쪽만 수정하면 서로 값이 어긋날 위험이 있었습니다. 상수 하나로 통합했습니다.
DEFAULT_STOCKS = {
    "Pollux전자": (10_000, 1_000, 100_000),
    "Qua게임즈":  (50_000, 5_000, 500_000),
    "냥냥코인":   (1_000,  100,   10_000),
    "디코테크":   (75_000, 7_500, 750_000),
    "Render엔터": (30_000, 3_000, 300_000),
}

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ================== KEEP ALIVE ==================
app = Flask(__name__)

@app.route("/")
def home(): return "Economy & Stock Bot - ONLINE", 200

@app.route("/ping")
def ping():
    return jsonify({
        "status": "alive",
        "timestamp": datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
    })

@app.route("/health")
def health(): return "OK", 200

def keep_alive():
    port = int(os.environ.get("PORT", 10000))
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False),
        daemon=True
    ).start()

# ================== DB ==================
# ⚠️ 수정: 상대경로 "economy_stock.db" 그대로 두면 Render/Railway 등 컨테이너 환경에서
#    재배포·재시작 시 파일시스템이 초기화되어 경제/주식 데이터가 통째로 날아갈 수 있습니다.
#    DB_PATH 환경변수로 영구 디스크 경로를 지정할 수 있게 하고, 없으면 기존과 동일하게 동작합니다.
_DB_DEFAULT = "/app/data/economy_stock.db"
DB_PATH = os.getenv("DB_PATH", _DB_DEFAULT)
_db_dir = os.path.dirname(DB_PATH)
if _db_dir and not os.path.exists(_db_dir):
    try:
        os.makedirs(_db_dir, exist_ok=True)
        print(f"[DB] 디렉토리 생성: {_db_dir}")
    except Exception:
        DB_PATH = "economy_stock.db"  # 영구 디스크가 없으면 로컬 경로로 폴백

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
cur = conn.cursor()

def init_db():
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS economy (
        uid        INTEGER PRIMARY KEY,
        money      INTEGER DEFAULT 0,
        last_daily INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS stocks (
        name       TEXT PRIMARY KEY,
        price      INTEGER,
        min_price  INTEGER DEFAULT 1,
        max_price  INTEGER DEFAULT 10000000000,
        volume     INTEGER DEFAULT 0,
        high_price INTEGER DEFAULT 0,
        low_price  INTEGER DEFAULT 10000000000,
        change_pct REAL DEFAULT 0.0
    );
    CREATE TABLE IF NOT EXISTS portfolio (
        uid       INTEGER,
        stock     TEXT,
        amount    INTEGER,
        buy_price INTEGER,
        PRIMARY KEY (uid, stock)
    );
    CREATE TABLE IF NOT EXISTS stock_history (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT,
        price       INTEGER,
        volume      INTEGER DEFAULT 0,
        change_pct  REAL DEFAULT 0.0,
        recorded_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS admin_logs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id   INTEGER,
        target_id  INTEGER,
        action     TEXT,
        amount     INTEGER,
        created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS economic_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        event_text TEXT,
        created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS game_stats (
        uid      INTEGER PRIMARY KEY,
        ttt_win  INTEGER DEFAULT 0,
        ttt_lose INTEGER DEFAULT 0,
        ttt_draw INTEGER DEFAULT 0,
        ttt_earn INTEGER DEFAULT 0
    );
    """)
    conn.commit()

    # 마이그레이션 (기존 DB 호환)
    _safe_alter("stocks", "min_price", "INTEGER DEFAULT 1")
    _safe_alter("stocks", "max_price", "INTEGER DEFAULT 10000000000")
    _safe_alter("stocks", "volume", "INTEGER DEFAULT 0")
    _safe_alter("stocks", "high_price", "INTEGER DEFAULT 0")
    _safe_alter("stocks", "low_price", "INTEGER DEFAULT 10000000000")
    _safe_alter("stocks", "change_pct", "REAL DEFAULT 0.0")
    _safe_alter("stock_history", "volume", "INTEGER DEFAULT 0")
    _safe_alter("stock_history", "change_pct", "REAL DEFAULT 0.0")

    # 기본 주식 데이터
    for name, (price, min_p, max_p) in DEFAULT_STOCKS.items():
        cur.execute("""
            INSERT OR IGNORE INTO stocks
            (name, price, min_price, max_price, high_price, low_price)
            VALUES (?,?,?,?,?,?)
        """, (name, price, min_p, max_p, price, price))
        cur.execute("SELECT COUNT(*) FROM stock_history WHERE name=?", (name,))
        if cur.fetchone()[0] == 0:
            cur.execute("""
                INSERT INTO stock_history (name, price, volume, change_pct, recorded_at)
                VALUES (?,?,0,0.0,?)
            """, (name, price, int(time.time())))
    conn.commit()

def _safe_alter(table: str, col: str, col_def: str):
    try:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
        conn.commit()
    except Exception:
        pass

# ================== EMBED HELPERS ==================
C = {
    "gold":   0xF1C40F, "green":  0x2ECC71, "red":    0xE74C3C,
    "blue":   0x3498DB, "purple": 0x9B59B6, "orange": 0xE67E22,
    "brand":  0x5865F2, "pink":   0xEB459E, "dark":   0x2B2D31,
    "teal":   0x1ABC9C,
}

def _e(title: str, desc: str = "", color: int = 0x5865F2, footer: str = "경제·주식 시스템") -> discord.Embed:
    e = discord.Embed(title=title, description=desc, color=color,
                      timestamp=datetime.datetime.utcnow())
    e.set_footer(text=footer)
    return e

def ok(t, d=""):  return _e(f"✅  {t}", d, C["green"])
def err(t, d=""): return _e(f"❌  {t}", d, C["red"])

# ================== ADMIN HELPERS ==================
def admin_deny_embed():
    return _e("🚫  권한 없음", "이 명령어는 **봇 오너**만 사용할 수 있습니다.", C["red"], "관리자 시스템")

def write_log(admin_id: int, target_id, action: str, amount=None):
    cur.execute(
        "INSERT INTO admin_logs (admin_id, target_id, action, amount, created_at) VALUES (?,?,?,?,?)",
        (admin_id, target_id, action, amount, int(time.time()))
    )
    conn.commit()
    print(f"[관리자] {action} | admin={admin_id} target={target_id} amount={amount}")

# ================== ECONOMY FUNCTIONS ==================
def eco_get(uid: int) -> int:
    cur.execute("SELECT money FROM economy WHERE uid=?", (uid,))
    r = cur.fetchone()
    return r[0] if r else 0

def eco_set(uid: int, amount: int):
    cur.execute("""
        INSERT INTO economy (uid, money) VALUES (?,?)
        ON CONFLICT(uid) DO UPDATE SET money=excluded.money
    """, (uid, max(0, amount)))
    conn.commit()

def eco_add(uid: int, amount: int): eco_set(uid, eco_get(uid) + amount)
def eco_sub(uid: int, amount: int): eco_set(uid, eco_get(uid) - amount)

def eco_get_daily(uid: int) -> int:
    cur.execute("SELECT last_daily FROM economy WHERE uid=?", (uid,))
    r = cur.fetchone()
    return r[0] if r else 0

def eco_set_daily(uid: int, ts: int):
    cur.execute("""
        INSERT INTO economy (uid, last_daily) VALUES (?,?)
        ON CONFLICT(uid) DO UPDATE SET last_daily=excluded.last_daily
    """, (uid, ts))
    conn.commit()

# ================== GAME STATS ==================
def gstat_update(uid: int, result: str, earn: int = 0):
    col = {"win": "ttt_win", "lose": "ttt_lose", "draw": "ttt_draw"}.get(result, "ttt_draw")
    cur.execute(f"""
        INSERT INTO game_stats (uid, {col}, ttt_earn) VALUES (?,1,?)
        ON CONFLICT(uid) DO UPDATE SET {col}={col}+1, ttt_earn=ttt_earn+excluded.ttt_earn
    """, (uid, earn))
    conn.commit()

def gstat_get(uid: int) -> dict:
    cur.execute("SELECT ttt_win, ttt_lose, ttt_draw, ttt_earn FROM game_stats WHERE uid=?", (uid,))
    r = cur.fetchone()
    return {"win": r[0], "lose": r[1], "draw": r[2], "earn": r[3]} if r else {"win":0,"lose":0,"draw":0,"earn":0}

# ================== STOCK FUNCTIONS ==================
def stock_price(name: str):
    cur.execute("SELECT price FROM stocks WHERE name=?", (name,))
    r = cur.fetchone()
    return r[0] if r else None

def stock_get_all() -> list[dict]:
    cur.execute("SELECT name, price, change_pct, volume, high_price, low_price, min_price, max_price FROM stocks ORDER BY name")
    cols = ["name","price","change_pct","volume","high_price","low_price","min_price","max_price"]
    return [dict(zip(cols, row)) for row in cur.fetchall()]

def stock_set_price(name: str, price: int, change_pct: float = 0.0):
    cur.execute("SELECT high_price, low_price, min_price, max_price FROM stocks WHERE name=?", (name,))
    row = cur.fetchone()
    if not row: return
    high, low, min_p, max_p = row
    min_p = max(1, min_p)              # ⚠️ 0원 이하로 떨어지는 것 방지 (무료 매수 악용 & 0으로 나누기 오류 차단)
    max_p = max(max_p, min_p + 1)
    price = max(min_p, min(max_p, price))
    cur.execute("""
        UPDATE stocks SET price=?, high_price=?, low_price=?, change_pct=?
        WHERE name=?
    """, (price, max(high, price), min(low, price), round(change_pct, 2), name))
    conn.commit()

def portfolio_get(uid: int, stock: str) -> tuple[int, int]:
    cur.execute("SELECT amount, buy_price FROM portfolio WHERE uid=? AND stock=?", (uid, stock))
    r = cur.fetchone()
    return (r[0], r[1]) if r else (0, 0)

def portfolio_all(uid: int) -> list[dict]:
    cur.execute("SELECT stock, amount, buy_price FROM portfolio WHERE uid=? ORDER BY stock", (uid,))
    return [{"stock": r[0], "amount": r[1], "buy_price": r[2]} for r in cur.fetchall()]

def stock_buy(uid: int, stock: str, amount: int) -> tuple[bool, str | int]:
    price = stock_price(stock)
    if price is None or price <= 0: return False, "현재 거래할 수 없는 종목입니다."
    total = price * amount
    if eco_get(uid) < total: return False, f"잔액 부족 (필요: `{total:,}원`, 보유: `{eco_get(uid):,}원`)"
    eco_sub(uid, total)
    owned, avg = portfolio_get(uid, stock)
    new_amount = owned + amount
    new_avg = price if owned == 0 else int((owned * avg + amount * price) / new_amount)
    cur.execute("INSERT OR REPLACE INTO portfolio VALUES (?,?,?,?)", (uid, stock, new_amount, new_avg))
    conn.commit()
    return True, total

def stock_sell(uid: int, stock: str, amount: int) -> tuple[bool, str | int]:
    owned, _ = portfolio_get(uid, stock)
    if owned < amount: return False, f"보유 수량 부족 (보유: `{owned}주`)"
    price = stock_price(stock)
    total = price * amount
    eco_add(uid, total)
    remain = owned - amount
    if remain <= 0:
        cur.execute("DELETE FROM portfolio WHERE uid=? AND stock=?", (uid, stock))
    else:
        cur.execute("UPDATE portfolio SET amount=? WHERE uid=? AND stock=?", (remain, uid, stock))
    conn.commit()
    return True, total

def stock_sell_all(uid: int, stock: str) -> tuple[bool, str | int]:
    owned, _ = portfolio_get(uid, stock)
    if owned <= 0: return False, "보유 주식이 없습니다."
    return stock_sell(uid, stock, owned)

def restore_default_stocks():
    for name, (price, min_p, max_p) in DEFAULT_STOCKS.items():
        cur.execute("""
            INSERT OR IGNORE INTO stocks (name, price, min_price, max_price, high_price, low_price)
            VALUES (?,?,?,?,?,?)
        """, (name, price, min_p, max_p, price, price))
        cur.execute("SELECT COUNT(*) FROM stock_history WHERE name=?", (name,))
        if cur.fetchone()[0] == 0:
            cur.execute("INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,0,0.0,?)",
                        (name, price, int(time.time())))
    conn.commit()

# ================== 경제 이벤트 ==================
ECONOMIC_EVENTS = [
    {"text": "📉 **경기 침체 발생!** 모든 주식이 하락세를 보입니다.", "pct": (-5.0, -1.0), "all": True},
    {"text": "🚀 **AI 산업 호황!** 기술주가 급등합니다.",             "pct": (3.0, 10.0),  "all": False},
    {"text": "🏦 **금리 인상 발표!** 시장이 충격을 받습니다.",         "pct": (-8.0, -3.0), "all": True},
    {"text": "🌍 **글로벌 무역 분쟁 완화!** 전 종목 상승.",            "pct": (2.0, 7.0),   "all": True},
    {"text": "🦠 **신종 바이러스 우려!** 투자 심리 위축.",             "pct": (-7.0, -2.0), "all": True},
    {"text": "💎 **코인 랠리!** 암호화폐 급등.",                       "pct": (5.0, 15.0),  "all": False},
    {"text": "🛒 **소비 지표 호조!** 경기 소비재 강세.",               "pct": (1.0, 5.0),   "all": True},
]

def trigger_random_event() -> str | None:
    if random.random() >= 0.10:
        return None
    event = random.choice(ECONOMIC_EVENTS)
    pct = random.uniform(*event["pct"])
    cur.execute("SELECT name, price, min_price, max_price FROM stocks")
    count = 0
    for name, price, min_p, max_p in cur.fetchall():
        if event["all"] or random.random() < 0.5:
            new_price = max(min_p, min(max_p, int(price * (1 + pct / 100))))
            stock_set_price(name, new_price, pct)
            count += 1
    cur.execute("INSERT INTO economic_events (event_text, created_at) VALUES (?,?)",
                (event["text"], int(time.time())))
    conn.commit()
    return f"{event['text']}\n> `{count}종목` 영향 (`{pct:+.2f}%`)"

# ================== 주가 변동 루프 ==================
@tasks.loop(minutes=1)
async def stock_loop():
    """1분마다 모든 주식 가격 변동 + 히스토리 저장"""
    now = int(time.time())
    cur.execute("SELECT name, price, min_price, max_price FROM stocks")
    rows = cur.fetchall()
    for name, old_price, min_p, max_p in rows:
        pct = random.uniform(-3.0, 3.0)
        if random.random() < 0.05:  # 5% 확률 급등락
            pct = random.choice([random.uniform(-12.0, -6.0), random.uniform(6.0, 12.0)])
        new_price = max(min_p, min(max_p, int(old_price * (1 + pct / 100))))
        volume = random.randint(100, 10000)
        stock_set_price(name, new_price, pct)
        cur.execute("""
            INSERT INTO stock_history (name, price, volume, change_pct, recorded_at)
            VALUES (?,?,?,?,?)
        """, (name, new_price, volume, round(pct, 2), now))
        # 최근 288개(24시간, 1분 간격) 유지
        cur.execute("""
            DELETE FROM stock_history WHERE id IN (
                SELECT id FROM stock_history WHERE name=?
                ORDER BY recorded_at DESC LIMIT -1 OFFSET 288
            )
        """, (name,))
    conn.commit()
    event_msg = trigger_random_event()
    if event_msg:
        print(f"[경제이벤트] {event_msg[:60]}...")

# before_loop 제거: on_ready에서 is_running() 체크 후 start() 호출로 대체
# (before_loop + on_ready 동시 사용 시 루프가 시작되지 않는 문제 방지)

# ================== 그래프 생성 ==================
def make_stock_chart(stock_name: str) -> io.BytesIO | None:
    cur.execute("""
        SELECT price, recorded_at FROM stock_history
        WHERE name=? ORDER BY recorded_at ASC
    """, (stock_name,))
    rows = cur.fetchall()
    if len(rows) < 2:
        return None
    prices = [r[0] for r in rows]
    times  = [datetime.datetime.utcfromtimestamp(r[1]) for r in rows]
    up = prices[-1] >= prices[0]
    line_color = "#2ECC71" if up else "#E74C3C"
    fill_color = "#2ECC7130" if up else "#E74C3C30"
    fig, ax = plt.subplots(figsize=(10, 4))
    fig.patch.set_facecolor("#2B2D31")
    ax.set_facecolor("#2B2D31")
    ax.plot(times, prices, color=line_color, linewidth=2.0, zorder=3)
    ax.fill_between(times, prices, min(prices), color=fill_color, zorder=2)
    ax.scatter([times[-1]], [prices[-1]], color=line_color, s=60, zorder=4)
    ax.annotate(f"{prices[-1]:,}원", xy=(times[-1], prices[-1]),
                xytext=(6, 4), textcoords="offset points",
                color="white", fontsize=9, fontweight="bold")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d %H:%M"))
    fig.autofmt_xdate(rotation=30, ha="right")
    ax.tick_params(colors="white", labelsize=8)
    for spine in ax.spines.values():
        spine.set_edgecolor("#3F4147")
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{int(x):,}원"))
    ax.grid(color="#3F4147", linestyle="--", linewidth=0.5, alpha=0.7)
    change_pct = ((prices[-1] - prices[0]) / prices[0] * 100) if prices[0] else 0.0
    sign = "▲" if change_pct >= 0 else "▼"
    ax.set_title(f"{stock_name}  {sign} {abs(change_pct):.2f}%",
                 color="white", fontsize=13, fontweight="bold", pad=10)
    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=130, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf

# ================== 포트폴리오 임베드 ==================
def make_portfolio_embed(user: discord.User | discord.Member) -> discord.Embed:
    """유저의 보유 주식 + 수익률 임베드 생성"""
    port = portfolio_all(user.id)
    cash = eco_get(user.id)
    if not port:
        e = _e(f"💼  {user.display_name}의 포트폴리오",
               f"💵 현금: **`{cash:,}원`**\n\n보유 주식이 없습니다.", C["gold"])
        e.set_thumbnail(url=user.display_avatar.url)
        return e
    desc_lines = []
    total_stock_value = 0
    total_cost = 0
    for row in port:
        s = row["stock"]; amt = row["amount"]; avg = row["buy_price"]
        cur_p = stock_price(s) or 0
        value = cur_p * amt
        cost  = avg * amt
        profit_val = value - cost
        profit_pct = ((cur_p - avg) / avg * 100) if avg else 0
        total_stock_value += value
        total_cost += cost
        sign = "▲" if profit_pct >= 0 else "▼"
        arrow = "📈" if profit_pct >= 0 else "📉"
        desc_lines.append(
            f"{arrow} **{s}**\n"
            f"> `{amt}주` | 평균가 `{avg:,}원` → 현재 `{cur_p:,}원`\n"
            f"> 평가액 `{value:,}원` | {sign}`{abs(profit_pct):.1f}%` (`{profit_val:+,}원`)"
        )
    total_asset = cash + total_stock_value
    total_profit = total_stock_value - total_cost
    total_profit_pct = (total_profit / total_cost * 100) if total_cost else 0
    sign_total = "▲" if total_profit >= 0 else "▼"
    desc = "\n\n".join(desc_lines)
    e = _e(f"💼  {user.display_name}의 포트폴리오", desc, C["gold"])
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="💵  현금",       value=f"`{cash:,}원`",             inline=True)
    e.add_field(name="📈  주식 자산",  value=f"`{total_stock_value:,}원`", inline=True)
    e.add_field(name="💎  총 자산",    value=f"`{total_asset:,}원`",       inline=True)
    e.add_field(name="📊  총 수익",
                value=f"`{sign_total}{abs(total_profit_pct):.1f}%` (`{total_profit:+,}원`)",
                inline=False)
    e.set_footer(text="경제·주식 시스템 • 실시간 변동")
    return e

def make_market_embed() -> discord.Embed:
    """전체 시장 현황 임베드"""
    stocks = stock_get_all()
    desc_lines = []
    for s in stocks:
        sign = "▲" if s["change_pct"] >= 0 else "▼"
        cm   = "🟢" if s["change_pct"] >= 0 else "🔴"
        desc_lines.append(
            f"{cm} **{s['name']}** `{s['price']:,}원`\n"
            f"> {sign}{abs(s['change_pct']):.1f}% | 거래량 {s['volume']:,} | "
            f"고 {s['high_price']:,} / 저 {s['low_price']:,}"
        )
    e = _e("📊  주식 시장 현황", "\n\n".join(desc_lines) if desc_lines else "종목 없음", C["blue"])
    e.set_footer(text="1분마다 자동 변동 • 버튼으로 매매하세요")
    return e

# ============================================================
# ==================  TICTACTOE SYSTEM  ======================
# ============================================================

# 진행 중인 게임 저장 {channel_id: TicTacToeGame}
_active_ttt: dict[int, "TicTacToeGame"] = {}

class TicTacToeGame:
    SYMBOLS   = {1: "⭕", 2: "❌"}
    WIN_LINES = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]

    def __init__(self, p1: discord.Member, p2: discord.Member, bet: int):
        self.p1    = p1    # ⭕ 선공
        self.p2    = p2    # ❌ 후공
        self.bet   = bet
        self.board = [0] * 9
        self.turn  = 1
        self.over  = False

    def current_player(self) -> discord.Member:
        return self.p1 if self.turn == 1 else self.p2

    def place(self, idx: int) -> bool:
        if self.board[idx] != 0: return False
        self.board[idx] = self.turn
        return True

    def check_winner(self) -> int:
        """0=없음, 1=p1승, 2=p2승, -1=무승부"""
        for a, b, c in self.WIN_LINES:
            if self.board[a] != 0 and self.board[a] == self.board[b] == self.board[c]:
                return self.board[a]
        return -1 if all(x != 0 for x in self.board) else 0

    def next_turn(self):
        self.turn = 2 if self.turn == 1 else 1

    def board_str(self) -> str:
        sym = {0: "⬜", 1: "⭕", 2: "❌"}
        labels = ["A", "B", "C"]
        header = "　　`1`  `2`  `3`"
        rows = []
        for r in range(3):
            cells = "  ".join(sym[self.board[r*3+c]] for c in range(3))
            rows.append(f"`{labels[r]}`  {cells}")
        return header + "\n" + "\n".join(rows)

    def game_embed(self, title: str = "🎮  틱택토", extra: str = "") -> discord.Embed:
        cur_player = self.current_player()
        sym = self.SYMBOLS[self.turn]
        body = (
            f"⭕ {self.p1.mention}  **vs**  ❌ {self.p2.mention}\n"
            f"💰 베팅: **`{self.bet:,}원`** 각 | 승리 시 **`{self.bet*3:,}원`** 획득\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"{self.board_str()}\n"
            f"━━━━━━━━━━━━━━━━\n"
        )
        body += extra if extra else f"{sym} **{cur_player.display_name}** 의 차례!"
        e = discord.Embed(title=title, description=body, color=C["brand"],
                          timestamp=datetime.datetime.utcnow())
        e.set_footer(text="틱택토 • 자신의 차례에만 클릭 가능")
        return e


class TicTacToeButton(discord.ui.Button):
    """틱택토 3x3 셀 버튼"""
    def __init__(self, idx: int):
        self.idx = idx
        r, c = divmod(idx, 3)
        label = f"{'ABC'[r]}{c+1}"
        super().__init__(label=label, style=discord.ButtonStyle.secondary,
                         row=r, custom_id=f"ttt_cell_{idx}")

    async def callback(self, itx: discord.Interaction):
        view: TicTacToeView = self.view
        game = view.game
        if game.over:
            return await itx.response.send_message(embed=err("게임 종료", "이미 끝난 게임입니다."), ephemeral=True)
        if itx.user.id != game.current_player().id:
            return await itx.response.send_message(
                embed=err("차례 아님", f"지금은 **{game.current_player().display_name}** 님의 차례입니다."),
                ephemeral=True
            )
        if not game.place(self.idx):
            return await itx.response.send_message(embed=err("이미 선택된 칸", "다른 칸을 선택하세요."), ephemeral=True)

        # 버튼 표시 업데이트
        sym_map = {1: ("⭕", discord.ButtonStyle.success), 2: ("❌", discord.ButtonStyle.danger)}
        sym, style = sym_map[game.turn]
        self.label = sym
        self.style = style
        self.disabled = True

        result = game.check_winner()
        if result != 0:
            game.over = True
            _active_ttt.pop(itx.channel.id, None)
            for child in view.children:
                child.disabled = True

            if result == -1:
                # 무승부 — 베팅금 환불
                eco_add(game.p1.id, game.bet)
                eco_add(game.p2.id, game.bet)
                gstat_update(game.p1.id, "draw", 0)
                gstat_update(game.p2.id, "draw", 0)
                extra = f"🤝 **무승부!** 베팅금 `{game.bet:,}원` 환불"
                embed = game.game_embed("🎮  틱택토 — 무승부!", extra)
            else:
                winner = game.p1 if result == 1 else game.p2
                loser  = game.p2 if result == 1 else game.p1
                prize  = game.bet * 3
                eco_add(winner.id, prize)
                gstat_update(winner.id, "win",  prize - game.bet)
                gstat_update(loser.id,  "lose", -game.bet)
                extra = (
                    f"🏆 **{winner.display_name}** 승리!\n"
                    f"> 획득: **`{prize:,}원`** (베팅금의 3배)\n"
                    f"> {loser.display_name} — `{game.bet:,}원` 차감"
                )
                embed = game.game_embed("🎮  틱택토 — 게임 종료!", extra)
            await itx.response.edit_message(embed=embed, view=view)
        else:
            game.next_turn()
            await itx.response.edit_message(embed=game.game_embed(), view=view)


class TicTacToeView(discord.ui.View):
    """틱택토 게임 뷰 (timeout=None → 무한 유지)"""
    def __init__(self, game: TicTacToeGame):
        super().__init__(timeout=None)
        self.game = game
        for i in range(9):
            self.add_item(TicTacToeButton(i))

    async def on_timeout(self):
        # timeout=None이므로 실질적으로 호출되지 않음
        pass


class TicTacToeInviteView(discord.ui.View):
    """틱택토 초대 수락/거절 (60초 타임아웃)"""
    def __init__(self, challenger: discord.Member, opponent: discord.Member, bet: int):
        super().__init__(timeout=60)
        self.challenger = challenger
        self.opponent   = opponent
        self.bet        = bet

    @discord.ui.button(label="✅ 참가하기", style=discord.ButtonStyle.success, custom_id="ttt_accept")
    async def accept(self, itx: discord.Interaction, btn: discord.ui.Button):
        if itx.user.id != self.opponent.id:
            return await itx.response.send_message(
                embed=err("권한 없음", f"이 초대는 **{self.opponent.display_name}** 님에게 온 것입니다."),
                ephemeral=True
            )
        # 잔액 재확인
        for member, label in [(self.challenger, "신청자"), (self.opponent, "상대방")]:
            if eco_get(member.id) < self.bet:
                for c in self.children: c.disabled = True
                return await itx.response.edit_message(
                    embed=err("잔액 부족", f"{label}({member.display_name})의 잔액이 부족합니다."), view=self
                )
        if itx.channel.id in _active_ttt:
            return await itx.response.send_message(
                embed=err("게임 진행 중", "이 채널에서 이미 틱택토가 진행 중입니다."), ephemeral=True
            )
        for c in self.children: c.disabled = True

        # 베팅금 차감
        eco_sub(self.challenger.id, self.bet)
        eco_sub(self.opponent.id, self.bet)

        game = TicTacToeGame(self.challenger, self.opponent, self.bet)
        _active_ttt[itx.channel.id] = game
        view = TicTacToeView(game)

        start_embed = _e(
            "🎮  틱택토 시작!",
            f"⭕ {self.challenger.mention} **vs** ❌ {self.opponent.mention}\n"
            f"선공: {self.challenger.mention} (⭕)\n"
            f"💰 각 `{self.bet:,}원` 베팅 → 승리 시 `{self.bet*3:,}원` 획득",
            C["brand"]
        )
        await itx.response.edit_message(embed=start_embed, view=self)
        await itx.followup.send(embed=game.game_embed(), view=view)

    @discord.ui.button(label="❌ 거절", style=discord.ButtonStyle.danger, custom_id="ttt_decline")
    async def decline(self, itx: discord.Interaction, btn: discord.ui.Button):
        if itx.user.id not in (self.opponent.id, self.challenger.id):
            return await itx.response.send_message(embed=err("권한 없음"), ephemeral=True)
        for c in self.children: c.disabled = True
        await itx.response.edit_message(
            embed=_e("❌  초대 거절", f"**{self.opponent.display_name}** 님이 거절했습니다.", C["red"]),
            view=self
        )

    async def on_timeout(self):
        for c in self.children: c.disabled = True

# ============================================================
# ==================  STOCK UI VIEWS  ========================
# ============================================================

class StockAmountModal(discord.ui.Modal):
    """매수/매도 수량 입력 모달"""
    수량 = discord.ui.TextInput(
        label="수량", placeholder="예: 10 (전체매수/매도는 0 입력)", min_length=1, max_length=10
    )

    def __init__(self, action: str, stock_name: str, uid: int):
        super().__init__(title=f"{'📈 매수' if action == 'buy' else '💸 매도'} — {stock_name}")
        self.action     = action
        self.stock_name = stock_name
        self.uid        = uid

    async def on_submit(self, itx: discord.Interaction):
        try:
            amount = int(self.수량.value)
            if amount < 0: raise ValueError
        except ValueError:
            return await itx.response.send_message(embed=err("수량 오류", "0 이상의 정수를 입력하세요."), ephemeral=True)

        if self.action == "buy":
            if amount == 0:
                # 전체매수: 잔액으로 최대 구매
                price = stock_price(self.stock_name)
                if not price:
                    return await itx.response.send_message(embed=err("종목 없음"), ephemeral=True)
                amount = eco_get(self.uid) // price
                if amount == 0:
                    return await itx.response.send_message(embed=err("잔액 부족", "살 수 있는 주식이 없습니다."), ephemeral=True)
            ok_flag, result = stock_buy(self.uid, self.stock_name, amount)
            if not ok_flag:
                return await itx.response.send_message(embed=err("매수 실패", result), ephemeral=True)
            price = stock_price(self.stock_name)
            e = _e("📈  매수 완료",
                   f"**{self.stock_name}** {amount}주 @ `{price:,}원`\n총 `{result:,}원`\n현재 잔액: `{eco_get(self.uid):,}원`",
                   C["green"])
        else:
            if amount == 0:
                ok_flag, result = stock_sell_all(self.uid, self.stock_name)
            else:
                ok_flag, result = stock_sell(self.uid, self.stock_name, amount)
            if not ok_flag:
                return await itx.response.send_message(embed=err("매도 실패", result), ephemeral=True)
            e = _e("💸  매도 완료",
                   f"**{self.stock_name}** {amount if amount else '전체'}주 매도\n수익 `{result:,}원`\n현재 잔액: `{eco_get(self.uid):,}원`",
                   C["orange"])
        await itx.response.send_message(embed=e, ephemeral=True)


class StockTradeSelectMenu(discord.ui.Select):
    """매수/매도 종목 선택 드롭다운"""
    def __init__(self, action: str, uid: int):
        self.action = action
        self.uid    = uid
        stocks = stock_get_all()
        options = []
        for s in stocks:
            sign = "▲" if s["change_pct"] >= 0 else "▼"
            desc = f"현재가: {s['price']:,}원 ({sign}{abs(s['change_pct']):.1f}%)"
            options.append(discord.SelectOption(label=s["name"], description=desc[:100], emoji="📈"))
        if not options:
            options = [discord.SelectOption(label="(종목 없음)", value="__none__")]
        label = "매수할 종목 선택" if action == "buy" else "매도할 종목 선택"
        super().__init__(placeholder=label, options=options, min_values=1, max_values=1,
                         custom_id=f"stock_trade_{action}_{uid}")

    async def callback(self, itx: discord.Interaction):
        name = self.values[0]
        if name == "__none__":
            return await itx.response.send_message(embed=err("종목 없음", "등록된 종목이 없습니다."), ephemeral=True)
        await itx.response.send_modal(StockAmountModal(self.action, name, self.uid))


class StockTradeSelectView(discord.ui.View):
    """종목 선택 뷰 (60초 타임아웃)"""
    def __init__(self, action: str, uid: int):
        super().__init__(timeout=60)
        self.add_item(StockTradeSelectMenu(action, uid))


class GraphSelectMenu(discord.ui.Select):
    """그래프 종목 선택 드롭다운"""
    def __init__(self):
        stocks = stock_get_all()
        options = [
            discord.SelectOption(label=s["name"], description=f"현재가: {s['price']:,}원", emoji="📊")
            for s in stocks
        ] or [discord.SelectOption(label="(종목 없음)", value="__none__")]
        super().__init__(placeholder="차트를 볼 종목 선택", options=options,
                         min_values=1, max_values=1, custom_id="stock_chart_select")

    async def callback(self, itx: discord.Interaction):
        await itx.response.defer(ephemeral=True)
        name = self.values[0]
        if name == "__none__":
            return await itx.followup.send(embed=err("종목 없음"), ephemeral=True)
        buf = make_stock_chart(name)
        if buf is None:
            return await itx.followup.send(
                embed=_e("📊  데이터 부족", "1분마다 데이터가 쌓입니다. 잠시 후 다시 시도해주세요.", C["blue"]),
                ephemeral=True
            )
        cur.execute("""
            SELECT price, change_pct, recorded_at FROM stock_history
            WHERE name=? ORDER BY recorded_at ASC
        """, (name,))
        rows = cur.fetchall()
        prices = [r[0] for r in rows]
        change = prices[-1] - prices[0]
        sign = "▲" if change >= 0 else "▼"
        color = C["green"] if change >= 0 else C["red"]
        first_t = datetime.datetime.utcfromtimestamp(rows[0][2]).strftime("%m/%d %H:%M")
        last_t  = datetime.datetime.utcfromtimestamp(rows[-1][2]).strftime("%m/%d %H:%M")
        e = discord.Embed(title=f"📊  {name} 주가 차트", color=color,
                          timestamp=datetime.datetime.utcnow())
        e.add_field(name="💰  현재가", value=f"`{prices[-1]:,}원`", inline=True)
        e.add_field(name="📈  변동",   value=f"`{sign}{abs(change):,}원 ({rows[-1][1]:+.2f}%)`", inline=True)
        e.add_field(name="⬆️  최고",   value=f"`{max(prices):,}원`", inline=True)
        e.add_field(name="⬇️  최저",   value=f"`{min(prices):,}원`", inline=True)
        e.add_field(name="📅  기간",   value=f"`{first_t} ~ {last_t}`", inline=False)
        e.set_image(url="attachment://chart.png")
        e.set_footer(text=f"데이터 {len(rows)}개 · 1분 간격")
        await itx.followup.send(embed=e, file=discord.File(buf, "chart.png"), ephemeral=True)


class GraphSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)
        self.add_item(GraphSelectMenu())


# ── 핵심: 주식 메인 패널 (timeout=None → Interaction Failed 해결) ──
class StockMainView(discord.ui.View):
    """
    주식 메인 패널.
    timeout=None + custom_id 지정 → 봇 재시작 후에도 버튼 작동.
    bot.add_view(StockMainView()) 로 on_ready에서 등록 필요.
    """
    def __init__(self):
        super().__init__(timeout=None)  # ← Interaction Failed 핵심 해결

    # ── 매수 ──
    @discord.ui.button(label="📈 매수", style=discord.ButtonStyle.success,
                       custom_id="stock_main_buy", row=0)
    async def buy_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("📈  매수", "매수할 종목을 선택하세요.", C["green"]),
            view=StockTradeSelectView("buy", itx.user.id),
            ephemeral=True
        )

    # ── 매도 ──
    @discord.ui.button(label="💸 매도", style=discord.ButtonStyle.danger,
                       custom_id="stock_main_sell", row=0)
    async def sell_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        port = portfolio_all(itx.user.id)
        if not port:
            return await itx.response.send_message(
                embed=err("보유 주식 없음", "매도할 주식이 없습니다."), ephemeral=True
            )
        await itx.response.send_message(
            embed=_e("💸  매도", "매도할 종목을 선택하세요.", C["orange"]),
            view=StockTradeSelectView("sell", itx.user.id),
            ephemeral=True
        )

    # ── 전체 매수 ──
    @discord.ui.button(label="⚡ 전체매수", style=discord.ButtonStyle.primary,
                       custom_id="stock_main_buyall", row=0)
    async def buy_all_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        """잔액으로 선택 종목 최대 매수"""
        await itx.response.send_message(
            embed=_e("⚡  전체매수", "종목 선택 후 수량에 `0` 입력 → 잔액 전액 매수", C["teal"]),
            view=StockTradeSelectView("buy", itx.user.id),
            ephemeral=True
        )

    # ── 전체 매도 ──
    @discord.ui.button(label="💥 전체매도", style=discord.ButtonStyle.danger,
                       custom_id="stock_main_sellall", row=0)
    async def sell_all_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        port = portfolio_all(itx.user.id)
        if not port:
            return await itx.response.send_message(
                embed=err("보유 주식 없음", "매도할 주식이 없습니다."), ephemeral=True
            )
        await itx.response.send_message(
            embed=_e("💥  전체매도", "종목 선택 후 수량에 `0` 입력 → 전량 매도", C["red"]),
            view=StockTradeSelectView("sell", itx.user.id),
            ephemeral=True
        )

    # ── 내 포트폴리오 ──
    @discord.ui.button(label="💼 포트폴리오", style=discord.ButtonStyle.secondary,
                       custom_id="stock_main_portfolio", row=1)
    async def portfolio_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        embed = make_portfolio_embed(itx.user)
        await itx.response.send_message(embed=embed, ephemeral=True)

    # ── 순위 ──
    @discord.ui.button(label="🏆 랭킹", style=discord.ButtonStyle.secondary,
                       custom_id="stock_main_rank", row=1)
    async def rank_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        cur.execute("SELECT uid, money FROM economy")
        ranking = []
        for uid, cash in cur.fetchall():
            total = cash
            cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
            for s, amt in cur.fetchall():
                total += (stock_price(s) or 0) * amt
            ranking.append((uid, total))
        ranking.sort(key=lambda x: x[1], reverse=True)
        if not ranking:
            return await itx.response.send_message(
                embed=_e("ℹ️  데이터 없음", "자산 기록이 없습니다.", C["blue"]), ephemeral=True
            )
        medals = {1:"🥇", 2:"🥈", 3:"🥉"}
        desc = "\n".join(
            f"{medals.get(i, f'`{i:2d}.`')} <@{uid}> ─ **`{total:,}원`**"
            for i, (uid, total) in enumerate(ranking[:10], 1)
        )
        await itx.response.send_message(embed=_e("🏆  자산 랭킹 TOP 10", desc, C["orange"]), ephemeral=True)

    # ── 차트 ──
    @discord.ui.button(label="📊 차트", style=discord.ButtonStyle.secondary,
                       custom_id="stock_main_chart", row=1)
    async def chart_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("📊  차트", "차트를 볼 종목을 선택하세요.", C["blue"]),
            view=GraphSelectView(),
            ephemeral=True
        )

    # ── 경제 뉴스 ──
    @discord.ui.button(label="📰 경제뉴스", style=discord.ButtonStyle.secondary,
                       custom_id="stock_main_news", row=2)
    async def news_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        cur.execute("""
            SELECT event_text, created_at FROM economic_events
            ORDER BY created_at DESC LIMIT 8
        """)
        rows = cur.fetchall()
        if not rows:
            return await itx.response.send_message(
                embed=_e("📰  뉴스", "최근 경제 이벤트가 없습니다.", C["blue"]), ephemeral=True
            )
        lines = [
            f"`{datetime.datetime.utcfromtimestamp(ts).strftime('%m/%d %H:%M')}` {text}"
            for text, ts in rows
        ]
        await itx.response.send_message(
            embed=_e("📰  최근 경제 뉴스", "\n\n".join(lines), C["orange"]), ephemeral=True
        )

    # ── 새로고침 ──
    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary,
                       custom_id="stock_main_refresh", row=2)
    async def refresh_btn(self, itx: discord.Interaction, btn: discord.ui.Button):
        await itx.response.edit_message(embed=make_market_embed(), view=self)

# ============================================================
# ==================  ECONOMY UI  ============================
# ============================================================

class OddEvenView(discord.ui.View):
    """홀짝 게임 뷰 (timeout=60초)"""
    def __init__(self, owner_id: int, bet: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.bet      = bet

    async def _play(self, itx: discord.Interaction, choice: str):
        if itx.user.id != self.owner_id:
            return await itx.response.send_message(embed=err("다른 사람의 게임입니다."), ephemeral=True)
        num    = random.randint(1, 10)
        result = "짝" if num % 2 == 0 else "홀"
        for c in self.children: c.disabled = True
        if choice == result:
            eco_add(itx.user.id, self.bet)
            e = _e(f"🎉  홀짝 승리! (+{self.bet:,}원)",
                   f"숫자 **{num}** ({result}) — 배팅 `{self.bet:,}원` 획득!", C["green"])
        else:
            eco_sub(itx.user.id, self.bet)
            e = _e(f"😢  홀짝 패배 (-{self.bet:,}원)",
                   f"숫자 **{num}** ({result}) — 배팅 `{self.bet:,}원` 차감", C["red"])
        e.set_footer(text=f"현재 잔액: {eco_get(itx.user.id):,}원")
        await itx.response.edit_message(embed=e, view=self)

    @discord.ui.button(label="홀", emoji="🔵", style=discord.ButtonStyle.blurple, custom_id="oe_odd")
    async def odd(self, itx, _): await self._play(itx, "홀")

    @discord.ui.button(label="짝", emoji="🔴", style=discord.ButtonStyle.danger, custom_id="oe_even")
    async def even(self, itx, _): await self._play(itx, "짝")

# ============================================================
# ====================  SLASH COMMANDS  ======================
# ============================================================

# ── 경제 명령어 ──

@bot.tree.command(name="출석", description="하루 1회 출석 보상을 받습니다.")
async def cmd_daily(itx: discord.Interaction):
    now = int(time.time()); last = eco_get_daily(itx.user.id)
    if now - last < 86400:
        remain = 86400 - (now - last); h, m = remain // 3600, (remain % 3600) // 60
        return await itx.response.send_message(embed=err("이미 출석 완료", f"**{h}시간 {m}분** 후 다시 가능"), ephemeral=True)
    eco_add(itx.user.id, DAILY_MONEY); eco_set_daily(itx.user.id, now)
    await itx.response.send_message(embed=ok("출석 완료!", f"💰 **{DAILY_MONEY:,}원** 지급!\n잔액: **`{eco_get(itx.user.id):,}원`**"))

@bot.tree.command(name="월급", description="월급을 받습니다. (10초 쿨타임)")
async def cmd_salary(itx: discord.Interaction):
    now = time.time(); last = salary_cd.get(itx.user.id, 0.0)
    if now - last < SALARY_COOLDOWN:
        return await itx.response.send_message(embed=err("쿨타임", f"**{int(SALARY_COOLDOWN-(now-last))}초** 후 가능"), ephemeral=True)
    salary_cd[itx.user.id] = now; eco_add(itx.user.id, SALARY_AMOUNT)
    await itx.response.send_message(embed=_e("💼  월급 지급", f"`{SALARY_AMOUNT:,}원` 지급!\n잔액: **`{eco_get(itx.user.id):,}원`**", C["purple"]))

@bot.tree.command(name="잔액", description="보유 금액을 확인합니다.")
async def cmd_balance(itx: discord.Interaction, 유저: discord.Member = None):
    user = 유저 or itx.user
    e = discord.Embed(title="💰  잔액 확인", color=C["gold"], timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="👤  유저",      value=user.mention,               inline=True)
    e.add_field(name="💵  보유 금액", value=f"`{eco_get(user.id):,}원`", inline=True)
    e.set_footer(text="경제·주식 시스템")
    await itx.response.send_message(embed=e)

@bot.tree.command(name="송금", description="다른 유저에게 돈을 송금합니다.")
async def cmd_transfer(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if 유저.bot or 유저.id == itx.user.id:
        return await itx.response.send_message(embed=err("송금 불가", "자신 또는 봇에게는 불가합니다."), ephemeral=True)
    if 금액 <= 0:
        return await itx.response.send_message(embed=err("금액 오류", "1원 이상 입력하세요."), ephemeral=True)
    if eco_get(itx.user.id) < 금액:
        return await itx.response.send_message(embed=err("잔액 부족", f"잔액: `{eco_get(itx.user.id):,}원`"), ephemeral=True)
    eco_sub(itx.user.id, 금액); eco_add(유저.id, 금액)
    e = ok("송금 완료", f"{itx.user.mention} → {유저.mention}\n금액: **`{금액:,}원`**")
    e.add_field(name="💳  내 잔액", value=f"`{eco_get(itx.user.id):,}원`", inline=True)
    await itx.response.send_message(embed=e)

@bot.tree.command(name="홀짝", description="홀짝 도박 게임")
async def cmd_odd_even(itx: discord.Interaction, 금액: int):
    if 금액 <= 0: return await itx.response.send_message(embed=err("금액 오류", "1원 이상 입력"), ephemeral=True)
    if eco_get(itx.user.id) < 금액: return await itx.response.send_message(embed=err("잔액 부족"), ephemeral=True)
    e = _e("🎲  홀짝 게임", f"배팅: **`{금액:,}원`**\n홀 또는 짝을 선택하세요!", C["brand"])
    e.set_footer(text=f"잔액: {eco_get(itx.user.id):,}원")
    await itx.response.send_message(embed=e, view=OddEvenView(itx.user.id, 금액))

@bot.tree.command(name="돈순위", description="서버 재산 순위 TOP 10")
async def cmd_money_rank(itx: discord.Interaction):
    cur.execute("SELECT uid, money FROM economy ORDER BY money DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows: return await itx.response.send_message(embed=_e("ℹ️  없음", "데이터가 없습니다.", C["blue"]), ephemeral=True)
    medals = {1:"🥇", 2:"🥈", 3:"🥉"}
    desc = "\n".join(f"{medals.get(i,f'`{i:2d}.`')} <@{uid}> — **`{money:,}원`**" for i,(uid,money) in enumerate(rows,1))
    await itx.response.send_message(embed=_e("🏆  재산 순위 TOP 10", desc, C["gold"]))

# ── 주식 명령어 ──

@bot.tree.command(name="주식", description="주식 시장 패널을 엽니다. (버튼 무한 사용 가능)")
async def cmd_stock_panel(itx: discord.Interaction):
    await itx.response.send_message(embed=make_market_embed(), view=StockMainView())

@bot.tree.command(name="포트폴리오", description="내 보유 주식과 수익률을 확인합니다.")
async def cmd_portfolio(itx: discord.Interaction, 유저: discord.Member = None):
    user = 유저 or itx.user
    await itx.response.send_message(embed=make_portfolio_embed(user))

@bot.tree.command(name="주식그래프", description="특정 종목의 주가 차트를 봅니다.")
async def cmd_stock_graph(itx: discord.Interaction, 종목명: str):
    await itx.response.defer(ephemeral=True)
    buf = make_stock_chart(종목명)
    if buf is None:
        return await itx.followup.send(embed=err("데이터 부족", f"`{종목명}` 히스토리가 부족합니다."), ephemeral=True)
    await itx.followup.send(file=discord.File(buf, "chart.png"), ephemeral=True)

@bot.tree.command(name="주식순위", description="변동률 기준 주식 랭킹")
async def cmd_stock_rank(itx: discord.Interaction):
    cur.execute("SELECT name, price, change_pct, volume FROM stocks ORDER BY change_pct DESC")
    rows = cur.fetchall()
    if not rows: return await itx.response.send_message(embed=_e("ℹ️  없음", "종목이 없습니다.", C["blue"]), ephemeral=True)
    medals = {0:"🥇", 1:"🥈", 2:"🥉"}
    lines = [
        f"{medals.get(i, f'`{i+1}.`')} **{n}** `{p:,}원` {'▲' if c>=0 else '▼'}{abs(c):.2f}% (거래량: {v:,})"
        for i,(n,p,c,v) in enumerate(rows[:10])
    ]
    await itx.response.send_message(embed=_e("🏆  주식 변동률 TOP 10", "\n".join(lines), C["gold"]))

@bot.tree.command(name="경제뉴스", description="최근 경제 이벤트를 확인합니다.")
async def cmd_economic_news(itx: discord.Interaction):
    cur.execute("SELECT event_text, created_at FROM economic_events ORDER BY created_at DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows: return await itx.response.send_message(embed=_e("📰  뉴스", "최근 이벤트 없음.", C["blue"]), ephemeral=True)
    lines = [f"`{datetime.datetime.utcfromtimestamp(ts).strftime('%m/%d %H:%M')}` {text}" for text, ts in rows]
    await itx.response.send_message(embed=_e("📰  최근 경제 뉴스", "\n\n".join(lines), C["orange"]))

# ── 게임 명령어 ──

@bot.tree.command(name="틱택토", description="다른 유저에게 틱택토 대결을 신청합니다.")
async def cmd_ttt(itx: discord.Interaction, 상대방: discord.Member, 베팅금액: int):
    if 상대방.bot or 상대방.id == itx.user.id:
        return await itx.response.send_message(embed=err("상대 오류", "자신 또는 봇과는 불가합니다."), ephemeral=True)
    if 베팅금액 < 100:
        return await itx.response.send_message(embed=err("금액 오류", "최소 베팅금액은 **100원**입니다."), ephemeral=True)
    if 베팅금액 > MAX_AMOUNT:
        return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
    if eco_get(itx.user.id) < 베팅금액:
        return await itx.response.send_message(embed=err("잔액 부족", f"잔액: `{eco_get(itx.user.id):,}원`"), ephemeral=True)
    if eco_get(상대방.id) < 베팅금액:
        return await itx.response.send_message(embed=err("잔액 부족", f"{상대방.display_name}의 잔액이 부족합니다."), ephemeral=True)
    if itx.channel.id in _active_ttt:
        return await itx.response.send_message(embed=err("게임 진행 중", "이 채널에서 이미 게임이 진행 중입니다."), ephemeral=True)

    invite_embed = discord.Embed(
        title="🎮  틱택토 초대!",
        description=(
            f"{itx.user.mention} → {상대방.mention}\n\n"
            f"💰 각 베팅: **`{베팅금액:,}원`**\n"
            f"🏆 승리 시 획득: **`{베팅금액*3:,}원`** (3배)\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"> ⭕ 선공: {itx.user.mention}\n"
            f"> ❌ 후공: {상대방.mention}\n\n"
            f"**{상대방.display_name}** 님, 60초 내에 수락해주세요."
        ),
        color=C["brand"], timestamp=datetime.datetime.utcnow()
    )
    view = TicTacToeInviteView(itx.user, 상대방, 베팅금액)
    await itx.response.send_message(content=상대방.mention, embed=invite_embed, view=view)

@bot.tree.command(name="게임통계", description="게임 통계를 확인합니다.")
async def cmd_game_stats(itx: discord.Interaction, 유저: discord.Member = None):
    user = 유저 or itx.user
    s = gstat_get(user.id)
    total = s["win"] + s["lose"] + s["draw"]
    wr = (s["win"] / total * 100) if total > 0 else 0
    e = discord.Embed(title=f"🎮  {user.display_name}의 게임 통계", color=C["brand"],
                      timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="🎯  틱택토",
                value=f"> 승: `{s['win']}` | 패: `{s['lose']}` | 무: `{s['draw']}`\n"
                      f"> 승률: `{wr:.1f}%` | 총 수익: `{s['earn']:+,}원`",
                inline=False)
    e.set_footer(text="경제·게임 시스템")
    await itx.response.send_message(embed=e)

# ============================================================
# ====================  PREFIX COMMANDS  =====================
# ============================================================

@bot.command(name="출석", aliases=["daily"])
async def pfx_daily(ctx):
    now = int(time.time()); last = eco_get_daily(ctx.author.id)
    if now - last < 86400:
        remain = 86400 - (now - last); h, m = remain // 3600, (remain % 3600) // 60
        return await ctx.send(embed=err("이미 출석 완료", f"**{h}시간 {m}분** 후 가능"))
    eco_add(ctx.author.id, DAILY_MONEY); eco_set_daily(ctx.author.id, now)
    await ctx.send(embed=ok("출석 완료!", f"💰 **{DAILY_MONEY:,}원** 지급!\n잔액: **`{eco_get(ctx.author.id):,}원`**"))

@bot.command(name="월급", aliases=["salary"])
async def pfx_salary(ctx):
    now = time.time(); last = salary_cd.get(ctx.author.id, 0.0)
    if now - last < SALARY_COOLDOWN:
        return await ctx.send(embed=err("쿨타임", f"**{int(SALARY_COOLDOWN-(now-last))}초** 후 가능"))
    salary_cd[ctx.author.id] = now; eco_add(ctx.author.id, SALARY_AMOUNT)
    await ctx.send(embed=_e("💼  월급 지급", f"`{SALARY_AMOUNT:,}원` 지급!\n잔액: **`{eco_get(ctx.author.id):,}원`**", C["purple"]))

@bot.command(name="잔액", aliases=["돈", "balance"])
async def pfx_balance(ctx, 유저: discord.Member = None):
    user = 유저 or ctx.author
    e = discord.Embed(title="💰  잔액 확인", color=C["gold"], timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="👤  유저",      value=user.mention,               inline=True)
    e.add_field(name="💵  보유 금액", value=f"`{eco_get(user.id):,}원`", inline=True)
    e.set_footer(text="경제·주식 시스템")
    await ctx.send(embed=e)

@bot.command(name="송금", aliases=["transfer"])
async def pfx_transfer(ctx, 유저: discord.Member, 금액: int):
    if 유저.bot or 유저.id == ctx.author.id: return await ctx.send(embed=err("송금 불가", "자신 또는 봇에게는 불가합니다."))
    if 금액 <= 0: return await ctx.send(embed=err("금액 오류", "1원 이상 입력하세요."))
    if eco_get(ctx.author.id) < 금액: return await ctx.send(embed=err("잔액 부족", f"잔액: `{eco_get(ctx.author.id):,}원`"))
    eco_sub(ctx.author.id, 금액); eco_add(유저.id, 금액)
    e = ok("송금 완료", f"{ctx.author.mention} → {유저.mention}\n금액: **`{금액:,}원`**")
    e.add_field(name="💳  내 잔액", value=f"`{eco_get(ctx.author.id):,}원`", inline=True)
    await ctx.send(embed=e)

@bot.command(name="홀짝", aliases=["oddeven"])
async def pfx_odd_even(ctx, 금액: int):
    if 금액 <= 0: return await ctx.send(embed=err("금액 오류", "1원 이상 입력"))
    if eco_get(ctx.author.id) < 금액: return await ctx.send(embed=err("잔액 부족"))
    e = _e("🎲  홀짝 게임", f"배팅: **`{금액:,}원`**\n홀 또는 짝을 선택하세요!", C["brand"])
    e.set_footer(text=f"잔액: {eco_get(ctx.author.id):,}원")
    await ctx.send(embed=e, view=OddEvenView(ctx.author.id, 금액))

@bot.command(name="돈순위", aliases=["moneyrank"])
async def pfx_money_rank(ctx):
    cur.execute("SELECT uid, money FROM economy ORDER BY money DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows: return await ctx.send(embed=_e("ℹ️  없음", "데이터가 없습니다.", C["blue"]))
    medals = {1:"🥇", 2:"🥈", 3:"🥉"}
    desc = "\n".join(f"{medals.get(i,f'`{i:2d}.`')} <@{uid}> — **`{money:,}원`**" for i,(uid,money) in enumerate(rows,1))
    await ctx.send(embed=_e("🏆  재산 순위 TOP 10", desc, C["gold"]))

@bot.command(name="주식", aliases=["stocks"])
async def pfx_stock(ctx):
    await ctx.send(embed=make_market_embed(), view=StockMainView())

@bot.command(name="포트폴리오", aliases=["portfolio", "내주식"])
async def pfx_portfolio(ctx, 유저: discord.Member = None):
    user = 유저 or ctx.author
    await ctx.send(embed=make_portfolio_embed(user))

@bot.command(name="주식그래프", aliases=["차트", "stockgraph"])
async def pfx_stock_graph(ctx, *, 종목명: str = ""):
    if not 종목명: return await ctx.send(embed=err("사용법", "`!주식그래프 종목명`"))
    async with ctx.typing():
        buf = make_stock_chart(종목명)
        if buf is None: return await ctx.send(embed=err("데이터 부족", f"`{종목명}` 히스토리가 부족합니다."))
        await ctx.send(file=discord.File(buf, "chart.png"))

@bot.command(name="주식순위", aliases=["stockrank"])
async def pfx_stock_rank(ctx):
    cur.execute("SELECT name, price, change_pct, volume FROM stocks ORDER BY change_pct DESC")
    rows = cur.fetchall()
    if not rows: return await ctx.send(embed=_e("ℹ️  없음", "종목이 없습니다.", C["blue"]))
    medals = {0:"🥇", 1:"🥈", 2:"🥉"}
    lines = [f"{medals.get(i,f'`{i+1}.`')} **{n}** `{p:,}원` {'▲' if c>=0 else '▼'}{abs(c):.2f}% ({v:,})" for i,(n,p,c,v) in enumerate(rows[:10])]
    await ctx.send(embed=_e("🏆  주식 변동률 TOP 10", "\n".join(lines), C["gold"]))

@bot.command(name="주식랭킹", aliases=["stockrankfull"])
async def pfx_stock_rank_full(ctx):
    cur.execute("SELECT uid, money FROM economy")
    ranking = []
    for uid, cash in cur.fetchall():
        total = cash
        cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
        for s, amt in cur.fetchall(): total += (stock_price(s) or 0) * amt
        ranking.append((uid, total))
    ranking.sort(key=lambda x: x[1], reverse=True)
    if not ranking: return await ctx.send(embed=_e("ℹ️  없음", "데이터가 없습니다.", C["blue"]))
    medals = {1:"🥇", 2:"🥈", 3:"🥉"}
    desc = "\n".join(f"{medals.get(i,f'`{i:2d}.`')} <@{uid}> ─ **`{total:,}원`**" for i,(uid,total) in enumerate(ranking[:10],1))
    await ctx.send(embed=_e("🏆  주식 자산 랭킹 TOP 10", desc, C["orange"]))

@bot.command(name="경제뉴스", aliases=["econews"])
async def pfx_economic_news(ctx):
    cur.execute("SELECT event_text, created_at FROM economic_events ORDER BY created_at DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows: return await ctx.send(embed=_e("📰  뉴스", "최근 이벤트 없음.", C["blue"]))
    lines = [f"`{datetime.datetime.utcfromtimestamp(ts).strftime('%m/%d %H:%M')}` {text}" for text, ts in rows]
    await ctx.send(embed=_e("📰  최근 경제 뉴스", "\n\n".join(lines), C["orange"]))

@bot.command(name="틱택토", aliases=["ttt"])
async def pfx_ttt(ctx, 상대방: discord.Member = None, 베팅금액: int = 0):
    if 상대방 is None: return await ctx.send(embed=err("사용법", "`!틱택토 @상대방 베팅금액`"))
    if 상대방.bot or 상대방.id == ctx.author.id: return await ctx.send(embed=err("상대 오류", "자신 또는 봇과는 불가합니다."))
    if 베팅금액 < 100: return await ctx.send(embed=err("금액 오류", "최소 100원 이상"))
    if eco_get(ctx.author.id) < 베팅금액: return await ctx.send(embed=err("잔액 부족", f"잔액: `{eco_get(ctx.author.id):,}원`"))
    if eco_get(상대방.id) < 베팅금액: return await ctx.send(embed=err("잔액 부족", f"{상대방.display_name}의 잔액이 부족합니다."))
    if ctx.channel.id in _active_ttt: return await ctx.send(embed=err("게임 진행 중", "이 채널에서 이미 게임이 진행 중입니다."))
    invite_embed = discord.Embed(
        title="🎮  틱택토 초대!",
        description=(
            f"{ctx.author.mention} → {상대방.mention}\n\n"
            f"💰 각 베팅: **`{베팅금액:,}원`** | 승리 시 **`{베팅금액*3:,}원`** 획득\n"
            f"> ⭕ 선공: {ctx.author.mention}\n> ❌ 후공: {상대방.mention}\n\n"
            f"**{상대방.display_name}** 님, 60초 내에 수락해주세요."
        ),
        color=C["brand"], timestamp=datetime.datetime.utcnow()
    )
    view = TicTacToeInviteView(ctx.author, 상대방, 베팅금액)
    await ctx.send(content=상대방.mention, embed=invite_embed, view=view)

@bot.command(name="게임통계", aliases=["gamestats"])
async def pfx_game_stats(ctx, 유저: discord.Member = None):
    user = 유저 or ctx.author
    s = gstat_get(user.id); total = s["win"]+s["lose"]+s["draw"]
    wr = (s["win"]/total*100) if total > 0 else 0
    e = discord.Embed(title=f"🎮  {user.display_name}의 게임 통계", color=C["brand"], timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="🎯  틱택토", value=f"> 승: `{s['win']}` | 패: `{s['lose']}` | 무: `{s['draw']}`\n> 승률: `{wr:.1f}%` | 수익: `{s['earn']:+,}원`", inline=False)
    await ctx.send(embed=e)

# ============================================================
# ===================  ADMIN SYSTEM  =========================
# ============================================================

class ConfirmView(discord.ui.View):
    def __init__(self, action_fn):
        super().__init__(timeout=30)
        self.action_fn = action_fn

    @discord.ui.button(label="✅ 확인", style=discord.ButtonStyle.danger, custom_id="confirm_yes")
    async def confirm(self, itx, _):
        for c in self.children: c.disabled = True
        await itx.response.edit_message(view=self)
        await self.action_fn(itx)

    @discord.ui.button(label="❌ 취소", style=discord.ButtonStyle.secondary, custom_id="confirm_no")
    async def cancel(self, itx, _):
        for c in self.children: c.disabled = True
        await itx.response.edit_message(embed=_e("취소됨", "작업이 취소되었습니다.", C["blue"]), view=self)

class AdminMoneyModal(discord.ui.Modal):
    금액 = discord.ui.TextInput(label="금액 입력", placeholder="예: 1000000", max_length=12)
    def __init__(self, mode, uid, uname):
        super().__init__(title=f"💰 돈 {'추가' if mode=='add' else '차감' if mode=='sub' else '설정'} — {uname}")
        self.mode = mode; self.uid = uid
    async def on_submit(self, itx):
        try:
            amount = int(self.금액.value)
            if amount < 0: raise ValueError
            if amount > MAX_AMOUNT: raise OverflowError
        except OverflowError:
            return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
        except ValueError:
            return await itx.response.send_message(embed=err("입력 오류", "0 이상 정수 입력"), ephemeral=True)
        before = eco_get(self.uid)
        if self.mode == "add": eco_add(self.uid, amount); action = "돈추가"
        elif self.mode == "sub": eco_sub(self.uid, amount); action = "돈차감"
        else: eco_set(self.uid, amount); action = "돈설정"
        write_log(itx.user.id, self.uid, action, amount)
        await itx.response.send_message(
            embed=_e(f"💰  {action} 완료", f"<@{self.uid}>: `{before:,}원` → `{eco_get(self.uid):,}원`", C["purple"], "관리자"),
            ephemeral=True
        )

class AdminStockPriceModal(discord.ui.Modal):
    가격 = discord.ui.TextInput(label="새 가격 (원)", placeholder="예: 50000", max_length=12)
    def __init__(self, stock_name):
        super().__init__(title=f"📈 주식 가격 설정 — {stock_name}")
        self.stock_name = stock_name
    async def on_submit(self, itx):
        try:
            price = int(self.가격.value)
            if price < 1: raise ValueError
            if price > MAX_AMOUNT: raise OverflowError
        except (ValueError, OverflowError) as ex:
            return await itx.response.send_message(embed=err("입력 오류", str(ex)), ephemeral=True)
        old = stock_price(self.stock_name); stock_set_price(self.stock_name, price)
        # ⚠️ 수정: stock_set_price는 종목의 최소/최대 범위로 값을 clamp할 수 있어서
        #    입력값(price)이 아니라 실제로 반영된 값을 다시 조회해서 보여줘야 정확합니다.
        new_price = stock_price(self.stock_name)
        write_log(itx.user.id, None, f"주식가격설정:{self.stock_name}", new_price)
        note = "" if new_price == price else f"\n⚠️ 설정된 최소/최대 범위를 벗어나 `{new_price:,}원`으로 자동 조정되었습니다."
        await itx.response.send_message(
            embed=_e("📈  가격 설정", f"**{self.stock_name}** `{old:,}원` → `{new_price:,}원`{note}", C["orange"], "관리자"),
            ephemeral=True
        )

class AdminAddStockModal(discord.ui.Modal):
    종목명  = discord.ui.TextInput(label="종목명", placeholder="예: 퀘이사테크", max_length=20)
    초기가격 = discord.ui.TextInput(label="초기 가격 (원)", placeholder="예: 10000", max_length=12)
    최소가격 = discord.ui.TextInput(label="최소 가격", placeholder="비우면 초기가/10", max_length=12, required=False)
    최대가격 = discord.ui.TextInput(label="최대 가격", placeholder="비우면 초기가×10", max_length=12, required=False)
    def __init__(self): super().__init__(title="📈 새 주식 종목 추가")
    async def on_submit(self, itx):
        name = self.종목명.value.strip()
        try:
            price = int(self.초기가격.value)
            if price < 1: raise ValueError
            min_p = int(self.최소가격.value) if self.최소가격.value else max(1, price // 10)
            max_p = int(self.최대가격.value) if self.최대가격.value else price * 10
        except ValueError:
            return await itx.response.send_message(embed=err("입력 오류", "올바른 정수를 입력하세요."), ephemeral=True)
        # ⚠️ 수정: 최소가를 0 이하로 입력하면 이후 가격이 0원까지 떨어져
        #    무료로 무한정 매수하는 악용이나 차트의 0으로 나누기 오류로 이어질 수 있어 항상 1원 이상으로 보정
        min_p = max(1, min_p)
        max_p = max(max_p, min_p + 1)          # 최대가가 최소가보다 반드시 크도록 보정
        price = max(min_p, min(max_p, price))  # 초기가도 설정 범위 안으로 보정
        if stock_price(name) is not None:
            return await itx.response.send_message(embed=err("중복", f"**{name}** 은 이미 존재합니다."), ephemeral=True)
        cur.execute("INSERT INTO stocks (name, price, min_price, max_price, high_price, low_price) VALUES (?,?,?,?,?,?)",
                    (name, price, min_p, max_p, price, price))
        cur.execute("INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,0,0.0,?)",
                    (name, price, int(time.time())))
        conn.commit(); write_log(itx.user.id, None, f"주식추가:{name}", price)
        await itx.response.send_message(embed=_e("📈  종목 추가", f"**{name}** `{price:,}원` (범위: {min_p:,}~{max_p:,})", C["green"], "관리자"), ephemeral=True)

class AdminMoneyUserSelect(discord.ui.UserSelect):
    def __init__(self, mode):
        self.mode = mode
        label = {"add":"돈 추가할 유저","sub":"돈 차감할 유저","set":"돈 설정할 유저"}
        super().__init__(placeholder=label.get(mode,"유저 선택"), min_values=1, max_values=1)
    async def callback(self, itx):
        user = self.values[0]
        await itx.response.send_modal(AdminMoneyModal(self.mode, user.id, str(user)))

class AdminMoneySelectView(discord.ui.View):
    def __init__(self, mode):
        super().__init__(timeout=60)
        self.add_item(AdminMoneyUserSelect(mode))

class AdminStockSelectMenu(discord.ui.Select):
    def __init__(self, action):
        self.action = action
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        options = [discord.SelectOption(label=n, description=f"현재가: {p:,}원", emoji="📈") for n,p in rows] \
                  or [discord.SelectOption(label="(없음)", value="__none__")]
        ph = {"price":"가격 설정","delete":"삭제"}.get(action,"종목 선택")
        super().__init__(placeholder=ph, options=options, min_values=1, max_values=1)
    async def callback(self, itx):
        name = self.values[0]
        if name == "__none__": return await itx.response.send_message(embed=err("종목 없음"), ephemeral=True)
        if self.action == "price": await itx.response.send_modal(AdminStockPriceModal(name))
        elif self.action == "delete":
            cur.execute("DELETE FROM stocks WHERE name=?", (name,))
            cur.execute("DELETE FROM portfolio WHERE stock=?", (name,))
            cur.execute("DELETE FROM stock_history WHERE name=?", (name,))
            conn.commit(); write_log(itx.user.id, None, f"주식삭제:{name}", None)
            await itx.response.send_message(embed=_e("🗑️  삭제", f"**{name}** 삭제 완료", C["orange"], "관리자"), ephemeral=True)

class AdminStockSelectView(discord.ui.View):
    def __init__(self, action):
        super().__init__(timeout=60)
        self.add_item(AdminStockSelectMenu(action))

class BulkMoneyModal(discord.ui.Modal):
    금액 = discord.ui.TextInput(label="금액", placeholder="예: 100000", max_length=12)
    def __init__(self, mode):
        super().__init__(title=f"🌐 전체 {'지급' if mode=='add' else '차감'}")
        self.mode = mode
    async def on_submit(self, itx):
        try:
            amount = int(self.금액.value)
            if amount < 1 or amount > MAX_AMOUNT: raise ValueError
        except ValueError:
            return await itx.response.send_message(embed=err("입력 오류", "1~100억 사이 정수"), ephemeral=True)
        cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
        for uid in uids:
            if self.mode == "add": eco_add(uid, amount)
            else: eco_sub(uid, amount)
        action = "전체지급" if self.mode == "add" else "전체차감"
        write_log(itx.user.id, None, action, amount)
        await itx.response.send_message(embed=_e(f"🌐  {action}", f"**{len(uids)}명** `{amount:,}원` {'지급' if self.mode=='add' else '차감'}", C["purple"], "관리자"), ephemeral=True)

class BulkStockModal(discord.ui.Modal):
    퍼센트 = discord.ui.TextInput(label="변동률 (%)", placeholder="1~100", max_length=5)
    def __init__(self, mode):
        super().__init__(title=f"{'📈 전체 폭등' if mode=='up' else '📉 전체 폭락'}")
        self.mode = mode
    async def on_submit(self, itx):
        try:
            pct = float(self.퍼센트.value)
            if not (0 < pct <= 100): raise ValueError
        except ValueError:
            return await itx.response.send_message(embed=err("입력 오류", "1~100 사이"), ephemeral=True)
        cur.execute("SELECT name, price, min_price, max_price FROM stocks"); rows = cur.fetchall()
        now = int(time.time())
        for name, price, min_p, max_p in rows:
            np = max(min_p, min(max_p, int(price * (1 + (pct if self.mode=="up" else -pct)/100))))
            stock_set_price(name, np)
            cur.execute("INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,0,?,?)",
                        (name, np, pct if self.mode=="up" else -pct, now))
        conn.commit()
        action = f"전체폭등+{pct}%" if self.mode=="up" else f"전체폭락-{pct}%"
        write_log(itx.user.id, None, action, int(pct))
        sign = "▲" if self.mode=="up" else "▼"
        color = C["green"] if self.mode=="up" else C["red"]
        await itx.response.send_message(embed=_e(f"{'📈' if self.mode=='up' else '📉'}  {'폭등' if self.mode=='up' else '폭락'}", f"`{sign} {pct}%` ({len(rows)}종목)", color, "관리자"), ephemeral=True)

class UserMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)
    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="조회할 유저 선택")
    async def select_user(self, itx, select):
        user = select.values[0]; uid = user.id
        cash = eco_get(uid); daily = eco_get_daily(uid)
        daily_str = datetime.datetime.utcfromtimestamp(daily).strftime("%Y/%m/%d %H:%M UTC") if daily else "없음"
        cur.execute("SELECT stock, amount, buy_price FROM portfolio WHERE uid=?", (uid,))
        port_rows = cur.fetchall(); total_stock = 0; port_lines = []
        for s, amt, avg in port_rows:
            cp = stock_price(s) or 0; asset = cp*amt
            profit = ((cp-avg)/avg*100) if avg else 0
            total_stock += asset
            port_lines.append(f"> **{s}** {amt}주 | `{cp:,}원` | `{profit:+.1f}%`")
        gs = gstat_get(uid); total_g = gs["win"]+gs["lose"]+gs["draw"]
        wr = (gs["win"]/total_g*100) if total_g > 0 else 0
        e = _e(f"👤  {user} 자산 조회", color=C["blue"], footer="관리자 시스템")
        e.set_thumbnail(url=user.display_avatar.url)
        e.add_field(name="🪪  ID",         value=f"`{uid}`",                    inline=True)
        e.add_field(name="💵  현금",        value=f"`{cash:,}원`",               inline=True)
        e.add_field(name="📈  주식 자산",   value=f"`{total_stock:,}원`",        inline=True)
        e.add_field(name="💎  총 자산",     value=f"`{cash+total_stock:,}원`",   inline=True)
        e.add_field(name="📅  마지막 출석", value=daily_str,                     inline=True)
        e.add_field(name="🎮  틱택토",      value=f"승`{gs['win']}` 패`{gs['lose']}` 무`{gs['draw']}` ({wr:.0f}%)", inline=True)
        e.add_field(name="💼  보유 종목",   value="\n".join(port_lines)[:1020] if port_lines else "없음", inline=False)
        await itx.response.send_message(embed=e, ephemeral=True)

class MoneyMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)
    @discord.ui.button(label="➕ 돈 추가", style=discord.ButtonStyle.success)
    async def add(self, itx, _): await itx.response.send_message(embed=_e("💰  돈 추가","유저를 선택하세요.",C["green"],"관리자"), view=AdminMoneySelectView("add"), ephemeral=True)
    @discord.ui.button(label="➖ 돈 차감", style=discord.ButtonStyle.danger)
    async def sub(self, itx, _): await itx.response.send_message(embed=_e("💸  돈 차감","유저를 선택하세요.",C["red"],"관리자"), view=AdminMoneySelectView("sub"), ephemeral=True)
    @discord.ui.button(label="🔧 돈 설정", style=discord.ButtonStyle.primary)
    async def set_m(self, itx, _): await itx.response.send_message(embed=_e("🔧  돈 설정","유저를 선택하세요.",C["purple"],"관리자"), view=AdminMoneySelectView("set"), ephemeral=True)
    @discord.ui.button(label="🌐 전체 지급", style=discord.ButtonStyle.secondary)
    async def give_all(self, itx, _): await itx.response.send_modal(BulkMoneyModal("add"))
    @discord.ui.button(label="🌐 전체 차감", style=discord.ButtonStyle.secondary)
    async def sub_all(self, itx, _): await itx.response.send_modal(BulkMoneyModal("sub"))
    @discord.ui.button(label="🗑️ 경제 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_eco(self, itx, _):
        async def do(i):
            cur.execute("DELETE FROM economy"); conn.commit()
            write_log(i.user.id, None, "경제전체초기화", None)
            await i.followup.send(embed=_e("🗑️  완료","경제 데이터 초기화",C["red"],"관리자"), ephemeral=True)
        await itx.response.send_message(embed=_e("⚠️  확인","정말 모든 경제 데이터를 삭제하시겠습니까?",C["red"]), view=ConfirmView(do), ephemeral=True)
    @discord.ui.button(label="🗑️ 포트폴리오 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_port(self, itx, _):
        async def do(i):
            cur.execute("DELETE FROM portfolio"); conn.commit()
            write_log(i.user.id, None, "포트폴리오초기화", None)
            await i.followup.send(embed=_e("🗑️  완료","포트폴리오 초기화",C["red"],"관리자"), ephemeral=True)
        await itx.response.send_message(embed=_e("⚠️  확인","정말 모든 보유 주식을 삭제하시겠습니까?",C["red"]), view=ConfirmView(do), ephemeral=True)

class StockMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)
    @discord.ui.button(label="➕ 종목 추가", style=discord.ButtonStyle.success)
    async def add_s(self, itx, _): await itx.response.send_modal(AdminAddStockModal())
    @discord.ui.button(label="🗑️ 종목 삭제", style=discord.ButtonStyle.danger)
    async def del_s(self, itx, _): await itx.response.send_message(embed=_e("🗑️  삭제","종목 선택",C["red"],"관리자"), view=AdminStockSelectView("delete"), ephemeral=True)
    @discord.ui.button(label="💲 가격 설정", style=discord.ButtonStyle.primary)
    async def set_p(self, itx, _): await itx.response.send_message(embed=_e("💲  가격","종목 선택",C["orange"],"관리자"), view=AdminStockSelectView("price"), ephemeral=True)
    @discord.ui.button(label="📈 전체 폭등", style=discord.ButtonStyle.success, row=1)
    async def boom(self, itx, _): await itx.response.send_modal(BulkStockModal("up"))
    @discord.ui.button(label="📉 전체 폭락", style=discord.ButtonStyle.danger, row=1)
    async def crash(self, itx, _): await itx.response.send_modal(BulkStockModal("down"))
    @discord.ui.button(label="🔄 주식 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_s(self, itx, _):
        async def do(i):
            cur.execute("DELETE FROM stocks"); cur.execute("DELETE FROM stock_history"); cur.execute("DELETE FROM portfolio"); conn.commit()
            restore_default_stocks(); write_log(i.user.id, None, "주식전체초기화", None)
            await i.followup.send(embed=_e("🔄  완료","기본 종목 5개 복원",C["orange"],"관리자"), ephemeral=True)
        await itx.response.send_message(embed=_e("⚠️  확인","모든 주식·포트폴리오·히스토리가 삭제됩니다.",C["red"]), view=ConfirmView(do), ephemeral=True)

class AdminPanelView(discord.ui.View):
    def __init__(self): super().__init__(timeout=180)

    def _panel_embed(self):
        e = discord.Embed(title="⚙️  관리자 패널", description=(
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "> 💰 **돈 관리** — 유저 자금 추가·차감·설정\n"
            "> 📈 **주식 관리** — 종목 추가·삭제·가격 조정\n"
            "> 👤 **유저 관리** — 유저 자산 조회\n"
            "> 📊 **경제 로그** — 최근 조작 기록\n"
            "━━━━━━━━━━━━━━━━━━━━━━"
        ), color=C["purple"], timestamp=datetime.datetime.utcnow())
        cur.execute("SELECT COUNT(*) FROM economy"); uc = cur.fetchone()[0]
        cur.execute("SELECT SUM(money) FROM economy"); tm = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM stocks"); sc = cur.fetchone()[0]
        e.add_field(name="👥  등록 유저",   value=f"`{uc}명`",    inline=True)
        e.add_field(name="💵  총 유통 자금", value=f"`{tm:,}원`", inline=True)
        e.add_field(name="📈  종목 수",      value=f"`{sc}개`",    inline=True)
        e.set_footer(text="관리자 시스템 • Pollux"); return e

    @discord.ui.button(label="💰 돈 관리", style=discord.ButtonStyle.primary, row=0)
    async def money_mgmt(self, itx, _):
        if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        await itx.response.send_message(embed=_e("💰  돈 관리","아래 버튼으로 선택하세요.",C["purple"],"관리자"), view=MoneyMgmtView(), ephemeral=True)
    @discord.ui.button(label="📈 주식 관리", style=discord.ButtonStyle.success, row=0)
    async def stock_mgmt(self, itx, _):
        if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        await itx.response.send_message(embed=_e("📈  주식 관리","아래 버튼으로 선택하세요.",C["orange"],"관리자"), view=StockMgmtView(), ephemeral=True)
    @discord.ui.button(label="👤 유저 관리", style=discord.ButtonStyle.secondary, row=0)
    async def user_mgmt(self, itx, _):
        if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        await itx.response.send_message(embed=_e("👤  유저 관리","조회할 유저를 선택하세요.",C["blue"],"관리자"), view=UserMgmtView(), ephemeral=True)
    @discord.ui.button(label="📊 경제 로그", style=discord.ButtonStyle.secondary, row=1)
    async def eco_log(self, itx, _):
        if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY created_at DESC LIMIT 15")
        rows = cur.fetchall()
        if not rows: return await itx.response.send_message(embed=_e("📊  없음","기록이 없습니다.",C["blue"]), ephemeral=True)
        lines = []
        for admin_id, target_id, action, amount, ts in rows:
            t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
            amt_str = f" `{amount:,}원`" if amount else ""; target_str = f" → <@{target_id}>" if target_id else ""
            lines.append(f"`{t}` <@{admin_id}>{target_str} **{action}**{amt_str}")
        await itx.response.send_message(embed=_e("📊  관리자 로그 (최근 15건)","\n".join(lines),C["purple"],"관리자"), ephemeral=True)
    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, itx, _):
        if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        await itx.response.edit_message(embed=self._panel_embed(), view=self)
    @discord.ui.button(label="❌ 닫기", style=discord.ButtonStyle.danger, row=1)
    async def close(self, itx, _):
        await itx.response.edit_message(embed=_e("⚙️  패널 종료","관리자 패널을 닫았습니다.",C["blue"]), view=None)

# ── 관리자 슬래시 ──
@bot.tree.command(name="관리자패널", description="[오너 전용] 관리자 패널")
async def cmd_admin_panel(itx):
    if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    view = AdminPanelView()
    await itx.response.send_message(embed=view._panel_embed(), view=view, ephemeral=True)

@bot.tree.command(name="관리자돈추가", description="[오너 전용] 유저에게 돈 추가")
async def cmd_admin_add(itx, 유저: discord.Member, 금액: int):
    if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if not (1 <= 금액 <= MAX_AMOUNT): return await itx.response.send_message(embed=err("금액 오류"), ephemeral=True)
    before = eco_get(유저.id); eco_add(유저.id, 금액); write_log(itx.user.id, 유저.id, "돈추가", 금액)
    await itx.response.send_message(embed=_e("💰  돈 추가", f"{유저.mention}: `{before:,}원` → `{eco_get(유저.id):,}원`", C["purple"], "관리자"))

@bot.tree.command(name="전체지급", description="[오너 전용] 모든 유저에게 지급")
async def cmd_give_all(itx, 금액: int):
    if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if not (1 <= 금액 <= MAX_AMOUNT): return await itx.response.send_message(embed=err("금액 오류"), ephemeral=True)
    await itx.response.defer()
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_add(uid, 금액)
    write_log(itx.user.id, None, "전체지급", 금액)
    await itx.followup.send(embed=_e("🌐  전체 지급", f"**{len(uids)}명**에게 `{금액:,}원` 지급", C["purple"], "관리자"))

@bot.tree.command(name="경제로그", description="[오너 전용] 관리자 조작 로그")
async def cmd_eco_log(itx):
    if not is_owner(itx.user.id): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows: return await itx.response.send_message(embed=_e("📊  없음","기록이 없습니다.",C["blue"]), ephemeral=True)
    lines = []
    for aid, tid, action, amount, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        amt_str = f" `{amount:,}원`" if amount else ""; target_str = f" → <@{tid}>" if tid else ""
        lines.append(f"`{t}` <@{aid}>{target_str} **{action}**{amt_str}")
    await itx.response.send_message(embed=_e("📊  관리자 로그","\n".join(lines),C["purple"],"관리자"), ephemeral=True)

# ── 관리자 prefix ──
@bot.command(name="관리자패널", aliases=["adminpanel"])
async def pfx_admin_panel(ctx):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    view = AdminPanelView(); await ctx.send(embed=view._panel_embed(), view=view)

@bot.command(name="전체지급")
async def pfx_give_all(ctx, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if not (1 <= 금액 <= MAX_AMOUNT): return await ctx.send(embed=err("금액 오류"))
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_add(uid, 금액)
    write_log(ctx.author.id, None, "전체지급", 금액)
    await ctx.send(embed=_e("🌐  전체 지급", f"**{len(uids)}명**에게 `{금액:,}원` 지급", C["purple"], "관리자"))

@bot.command(name="경제로그", aliases=["adminlog"])
async def pfx_eco_log(ctx):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows: return await ctx.send(embed=_e("📊  없음","기록이 없습니다.",C["blue"]))
    lines = []
    for aid, tid, action, amount, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        amt_str = f" `{amount:,}원`" if amount else ""; target_str = f" → <@{tid}>" if tid else ""
        lines.append(f"`{t}` <@{aid}>{target_str} **{action}**{amt_str}")
    await ctx.send(embed=_e("📊  관리자 로그","\n".join(lines),C["purple"],"관리자"))

# ============================================================
# =========================  EVENTS  =========================
# ============================================================

_bot_ready_once = False  # on_ready 중복 실행 방지

@bot.event
async def on_ready():
    global _bot_ready_once
    if _bot_ready_once:
        print("⚠️  on_ready 재호출 무시 (재연결)")
        return
    _bot_ready_once = True

    init_db()
    await bot.tree.sync()

    # ── persistent view 등록 (Interaction Failed 해결 핵심) ──
    # ⚠️ 치명적 버그 수정: OddEvenView는 timeout=60짜리 "일회성 게임" 뷰라서
    #    discord.py의 View.is_persistent() 조건(timeout=None + 모든 아이템에 custom_id)을
    #    만족하지 못합니다. 예전 코드처럼 bot.add_view(OddEvenView(0, 0))을 호출하면
    #    ValueError("View is not persistent...")가 그 자리에서 발생하고,
    #    그 아래에 있는 stock_loop.start() 가 영원히 실행되지 않습니다.
    #    (주식 가격이 절대 변하지 않는 버그의 원인이었습니다)
    #    → OddEvenView는 등록하지 않고 StockMainView만 등록합니다.
    try:
        bot.add_view(StockMainView())
        print("🔘  Persistent view 등록 완료: StockMainView")
    except Exception as ex:
        print(f"[Persistent View 등록 오류] {ex}")

    # ── stock_loop: 이미 실행 중이면 스킵 ──
    if not stock_loop.is_running():
        stock_loop.start()
        print("📈  주식 변동 루프 시작 (1분 간격)")
    else:
        print("📈  주식 변동 루프 이미 실행 중")

    print(f"✅  {bot.user} ({bot.user.id}) 로그인 완료")
    print(f"👑  오너 ID: {', '.join(str(i) for i in OWNER_IDS) if OWNER_IDS else '(미설정)'}")

# ================== RUN ==================
if __name__ == "__main__":
    keep_alive()
    bot.run(TOKEN)
