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
matplotlib.use("Agg")  # 헤드리스 환경용 (GUI 없음)
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.font_manager as fm
from discord.ext import commands, tasks
from flask import Flask, jsonify

# ================== CONFIG ==================
TOKEN           = os.getenv("TOKEN")
DAILY_MONEY     = 500_000   # 출석 보상
SALARY_AMOUNT   = 100_000   # 월급
SALARY_COOLDOWN = 10        # 월급 쿨타임(초)
MAX_AMOUNT      = 10_000_000_000  # 입력 가능 최대 금액 (100억)

# 관리자 ID (Render 환경변수 OWNER_ID=1234,5678 형식)
OWNER_IDS: set[int] = {
    int(x.strip())
    for x in os.getenv("OWNER_ID", "").split(",")
    if x.strip().isdigit()
}

def is_owner(uid: int) -> bool:
    return uid in OWNER_IDS

salary_cd: dict[int, float] = {}

intents = discord.Intents.all()
bot     = commands.Bot(command_prefix="!", intents=intents, help_command=None)

# ================== KEEP ALIVE ==================
app = Flask(__name__)

@app.route("/")
def home(): return "Economy & Stock Bot - ONLINE", 200

@app.route("/ping")
def ping():
    return jsonify({
        "status": "alive",
        "timestamp": datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "service": "economy-stock"
    })

@app.route("/health")
def health(): return "OK", 200

def keep_alive():
    port = int(os.environ.get("PORT", 10000))
    print(f"🚀 Keep-Alive 서버 시작 (port {port})")
    Thread(
        target=lambda: app.run(host="0.0.0.0", port=port,
                               debug=False, use_reloader=False),
        daemon=True
    ).start()

# ================== DB ==================
conn = sqlite3.connect("economy_stock.db", check_same_thread=False)
cur  = conn.cursor()

def init_db():
    # 경제
    cur.execute("""CREATE TABLE IF NOT EXISTS economy (
        uid        INTEGER PRIMARY KEY,
        money      INTEGER DEFAULT 0,
        last_daily INTEGER DEFAULT 0
    )""")
    # 주식 시세
    cur.execute("""CREATE TABLE IF NOT EXISTS stocks (
        name  TEXT PRIMARY KEY,
        price INTEGER,
        min_price INTEGER DEFAULT 1,
        max_price INTEGER DEFAULT 10000000000,
        volume INTEGER DEFAULT 0,
        high_price INTEGER DEFAULT 0,
        low_price INTEGER DEFAULT 10000000000,
        change_pct REAL DEFAULT 0.0
    )""")
    # 보유 포트폴리오
    cur.execute("""CREATE TABLE IF NOT EXISTS portfolio (
        uid       INTEGER,
        stock     TEXT,
        amount    INTEGER,
        buy_price INTEGER,
        PRIMARY KEY (uid, stock)
    )""")
    # 주가 히스토리 (그래프용)
    cur.execute("""CREATE TABLE IF NOT EXISTS stock_history (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        name      TEXT,
        price     INTEGER,
        volume    INTEGER DEFAULT 0,
        change_pct REAL DEFAULT 0.0,
        recorded_at INTEGER  -- unix timestamp
    )""")
    # 관리자 조작 로그
    cur.execute("""CREATE TABLE IF NOT EXISTS admin_logs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id   INTEGER,
        target_id  INTEGER,
        action     TEXT,
        amount     INTEGER,
        created_at INTEGER
    )""")
    # 경제 이벤트 로그
    cur.execute("""CREATE TABLE IF NOT EXISTS economic_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        event_text TEXT,
        created_at INTEGER
    )""")
    conn.commit()

    # 마이그레이션: 기존 stocks 테이블에 컬럼 추가
    for col in ["min_price", "max_price", "volume", "high_price", "low_price", "change_pct"]:
        try:
            cur.execute(f"ALTER TABLE stocks ADD COLUMN {col} INTEGER DEFAULT 0")
        except:
            pass
    for col in ["volume", "change_pct"]:
        try:
            cur.execute(f"ALTER TABLE stock_history ADD COLUMN {col} INTEGER DEFAULT 0")
        except:
            pass

    # 기본 주식 데이터 (이미 있으면 무시)
    DEFAULT_STOCKS = {
        "Pollux전자": (10_000, 1_000, 100_000),
        "Qua게임즈":  (50_000, 5_000, 500_000),
        "냥냥코인":   (1_000, 100, 10_000),
        "디코테크":   (75_000, 7_500, 750_000),
        "Render엔터": (30_000, 3_000, 300_000),
    }
    for name, (price, min_p, max_p) in DEFAULT_STOCKS.items():
        cur.execute("INSERT OR IGNORE INTO stocks (name, price, min_price, max_price, high_price, low_price) VALUES (?,?,?,?,?,?)",
                    (name, price, min_p, max_p, price, price))
        cur.execute("SELECT COUNT(*) FROM stock_history WHERE name=?", (name,))
        if cur.fetchone()[0] == 0:
            cur.execute(
                "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
                (name, price, 0, 0.0, int(time.time()))
            )
    conn.commit()

# ================== EMBED HELPERS ==================
C = {
    "gold":    0xF1C40F,
    "green":   0x2ECC71,
    "red":     0xE74C3C,
    "blue":    0x3498DB,
    "purple":  0x9B59B6,
    "orange":  0xE67E22,
    "brand":   0x5865F2,
}

def _e(title, desc="", color=0x5865F2, footer="경제·주식 시스템"):
    e = discord.Embed(title=title, description=desc, color=color,
                      timestamp=datetime.datetime.utcnow())
    e.set_footer(text=footer)
    return e

def ok(t, d=""):  return _e(f"✅  {t}", d, C["green"])
def err(t, d=""): return _e(f"❌  {t}", d, C["red"])

# ================== ADMIN HELPERS ==================
def admin_deny_embed():
    return _e("🚫  권한 없음",
              "이 명령어는 **봇 오너**만 사용할 수 있습니다.\n"
              "Render 환경변수 `OWNER_ID` 를 확인하세요.",
              C["red"], "관리자 시스템")

def write_log(admin_id: int, target_id: int | None, action: str, amount: int | None = None):
    cur.execute(
        "INSERT INTO admin_logs (admin_id, target_id, action, amount, created_at) VALUES (?,?,?,?,?)",
        (admin_id, target_id, action, amount, int(time.time()))
    )
    conn.commit()
    print(f"[관리자] {action} | admin={admin_id} target={target_id} amount={amount}")

# ================== ECONOMY FUNCTIONS ==================
def eco_get(uid: int) -> int:
    cur.execute("SELECT money FROM economy WHERE uid=?", (uid,))
    r = cur.fetchone(); return r[0] if r else 0

def eco_set(uid: int, amount: int):
    amount = max(0, amount)
    cur.execute(
        "INSERT INTO economy (uid, money) VALUES (?,?) "
        "ON CONFLICT(uid) DO UPDATE SET money=excluded.money",
        (uid, amount)
    ); conn.commit()

def eco_add(uid: int, amount: int): eco_set(uid, eco_get(uid) + amount)
def eco_sub(uid: int, amount: int): eco_set(uid, eco_get(uid) - amount)

def eco_get_daily(uid: int) -> int:
    cur.execute("SELECT last_daily FROM economy WHERE uid=?", (uid,))
    r = cur.fetchone(); return r[0] if r else 0

def eco_set_daily(uid: int, ts: int):
    cur.execute(
        "INSERT INTO economy (uid, last_daily) VALUES (?,?) "
        "ON CONFLICT(uid) DO UPDATE SET last_daily=excluded.last_daily",
        (uid, ts)
    ); conn.commit()

# ================== STOCK FUNCTIONS ==================
def stock_price(name: str) -> int | None:
    cur.execute("SELECT price FROM stocks WHERE name=?", (name,))
    r = cur.fetchone(); return r[0] if r else None

def stock_set_price(name: str, price: int, change_pct: float = 0.0):
    """가격 설정 + high/low 자동 갱신"""
    cur.execute("SELECT high_price, low_price, min_price, max_price FROM stocks WHERE name=?", (name,))
    row = cur.fetchone()
    if not row: return
    high, low, min_p, max_p = row
    price = max(min_p, min(max_p, price))
    high = max(high, price)
    low = min(low, price)
    cur.execute(
        "UPDATE stocks SET price=?, high_price=?, low_price=?, change_pct=? WHERE name=?",
        (price, high, low, round(change_pct, 2), name)
    )
    conn.commit()

def portfolio_get(uid: int, stock: str) -> tuple[int, int]:
    """(보유량, 평균매입가) 반환"""
    cur.execute(
        "SELECT amount, buy_price FROM portfolio WHERE uid=? AND stock=?",
        (uid, stock)
    )
    r = cur.fetchone(); return (r[0], r[1]) if r else (0, 0)

def stock_buy(uid: int, stock: str, amount: int) -> tuple[bool, str | int]:
    price = stock_price(stock)
    if price is None: return False, "존재하지 않는 종목입니다."
    total = price * amount
    if eco_get(uid) < total: return False, "잔액이 부족합니다."

    eco_sub(uid, total)
    owned, avg = portfolio_get(uid, stock)
    new_amount = owned + amount
    new_avg = price if owned == 0 else int((owned * avg + amount * price) / new_amount)

    cur.execute(
        "INSERT OR REPLACE INTO portfolio VALUES (?,?,?,?)",
        (uid, stock, new_amount, new_avg)
    ); conn.commit()
    return True, total

def stock_sell(uid: int, stock: str, amount: int) -> tuple[bool, str | int]:
    owned, _ = portfolio_get(uid, stock)
    if owned < amount: return False, "보유 수량이 부족합니다."

    price = stock_price(stock)
    total = price * amount
    eco_add(uid, total)

    remain = owned - amount
    if remain <= 0:
        cur.execute("DELETE FROM portfolio WHERE uid=? AND stock=?", (uid, stock))
    else:
        cur.execute(
            "UPDATE portfolio SET amount=? WHERE uid=? AND stock=?",
            (remain, uid, stock)
        )
    conn.commit()
    return True, total

def restore_default_stocks():
    """주식 초기화 시 기본 종목 복원"""
    DEFAULT_STOCKS = {
        "Pollux전자": (10_000, 1_000, 100_000),
        "Qua게임즈":  (50_000, 5_000, 500_000),
        "냥냥코인":   (1_000, 100, 10_000),
        "디코테크":   (75_000, 7_500, 750_000),
        "Render엔터": (30_000, 3_000, 300_000),
    }
    for name, (price, min_p, max_p) in DEFAULT_STOCKS.items():
        cur.execute(
            "INSERT OR IGNORE INTO stocks (name, price, min_price, max_price, high_price, low_price) VALUES (?,?,?,?,?,?)",
            (name, price, min_p, max_p, price, price)
        )
        cur.execute("SELECT COUNT(*) FROM stock_history WHERE name=?", (name,))
        if cur.fetchone()[0] == 0:
            cur.execute(
                "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
                (name, price, 0, 0.0, int(time.time()))
            )
    conn.commit()

# ================== 경제 이벤트 시스템 ==================
ECONOMIC_EVENTS = [
    {"text": "📉 **경기 침체 발생!** 모든 주식이 하락세를 보입니다.", "pct_range": (-5.0, -1.0), "all": True},
    {"text": "🚀 **AI 산업 호황!** 기술주가 급등합니다.", "pct_range": (3.0, 10.0), "all": False},
    {"text": "⛽ **유가 급등!** 에너지 관련주가 요동칩니다.", "pct_range": (-3.0, 3.0), "all": True},
    {"text": "🏦 **금리 인상 발표!** 시장이 충격을 받습니다.", "pct_range": (-8.0, -3.0), "all": True},
    {"text": "🌍 **글로벌 무역 분쟁 완화!** 전 종목 상승.", "pct_range": (2.0, 7.0), "all": True},
    {"text": "🦠 **신종 바이러스 우려!** 투자 심리 위축.", "pct_range": (-7.0, -2.0), "all": True},
    {"text": "💎 **코인 랠리!** 암호화폐 급등.", "pct_range": (5.0, 15.0), "all": False},
    {"text": "🛒 **소비 지표 호조!** 경기 소비재 강세.", "pct_range": (1.0, 5.0), "all": True},
]

def trigger_random_event() -> str | None:
    """10% 확률로 랜덤 경제 이벤트 발생, 이벤트 메시지 반환"""
    if random.random() < 0.10:  # 10% 확률
        event = random.choice(ECONOMIC_EVENTS)
        pct = random.uniform(*event["pct_range"])
        cur.execute("SELECT name, price, min_price, max_price FROM stocks")
        rows = cur.fetchall()
        count = 0
        for name, price, min_p, max_p in rows:
            if event["all"] or random.random() < 0.5:
                new_price = max(min_p, min(max_p, int(price * (1 + pct / 100))))
                stock_set_price(name, new_price, pct)
                count += 1
        conn.commit()
        # 이벤트 로그 저장
        cur.execute(
            "INSERT INTO economic_events (event_text, created_at) VALUES (?,?)",
            (event["text"], int(time.time()))
        )
        conn.commit()
        return f"{event['text']}\n> `{count}종목` 영향 (변동률: `{pct:+.2f}%`)"
    return None

# ================== 자동 주가 변동 루프 (tasks.loop) ==================
@tasks.loop(minutes=1)
async def stock_loop():
    """1분마다 모든 주식 가격 변동 + 히스토리 기록 + 경제 이벤트 체크"""
    now = int(time.time())
    cur.execute("SELECT name, price, min_price, max_price FROM stocks")
    rows = cur.fetchall()
    for name, old_price, min_p, max_p in rows:
        # 기본 변동: -3% ~ +3%
        pct = random.uniform(-3.0, 3.0)
        # 급등/급락 확률 (8%)
        if random.random() < 0.08:
            pct = random.choice([random.uniform(-15.0, -8.0), random.uniform(8.0, 15.0)])
        new_price = max(min_p, min(max_p, int(old_price * (1 + pct / 100))))
        volume = random.randint(100, 10000)
        stock_set_price(name, new_price, pct)
        # 히스토리 기록
        cur.execute(
            "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
            (name, new_price, volume, round(pct, 2), now)
        )
        # 최근 288개 (24시간치, 1분 간격) 유지
        cur.execute("""
            DELETE FROM stock_history WHERE id IN (
                SELECT id FROM stock_history WHERE name=?
                ORDER BY recorded_at DESC LIMIT -1 OFFSET 288
            )
        """, (name,))
    conn.commit()

    # 랜덤 경제 이벤트 체크
    event_msg = trigger_random_event()
    if event_msg:
        print(f"[경제이벤트] {event_msg[:80]}...")

@stock_loop.before_loop
async def before_stock_loop():
    await bot.wait_until_ready()

# ================== 홀짝 버튼 View ==================
class OddEvenView(discord.ui.View):
    def __init__(self, owner_id: int, bet: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.bet      = bet

    async def _play(self, itx: discord.Interaction, choice: str):
        if itx.user.id != self.owner_id:
            return await itx.response.send_message(
                embed=err("다른 사람의 게임입니다."), ephemeral=True
            )
        num    = random.randint(1, 10)
        result = "짝" if num % 2 == 0 else "홀"
        for child in self.children:
            child.disabled = True
        if choice == result:
            eco_add(itx.user.id, self.bet)
            e = _e(f"🎉  홀짝 승리! (+{self.bet:,}원)",
                   f"숫자 **{num}** ({result}) — 배팅 `{self.bet:,}원` 획득!",
                   C["green"])
        else:
            eco_sub(itx.user.id, self.bet)
            e = _e(f"😢  홀짝 패배 (-{self.bet:,}원)",
                   f"숫자 **{num}** ({result}) — 배팅 `{self.bet:,}원` 차감",
                   C["red"])
        e.set_footer(text=f"현재 잔액: {eco_get(itx.user.id):,}원")
        await itx.response.edit_message(embed=e, view=self)

    @discord.ui.button(label="홀", emoji="🔵", style=discord.ButtonStyle.blurple)
    async def odd(self, itx: discord.Interaction, _: discord.ui.Button):
        await self._play(itx, "홀")

    @discord.ui.button(label="짝", emoji="🔴", style=discord.ButtonStyle.danger)
    async def even(self, itx: discord.Interaction, _: discord.ui.Button):
        await self._play(itx, "짝")

# ============================================================
# =====================  SLASH COMMANDS  =====================
# ============================================================

# ── 경제 ──

@bot.tree.command(name="출석", description="하루 1회 출석 보상을 받습니다.")
async def cmd_daily(itx: discord.Interaction):
    now  = int(time.time())
    last = eco_get_daily(itx.user.id)
    if now - last < 86400:
        remain = 86400 - (now - last)
        h, m = remain // 3600, (remain % 3600) // 60
        return await itx.response.send_message(
            embed=err("이미 출석 완료", f"**{h}시간 {m}분** 후 다시 가능합니다."), ephemeral=True
        )
    eco_add(itx.user.id, DAILY_MONEY)
    eco_set_daily(itx.user.id, now)
    await itx.response.send_message(embed=ok(
        "출석 완료!",
        f"💰 **{DAILY_MONEY:,}원** 지급!\n현재 잔액: **`{eco_get(itx.user.id):,}원`**"
    ))

@bot.tree.command(name="월급", description="월급을 받습니다. (쿨타임 10초)")
async def cmd_salary(itx: discord.Interaction):
    now  = time.time()
    last = salary_cd.get(itx.user.id, 0.0)
    if now - last < SALARY_COOLDOWN:
        remain = int(SALARY_COOLDOWN - (now - last))
        return await itx.response.send_message(
            embed=err("쿨타임", f"**{remain}초** 후 다시 받을 수 있습니다."), ephemeral=True
        )
    salary_cd[itx.user.id] = now
    eco_add(itx.user.id, SALARY_AMOUNT)
    await itx.response.send_message(embed=_e(
        "💼  월급 지급",
        f"`{SALARY_AMOUNT:,}원` 지급!\n현재 잔액: **`{eco_get(itx.user.id):,}원`**",
        C["purple"]
    ))

@bot.tree.command(name="잔액", description="보유 금액을 확인합니다.")
async def cmd_balance(itx: discord.Interaction, 유저: discord.Member = None):
    user = 유저 or itx.user
    e = discord.Embed(title="💰  잔액 확인", color=C["gold"],
                      timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="👤  유저",      value=user.mention,             inline=True)
    e.add_field(name="💵  보유 금액", value=f"`{eco_get(user.id):,}원`", inline=True)
    e.set_footer(text="경제·주식 시스템")
    await itx.response.send_message(embed=e)

@bot.tree.command(name="송금", description="다른 유저에게 돈을 송금합니다.")
async def cmd_transfer(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if 유저.bot or 유저.id == itx.user.id:
        return await itx.response.send_message(
            embed=err("송금 불가", "자신 또는 봇에게는 송금할 수 없습니다."), ephemeral=True
        )
    if 금액 <= 0:
        return await itx.response.send_message(
            embed=err("금액 오류", "1원 이상 입력하세요."), ephemeral=True
        )
    if eco_get(itx.user.id) < 금액:
        return await itx.response.send_message(
            embed=err("잔액 부족", f"현재 잔액: `{eco_get(itx.user.id):,}원`"), ephemeral=True
        )
    eco_sub(itx.user.id, 금액)
    eco_add(유저.id, 금액)
    e = ok("송금 완료", f"{itx.user.mention} → {유저.mention}\n금액: **`{금액:,}원`**")
    e.add_field(name="💳  내 잔액", value=f"`{eco_get(itx.user.id):,}원`", inline=True)
    await itx.response.send_message(embed=e)

@bot.tree.command(name="홀짝", description="홀짝 도박 게임 (버튼 방식)")
async def cmd_odd_even(itx: discord.Interaction, 금액: int):
    if 금액 <= 0:
        return await itx.response.send_message(
            embed=err("금액 오류", "1원 이상 입력하세요."), ephemeral=True
        )
    if eco_get(itx.user.id) < 금액:
        return await itx.response.send_message(
            embed=err("잔액 부족", f"현재 잔액: `{eco_get(itx.user.id):,}원`"), ephemeral=True
        )
    e = _e("🎲  홀짝 게임",
           f"배팅 금액: **`{금액:,}원`**\n홀 또는 짝을 선택하세요!",
           C["brand"])
    e.set_footer(text=f"현재 잔액: {eco_get(itx.user.id):,}원")
    await itx.response.send_message(embed=e, view=OddEvenView(itx.user.id, 금액))

@bot.tree.command(name="돈순위", description="서버 재산 순위 TOP 10")
async def cmd_money_rank(itx: discord.Interaction):
    cur.execute("SELECT uid, money FROM economy ORDER BY money DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await itx.response.send_message(
            embed=_e("ℹ️  데이터 없음", "아직 경제 활동 기록이 없습니다.", C["blue"]), ephemeral=True
        )
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    desc = "\n".join(
        f"{medals.get(i, f'`{i:2d}.`')} <@{uid}> — **`{money:,}원`**"
        for i, (uid, money) in enumerate(rows, 1)
    )
    await itx.response.send_message(embed=_e("🏆  재산 순위 TOP 10", desc, C["gold"]))

# ── 주식 ──

# ── 그래프 생성 헬퍼 ──
def make_stock_chart(stock_name: str) -> io.BytesIO | None:
    """주어진 종목의 히스토리로 차트를 그려 BytesIO 반환. 데이터 없으면 None."""
    cur.execute(
        "SELECT price, recorded_at FROM stock_history WHERE name=? ORDER BY recorded_at ASC",
        (stock_name,)
    )
    rows = cur.fetchall()
    if len(rows) < 2:
        return None

    prices = [r[0] for r in rows]
    times  = [datetime.datetime.utcfromtimestamp(r[1]) for r in rows]

    # 색상: 시작 대비 현재가 상승이면 초록, 하락이면 빨강
    line_color  = "#2ECC71" if prices[-1] >= prices[0] else "#E74C3C"
    fill_color  = "#2ECC7130" if prices[-1] >= prices[0] else "#E74C3C30"

    fig, ax = plt.subplots(figsize=(10, 4))
    fig.patch.set_facecolor("#2B2D31")   # Discord 다크모드 배경
    ax.set_facecolor("#2B2D31")

    ax.plot(times, prices, color=line_color, linewidth=2.0, zorder=3)
    ax.fill_between(times, prices, min(prices), color=fill_color, zorder=2)

    # 현재가 마커
    ax.scatter([times[-1]], [prices[-1]], color=line_color, s=60, zorder=4)
    ax.annotate(
        f"{prices[-1]:,}원",
        xy=(times[-1], prices[-1]),
        xytext=(6, 4), textcoords="offset points",
        color="white", fontsize=9, fontweight="bold"
    )

    # 축 스타일
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d %H:%M"))
    fig.autofmt_xdate(rotation=30, ha="right")
    ax.tick_params(colors="white", labelsize=8)
    for spine in ax.spines.values():
        spine.set_edgecolor("#3F4147")

    ax.yaxis.set_major_formatter(
        plt.FuncFormatter(lambda x, _: f"{int(x):,}원")
    )
    ax.yaxis.label.set_color("white")
    ax.grid(color="#3F4147", linestyle="--", linewidth=0.5, alpha=0.7)

    # 변동률
    change_pct = (prices[-1] - prices[0]) / prices[0] * 100
    sign = "▲" if change_pct >= 0 else "▼"
    ax.set_title(
        f"{stock_name}  {sign} {abs(change_pct):.2f}%",
        color="white", fontsize=13, fontweight="bold", pad=10
    )

    plt.tight_layout()
    buf = io.BytesIO()
    plt.savefig(buf, format="png", dpi=130, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf

# ── 그래프용 종목 드롭다운 ──
class GraphSelectMenu(discord.ui.Select):
    def __init__(self):
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        options = [
            discord.SelectOption(label=name, description=f"현재가: {price:,}원", emoji="📊")
            for name, price in rows
        ]
        super().__init__(placeholder="그래프를 볼 종목을 선택하세요", options=options,
                         min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        await itx.response.defer(ephemeral=True)
        stock_name = self.values[0]
        buf = make_stock_chart(stock_name)
        if buf is None:
            return await itx.followup.send(
                embed=_e("📊  데이터 부족",
                         f"**{stock_name}** 의 히스토리가 아직 부족합니다.\n"
                         "1분마다 데이터가 쌓이니 잠시 후 다시 시도해주세요.", C["blue"]),
                ephemeral=True
            )
        cur.execute(
            "SELECT price, change_pct, volume, recorded_at FROM stock_history WHERE name=? ORDER BY recorded_at ASC",
            (stock_name,)
        )
        rows = cur.fetchall()
        prices     = [r[0] for r in rows]
        changes    = [r[1] for r in rows]
        volumes    = [r[2] for r in rows]
        first_t    = datetime.datetime.utcfromtimestamp(rows[0][3]).strftime("%m/%d %H:%M")
        last_t     = datetime.datetime.utcfromtimestamp(rows[-1][3]).strftime("%m/%d %H:%M")
        change     = prices[-1] - prices[0]
        change_pc  = changes[-1]
        sign       = "▲" if change >= 0 else "▼"
        color      = C["green"] if change >= 0 else C["red"]

        # 최고가/최저가
        high_price = max(prices)
        low_price  = min(prices)
        avg_volume = sum(volumes) // len(volumes) if volumes else 0

        e = discord.Embed(title=f"📊  {stock_name} 주가 차트", color=color,
                          timestamp=datetime.datetime.utcnow())
        e.add_field(name="💰  현재가",  value=f"`{prices[-1]:,}원`",              inline=True)
        e.add_field(name="📉  시작가",  value=f"`{prices[0]:,}원`",               inline=True)
        e.add_field(name="📈  변동",    value=f"`{sign} {abs(change):,}원 ({change_pc:+.2f}%)`", inline=True)
        e.add_field(name="⬆️  최고가",  value=f"`{high_price:,}원`",              inline=True)
        e.add_field(name="⬇️  최저가",  value=f"`{low_price:,}원`",               inline=True)
        e.add_field(name="📦  평균거래량", value=f"`{avg_volume:,}주`",           inline=True)
        e.add_field(name="📅  기간",    value=f"`{first_t} ~ {last_t}`",          inline=True)
        e.add_field(name="📊  데이터",  value=f"`{len(rows)}개` (1분 간격)",      inline=True)
        e.set_image(url="attachment://chart.png")
        e.set_footer(text=f"자동 업데이트 중 • 1분 간격")

        await itx.followup.send(
            embed=e, file=discord.File(buf, filename="chart.png"), ephemeral=True
        )

class GraphSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=60)
        self.add_item(GraphSelectMenu())

# ── 수량 입력 모달 ──
class StockAmountModal(discord.ui.Modal):
    수량 = discord.ui.TextInput(
        label="수량 입력",
        placeholder="구매/판매할 주식 수를 입력하세요",
        min_length=1, max_length=10
    )

    def __init__(self, action: str, stock_name: str):
        super().__init__(title=f"{'📈 구매' if action == 'buy' else '💸 판매'} — {stock_name}")
        self.action     = action
        self.stock_name = stock_name

    async def on_submit(self, itx: discord.Interaction):
        try:
            amount = int(self.수량.value)
            if amount <= 0: raise ValueError
        except ValueError:
            return await itx.response.send_message(
                embed=err("수량 오류", "1 이상의 정수를 입력하세요."), ephemeral=True
            )

        if self.action == "buy":
            ok_flag, result = stock_buy(itx.user.id, self.stock_name, amount)
            if not ok_flag:
                return await itx.response.send_message(embed=err("구매 실패", result), ephemeral=True)
            price = stock_price(self.stock_name)
            e = _e("📈  주식 구매 완료",
                   f"**종목:** {self.stock_name}\n**수량:** {amount}주\n"
                   f"**단가:** `{price:,}원`\n**합계:** `{result:,}원`",
                   C["green"])
        else:
            ok_flag, result = stock_sell(itx.user.id, self.stock_name, amount)
            if not ok_flag:
                return await itx.response.send_message(embed=err("판매 실패", result), ephemeral=True)
            e = _e("💸  주식 판매 완료",
                   f"**종목:** {self.stock_name}\n**수량:** {amount}주\n"
                   f"**판매 금액:** `{result:,}원`",
                   C["orange"])

        e.set_footer(text=f"현재 잔액: {eco_get(itx.user.id):,}원")
        await itx.response.send_message(embed=e, ephemeral=True)

# ── 종목 선택 드롭다운 ──
class StockSelectMenu(discord.ui.Select):
    def __init__(self, action: str):
        self.action = action
        cur.execute("SELECT name, price, change_pct FROM stocks ORDER BY name")
        rows = cur.fetchall()
        options = []
        for name, price, change_pct in rows:
            sign = "▲" if change_pct >= 0 else "▼"
            desc = f"현재가: {price:,}원 ({sign}{abs(change_pct):.1f}%)"
            options.append(discord.SelectOption(label=name, description=desc[:100], emoji="📈"))
        label = "구매할 종목을 선택하세요" if action == "buy" else "판매할 종목을 선택하세요"
        super().__init__(placeholder=label, options=options, min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        stock_name = self.values[0]
        await itx.response.send_modal(StockAmountModal(self.action, stock_name))

class StockSelectView(discord.ui.View):
    def __init__(self, action: str):
        super().__init__(timeout=60)
        self.add_item(StockSelectMenu(action))

# ── 메인 주식 패널 버튼 ──
class StockPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    def _market_embed(self) -> discord.Embed:
        cur.execute("SELECT name, price, change_pct, volume, high_price, low_price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        desc_lines = []
        for name, price, change_pct, volume, high, low in rows:
            sign = "▲" if change_pct >= 0 else "▼"
            color_mark = "🟢" if change_pct >= 0 else "🔴"
            desc_lines.append(
                f"{color_mark} **{name}**\n"
                f"> 현재가: `{price:,}원` | 변동: `{sign}{abs(change_pct):.1f}%`\n"
                f"> 거래량: `{volume:,}주` | 최고: `{high:,}원` / 최저: `{low:,}원`\n"
            )
        desc = "\n".join(desc_lines) if desc_lines else "등록된 종목이 없습니다."
        e = _e("📊  주식 시장", desc, C["blue"])
        e.set_footer(text="1분마다 시세가 자동으로 변동됩니다.")
        return e

    @discord.ui.button(label="구매", emoji="📈", style=discord.ButtonStyle.success)
    async def buy_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("📈  종목 선택", "구매할 종목을 드롭다운에서 선택하세요.", C["green"]),
            view=StockSelectView("buy"), ephemeral=True
        )

    @discord.ui.button(label="판매", emoji="💸", style=discord.ButtonStyle.danger)
    async def sell_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        cur.execute("SELECT stock FROM portfolio WHERE uid=?", (itx.user.id,))
        if not cur.fetchone():
            return await itx.response.send_message(
                embed=err("보유 주식 없음", "판매할 주식이 없습니다."), ephemeral=True
            )
        await itx.response.send_message(
            embed=_e("💸  종목 선택", "판매할 종목을 드롭다운에서 선택하세요.", C["orange"]),
            view=StockSelectView("sell"), ephemeral=True
        )

    @discord.ui.button(label="내 주식", emoji="💼", style=discord.ButtonStyle.primary)
    async def my_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        cur.execute(
            "SELECT stock, amount, buy_price FROM portfolio WHERE uid=? ORDER BY stock",
            (itx.user.id,)
        )
        rows = cur.fetchall()
        if not rows:
            return await itx.response.send_message(
                embed=_e("📭  보유 주식 없음", "보유 중인 주식이 없습니다.", C["blue"]), ephemeral=True
            )
        desc = ""
        total_asset = 0
        for stock, amount, avg in rows:
            current = stock_price(stock) or 0
            asset   = current * amount
            profit  = ((current - avg) / avg * 100) if avg else 0
            total_asset += asset
            emoji = "📈" if profit >= 0 else "📉"
            desc += (
                f"{emoji} **{stock}**\n"
                f"> 보유: `{amount}주` | 평균가: `{avg:,}원` | 현재가: `{current:,}원`\n"
                f"> 수익률: `{profit:+.2f}%` | 평가액: `{asset:,}원`\n\n"
            )
        e = _e(f"💼  {itx.user.display_name}의 주식", desc, C["gold"])
        e.set_thumbnail(url=itx.user.display_avatar.url)
        e.set_footer(text=f"총 주식 자산: {total_asset:,}원")
        await itx.response.send_message(embed=e, ephemeral=True)

    @discord.ui.button(label="랭킹", emoji="🏆", style=discord.ButtonStyle.secondary)
    async def rank_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        cur.execute("SELECT uid, money FROM economy")
        ranking = []
        for uid, cash in cur.fetchall():
            total = cash
            cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
            for stock, amount in cur.fetchall():
                total += (stock_price(stock) or 0) * amount
            ranking.append((uid, total))
        ranking.sort(key=lambda x: x[1], reverse=True)
        if not ranking:
            return await itx.response.send_message(
                embed=_e("ℹ️  데이터 없음", "아직 자산 기록이 없습니다.", C["blue"]), ephemeral=True
            )
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        desc = "\n".join(
            f"{medals.get(i, f'`{i:2d}.`')} <@{uid}> ─ **`{total:,}원`**"
            for i, (uid, total) in enumerate(ranking[:10], 1)
        )
        await itx.response.send_message(
            embed=_e("🏆  주식 자산 랭킹 TOP 10", desc, C["orange"]), ephemeral=True
        )

    @discord.ui.button(label="차트", emoji="📊", style=discord.ButtonStyle.secondary)
    async def chart_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("📊  차트 보기", "차트를 볼 종목을 선택하세요.", C["blue"]),
            view=GraphSelectView(), ephemeral=True
        )

    @discord.ui.button(label="📰 경제뉴스", style=discord.ButtonStyle.secondary, row=1)
    async def news_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        cur.execute(
            "SELECT event_text, created_at FROM economic_events ORDER BY created_at DESC LIMIT 10"
        )
        rows = cur.fetchall()
        if not rows:
            return await itx.response.send_message(
                embed=_e("📰  경제 뉴스", "최근 경제 이벤트가 없습니다.", C["blue"]), ephemeral=True
            )
        lines = []
        for text, ts in rows:
            t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
            lines.append(f"`{t}` {text}")
        await itx.response.send_message(
            embed=_e("📰  최근 경제 뉴스 (10건)", "\n\n".join(lines), C["orange"]), ephemeral=True
        )

    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.edit_message(embed=self._market_embed(), view=self)

@bot.tree.command(name="주식", description="주식 시장을 엽니다. 구매·판매·조회·차트를 버튼으로!")
async def cmd_stock_panel(itx: discord.Interaction):
    view = StockPanelView()
    await itx.response.send_message(embed=view._market_embed(), view=view)

@bot.tree.command(name="주식그래프", description="특정 종목의 주가 차트를 봅니다.")
async def cmd_stock_graph_slash(itx: discord.Interaction, 종목명: str):
    await itx.response.defer(ephemeral=True)
    buf = make_stock_chart(종목명)
    if buf is None:
        return await itx.followup.send(
            embed=err("데이터 부족", f"`{종목명}`의 히스토리가 부족합니다."), ephemeral=True
        )
    await itx.followup.send(file=discord.File(buf, filename="chart.png"), ephemeral=True)

@bot.tree.command(name="주식순위", description="변동률 기준 주식 랭킹을 보여줍니다.")
async def cmd_stock_rank_slash(itx: discord.Interaction):
    cur.execute("SELECT name, price, change_pct, volume FROM stocks ORDER BY change_pct DESC")
    rows = cur.fetchall()
    if not rows:
        return await itx.response.send_message(embed=_e("ℹ️  없음", "종목이 없습니다.", C["blue"]), ephemeral=True)
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}
    lines = []
    for i, (name, price, change_pct, volume) in enumerate(rows[:10]):
        sign = "▲" if change_pct >= 0 else "▼"
        emoji = medals.get(i, f"`{i+1}.`")
        lines.append(f"{emoji} **{name}** `{price:,}원` {sign}{abs(change_pct):.2f}% (거래량: {volume:,})")
    await itx.response.send_message(
        embed=_e("🏆  주식 변동률 TOP 10", "\n".join(lines), C["gold"])
    )

# ── prefix 주식 명령어 ──

@bot.command(name="주식", aliases=["stocks", "주식목록"])
async def pfx_stock(ctx: commands.Context):
    view = StockPanelView()
    await ctx.send(embed=view._market_embed(), view=view)

@bot.command(name="주식그래프", aliases=["stockgraph", "차트"])
async def pfx_stock_graph(ctx: commands.Context, *, 종목명: str = ""):
    if not 종목명:
        return await ctx.send(embed=err("사용법", "`!주식그래프 종목명` 예: `!주식그래프 Pollux전자`"))
    async with ctx.typing():
        buf = make_stock_chart(종목명)
        if buf is None:
            return await ctx.send(embed=err("데이터 부족", f"`{종목명}`의 히스토리가 부족합니다."))
        await ctx.send(file=discord.File(buf, filename="chart.png"))

@bot.command(name="주식순위", aliases=["stockrank"])
async def pfx_stock_rank(ctx: commands.Context):
    cur.execute("SELECT name, price, change_pct, volume FROM stocks ORDER BY change_pct DESC")
    rows = cur.fetchall()
    if not rows:
        return await ctx.send(embed=_e("ℹ️  없음", "종목이 없습니다.", C["blue"]))
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}
    lines = []
    for i, (name, price, change_pct, volume) in enumerate(rows[:10]):
        sign = "▲" if change_pct >= 0 else "▼"
        emoji = medals.get(i, f"`{i+1}.`")
        lines.append(f"{emoji} **{name}** `{price:,}원` {sign}{abs(change_pct):.2f}% (거래량: {volume:,})")
    await ctx.send(embed=_e("🏆  주식 변동률 TOP 10", "\n".join(lines), C["gold"]))

@bot.command(name="주식구매", aliases=["buy"])
async def pfx_stock_buy(ctx: commands.Context):
    await ctx.send(embed=_e("📈  주식 구매", "`/주식` 또는 `!주식` 명령어로 패널을 열고 **구매** 버튼을 눌러주세요!", C["blue"]))

@bot.command(name="주식판매", aliases=["sell"])
async def pfx_stock_sell(ctx: commands.Context):
    await ctx.send(embed=_e("💸  주식 판매", "`/주식` 또는 `!주식` 명령어로 패널을 열고 **판매** 버튼을 눌러주세요!", C["blue"]))

@bot.command(name="내주식", aliases=["portfolio"])
async def pfx_my_stock(ctx: commands.Context):
    cur.execute(
        "SELECT stock, amount, buy_price FROM portfolio WHERE uid=? ORDER BY stock",
        (ctx.author.id,)
    )
    rows = cur.fetchall()
    if not rows:
        return await ctx.send(embed=_e("📭  보유 주식 없음", "보유 중인 주식이 없습니다.", C["blue"]))
    desc        = ""
    total_asset = 0
    for stock, amount, avg in rows:
        current = stock_price(stock) or 0
        asset   = current * amount
        profit  = ((current - avg) / avg * 100) if avg else 0
        total_asset += asset
        emoji = "📈" if profit >= 0 else "📉"
        desc += (
            f"{emoji} **{stock}**\n"
            f"> 보유: `{amount}주` | 평균가: `{avg:,}원` | 현재가: `{current:,}원`\n"
            f"> 수익률: `{profit:+.2f}%` | 평가액: `{asset:,}원`\n\n"
        )
    e = _e(f"💼  {ctx.author.display_name}의 주식", desc, C["gold"])
    e.set_thumbnail(url=ctx.author.display_avatar.url)
    e.set_footer(text=f"총 주식 자산: {total_asset:,}원")
    await ctx.send(embed=e)

@bot.command(name="주식랭킹", aliases=["stockrankfull"])
async def pfx_stock_rank_full(ctx: commands.Context):
    cur.execute("SELECT uid, money FROM economy")
    ranking = []
    for uid, cash in cur.fetchall():
        total = cash
        cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
        for stock, amount in cur.fetchall():
            total += (stock_price(stock) or 0) * amount
        ranking.append((uid, total))
    ranking.sort(key=lambda x: x[1], reverse=True)
    if not ranking:
        return await ctx.send(embed=_e("ℹ️  데이터 없음", "아직 자산 기록이 없습니다.", C["blue"]))
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    desc = "\n".join(
        f"{medals.get(i, f'`{i:2d}.`')} <@{uid}> ─ **`{total:,}원`**"
        for i, (uid, total) in enumerate(ranking[:10], 1)
    )
    await ctx.send(embed=_e("🏆  주식 자산 랭킹 TOP 10", desc, C["orange"]))

# ============================================================
# ====================  PREFIX COMMANDS  =====================
# ============================================================

@bot.command(name="출석", aliases=["daily"])
async def pfx_daily(ctx: commands.Context):
    now  = int(time.time())
    last = eco_get_daily(ctx.author.id)
    if now - last < 86400:
        remain = 86400 - (now - last)
        h, m = remain // 3600, (remain % 3600) // 60
        return await ctx.send(embed=err("이미 출석 완료", f"**{h}시간 {m}분** 후 다시 가능합니다."))
    eco_add(ctx.author.id, DAILY_MONEY)
    eco_set_daily(ctx.author.id, now)
    await ctx.send(embed=ok(
        "출석 완료!",
        f"💰 **{DAILY_MONEY:,}원** 지급!\n현재 잔액: **`{eco_get(ctx.author.id):,}원`**"
    ))

@bot.command(name="월급", aliases=["salary"])
async def pfx_salary(ctx: commands.Context):
    now  = time.time()
    last = salary_cd.get(ctx.author.id, 0.0)
    if now - last < SALARY_COOLDOWN:
        remain = int(SALARY_COOLDOWN - (now - last))
        return await ctx.send(embed=err("쿨타임", f"**{remain}초** 후 다시 받을 수 있습니다."))
    salary_cd[ctx.author.id] = now
    eco_add(ctx.author.id, SALARY_AMOUNT)
    await ctx.send(embed=_e(
        "💼  월급 지급",
        f"`{SALARY_AMOUNT:,}원` 지급!\n현재 잔액: **`{eco_get(ctx.author.id):,}원`**",
        C["purple"]
    ))

@bot.command(name="잔액", aliases=["돈", "balance"])
async def pfx_balance(ctx: commands.Context, 유저: discord.Member = None):
    user = 유저 or ctx.author
    e = discord.Embed(title="💰  잔액 확인", color=C["gold"],
                      timestamp=datetime.datetime.utcnow())
    e.set_thumbnail(url=user.display_avatar.url)
    e.add_field(name="👤  유저",      value=user.mention,               inline=True)
    e.add_field(name="💵  보유 금액", value=f"`{eco_get(user.id):,}원`", inline=True)
    e.set_footer(text="경제·주식 시스템")
    await ctx.send(embed=e)

@bot.command(name="송금", aliases=["transfer"])
async def pfx_transfer(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if 유저.bot or 유저.id == ctx.author.id:
        return await ctx.send(embed=err("송금 불가", "자신 또는 봇에게는 송금할 수 없습니다."))
    if 금액 <= 0:
        return await ctx.send(embed=err("금액 오류", "1원 이상 입력하세요."))
    if eco_get(ctx.author.id) < 금액:
        return await ctx.send(embed=err("잔액 부족", f"현재 잔액: `{eco_get(ctx.author.id):,}원`"))
    eco_sub(ctx.author.id, 금액)
    eco_add(유저.id, 금액)
    e = ok("송금 완료", f"{ctx.author.mention} → {유저.mention}\n금액: **`{금액:,}원`**")
    e.add_field(name="💳  내 잔액", value=f"`{eco_get(ctx.author.id):,}원`", inline=True)
    await ctx.send(embed=e)

@bot.command(name="홀짝", aliases=["oddeven"])
async def pfx_odd_even(ctx: commands.Context, 금액: int):
    if 금액 <= 0:
        return await ctx.send(embed=err("금액 오류", "1원 이상 입력하세요."))
    if eco_get(ctx.author.id) < 금액:
        return await ctx.send(embed=err("잔액 부족", f"현재 잔액: `{eco_get(ctx.author.id):,}원`"))
    e = _e("🎲  홀짝 게임",
           f"배팅 금액: **`{금액:,}원`**\n홀 또는 짝을 선택하세요!",
           C["brand"])
    e.set_footer(text=f"현재 잔액: {eco_get(ctx.author.id):,}원")
    await ctx.send(embed=e, view=OddEvenView(ctx.author.id, 금액))

@bot.command(name="돈순위", aliases=["moneyrank"])
async def pfx_money_rank(ctx: commands.Context):
    cur.execute("SELECT uid, money FROM economy ORDER BY money DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await ctx.send(embed=_e("ℹ️  데이터 없음", "아직 경제 활동 기록이 없습니다.", C["blue"]))
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    desc = "\n".join(
        f"{medals.get(i, f'`{i:2d}.`')} <@{uid}> — **`{money:,}원`**"
        for i, (uid, money) in enumerate(rows, 1)
    )
    await ctx.send(embed=_e("🏆  재산 순위 TOP 10", desc, C["gold"]))

# ============================================================
# ===================  ADMIN SYSTEM  =========================
# ============================================================

# ── 확인 버튼 (초기화용) ──
class ConfirmView(discord.ui.View):
    def __init__(self, action_fn, label: str = "초기화"):
        super().__init__(timeout=30)
        self.action_fn = action_fn
        self.confirmed = False

    @discord.ui.button(label="✅ 확인", style=discord.ButtonStyle.danger)
    async def confirm(self, itx: discord.Interaction, _: discord.ui.Button):
        self.confirmed = True
        for child in self.children: child.disabled = True
        await itx.response.edit_message(view=self)
        await self.action_fn(itx)

    @discord.ui.button(label="❌ 취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, itx: discord.Interaction, _: discord.ui.Button):
        for child in self.children: child.disabled = True
        await itx.response.edit_message(
            embed=_e("취소됨", "작업이 취소되었습니다.", C["blue"]), view=self
        )

# ── 관리자 돈 모달 ──
class AdminMoneyModal(discord.ui.Modal):
    금액 = discord.ui.TextInput(label="금액 입력", placeholder="예: 1000000", max_length=12)

    def __init__(self, mode: str, uid: int, uname: str):
        super().__init__(title=f"💰 돈 {'추가' if mode=='add' else '차감' if mode=='sub' else '설정'} — {uname}")
        self.mode = mode
        self.uid  = uid
        self.uname = uname

    async def on_submit(self, itx: discord.Interaction):
        try:
            amount = int(self.금액.value)
            if amount < 0: raise ValueError
            if amount > MAX_AMOUNT: raise OverflowError
        except OverflowError:
            return await itx.response.send_message(
                embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원` 까지 입력 가능합니다."), ephemeral=True
            )
        except ValueError:
            return await itx.response.send_message(
                embed=err("입력 오류", "0 이상의 정수를 입력하세요."), ephemeral=True
            )

        before = eco_get(self.uid)
        if self.mode == "add":
            eco_add(self.uid, amount); action = "돈추가"
        elif self.mode == "sub":
            eco_sub(self.uid, amount); action = "돈차감"
        else:
            eco_set(self.uid, amount); action = "돈설정"
        after = eco_get(self.uid)

        write_log(itx.user.id, self.uid, action, amount)
        e = _e(f"💰  {action} 완료",
               f"**대상:** <@{self.uid}>\n"
               f"**이전:** `{before:,}원` → **이후:** `{after:,}원`\n"
               f"**변경:** `{amount:,}원`", C["purple"], "관리자 시스템")
        await itx.response.send_message(embed=e, ephemeral=True)

# ── 관리자 주식 가격 모달 ──
class AdminStockPriceModal(discord.ui.Modal):
    가격 = discord.ui.TextInput(label="새 가격 (원)", placeholder="예: 50000", max_length=12)

    def __init__(self, stock_name: str):
        super().__init__(title=f"📈 주식 가격 설정 — {stock_name}")
        self.stock_name = stock_name

    async def on_submit(self, itx: discord.Interaction):
        try:
            price = int(self.가격.value)
            if price < 1: raise ValueError
            if price > MAX_AMOUNT: raise OverflowError
        except OverflowError:
            return await itx.response.send_message(
                embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원` 까지 입력 가능합니다."), ephemeral=True
            )
        except ValueError:
            return await itx.response.send_message(
                embed=err("입력 오류", "1 이상의 정수를 입력하세요."), ephemeral=True
            )
        old = stock_price(self.stock_name)
        stock_set_price(self.stock_name, price)
        write_log(itx.user.id, None, f"주식가격설정:{self.stock_name}", price)
        await itx.response.send_message(
            embed=_e("📈  주식 가격 설정 완료",
                     f"**종목:** {self.stock_name}\n"
                     f"**이전:** `{old:,}원` → **이후:** `{price:,}원`", C["orange"], "관리자 시스템"),
            ephemeral=True
        )

# ── 관리자 주식 추가 모달 ──
class AdminAddStockModal(discord.ui.Modal):
    종목명 = discord.ui.TextInput(label="종목명", placeholder="예: 퀘이사테크", max_length=20)
    초기가격 = discord.ui.TextInput(label="초기 가격 (원)", placeholder="예: 10000", max_length=12)
    최소가격 = discord.ui.TextInput(label="최소 가격 (원)", placeholder="예: 1000", max_length=12, required=False)
    최대가격 = discord.ui.TextInput(label="최대 가격 (원)", placeholder="예: 100000", max_length=12, required=False)

    def __init__(self):
        super().__init__(title="📈 새 주식 종목 추가")

    async def on_submit(self, itx: discord.Interaction):
        name = self.종목명.value.strip()
        try:
            price = int(self.초기가격.value)
            if price < 1: raise ValueError
            if price > MAX_AMOUNT: raise OverflowError
            min_p = int(self.최소가격.value) if self.최소가격.value else max(1, price // 10)
            max_p = int(self.최대가격.value) if self.최대가격.value else price * 10
        except OverflowError:
            return await itx.response.send_message(
                embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원` 까지 입력 가능합니다."), ephemeral=True
            )
        except ValueError:
            return await itx.response.send_message(
                embed=err("입력 오류", "올바른 정수를 입력하세요."), ephemeral=True
            )
        if stock_price(name) is not None:
            return await itx.response.send_message(
                embed=err("종목 중복", f"**{name}** 은 이미 존재하는 종목입니다."), ephemeral=True
            )
        cur.execute(
            "INSERT INTO stocks (name, price, min_price, max_price, high_price, low_price) VALUES (?,?,?,?,?,?)",
            (name, price, min_p, max_p, price, price)
        )
        cur.execute(
            "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
            (name, price, 0, 0.0, int(time.time()))
        )
        conn.commit()
        write_log(itx.user.id, None, f"주식추가:{name}", price)
        await itx.response.send_message(
            embed=_e("📈  주식 추가 완료",
                     f"**종목:** {name}\n**초기가:** `{price:,}원`\n"
                     f"**범위:** `{min_p:,}원` ~ `{max_p:,}원`", C["green"], "관리자 시스템"),
            ephemeral=True
        )

# ── 관리자 돈 관리 서브패널 드롭다운 (유저 선택) ──
class AdminMoneyUserSelect(discord.ui.UserSelect):
    def __init__(self, mode: str):
        self.mode = mode
        label = {"add": "💰 돈 추가할 유저 선택", "sub": "💸 돈 차감할 유저 선택", "set": "🔧 돈 설정할 유저 선택"}
        super().__init__(placeholder=label.get(mode, "유저 선택"), min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        user = self.values[0]
        await itx.response.send_modal(AdminMoneyModal(self.mode, user.id, str(user)))

class AdminMoneySelectView(discord.ui.View):
    def __init__(self, mode: str):
        super().__init__(timeout=60)
        self.add_item(AdminMoneyUserSelect(mode))

# ── 관리자 주식 종목 선택 드롭다운 ──
class AdminStockSelectMenu(discord.ui.Select):
    def __init__(self, action: str):
        self.action = action
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        if not rows:
            options = [discord.SelectOption(label="(종목 없음)", value="__none__")]
        else:
            options = [
                discord.SelectOption(label=name, description=f"현재가: {price:,}원", emoji="📈")
                for name, price in rows
            ]
        ph = {"price": "가격 설정할 종목", "delete": "삭제할 종목"}.get(action, "종목 선택")
        super().__init__(placeholder=ph, options=options, min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        name = self.values[0]
        if name == "__none__":
            return await itx.response.send_message(
                embed=err("종목 없음", "등록된 주식 종목이 없습니다."), ephemeral=True
            )
        if self.action == "price":
            await itx.response.send_modal(AdminStockPriceModal(name))
        elif self.action == "delete":
            cur.execute("DELETE FROM stocks WHERE name=?", (name,))
            cur.execute("DELETE FROM portfolio WHERE stock=?", (name,))
            cur.execute("DELETE FROM stock_history WHERE name=?", (name,))
            conn.commit()
            write_log(itx.user.id, None, f"주식삭제:{name}", None)
            await itx.response.send_message(
                embed=_e("🗑️  종목 삭제 완료",
                         f"**{name}** 이(가) 삭제되었습니다.\n보유 포트폴리오에서도 제거됩니다.",
                         C["orange"], "관리자 시스템"),
                ephemeral=True
            )

class AdminStockSelectView(discord.ui.View):
    def __init__(self, action: str):
        super().__init__(timeout=60)
        self.add_item(AdminStockSelectMenu(action))

# ── 관리자 메인 패널 ──
class AdminPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    def _panel_embed(self) -> discord.Embed:
        e = discord.Embed(
            title="⚙️  관리자 패널",
            description=(
                "━━━━━━━━━━━━━━━━━━━━━━\n"
                "> 💰 **돈 관리** — 유저 자금 추가·차감·설정\n"
                "> 📈 **주식 관리** — 종목 추가·삭제·가격 조정\n"
                "> 👤 **유저 관리** — 유저 자산 조회\n"
                "> 📊 **경제 로그** — 최근 관리자 조작 기록\n"
                "━━━━━━━━━━━━━━━━━━━━━━"
            ),
            color=C["purple"],
            timestamp=datetime.datetime.utcnow()
        )
        cur.execute("SELECT COUNT(*) FROM economy")
        user_cnt = cur.fetchone()[0]
        cur.execute("SELECT SUM(money) FROM economy")
        total_money = cur.fetchone()[0] or 0
        cur.execute("SELECT COUNT(*) FROM stocks")
        stock_cnt = cur.fetchone()[0]
        e.add_field(name="👥  등록 유저",  value=f"`{user_cnt}명`",        inline=True)
        e.add_field(name="💵  총 유통 자금", value=f"`{total_money:,}원`",  inline=True)
        e.add_field(name="📈  주식 종목 수", value=f"`{stock_cnt}개`",       inline=True)
        e.set_footer(text="관리자 시스템 • Pollux")
        return e

    # ── 돈 관리 ──
    @discord.ui.button(label="💰 돈 관리", style=discord.ButtonStyle.primary, row=0)
    async def money_mgmt(self, itx: discord.Interaction, _: discord.ui.Button):
        if not is_owner(itx.user.id):
            return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        e = _e("💰  돈 관리", "아래 버튼으로 작업을 선택하세요.", C["purple"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=MoneyMgmtView(), ephemeral=True)

    # ── 주식 관리 ──
    @discord.ui.button(label="📈 주식 관리", style=discord.ButtonStyle.success, row=0)
    async def stock_mgmt(self, itx: discord.Interaction, _: discord.ui.Button):
        if not is_owner(itx.user.id):
            return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        e = _e("📈  주식 관리", "아래 버튼으로 작업을 선택하세요.", C["orange"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=StockMgmtView(), ephemeral=True)

    # ── 유저 관리 ──
    @discord.ui.button(label="👤 유저 관리", style=discord.ButtonStyle.secondary, row=0)
    async def user_mgmt(self, itx: discord.Interaction, _: discord.ui.Button):
        if not is_owner(itx.user.id):
            return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        e = _e("👤  유저 관리", "조회할 유저를 선택하세요.", C["blue"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=UserMgmtView(), ephemeral=True)

    # ── 경제 로그 ──
    @discord.ui.button(label="📊 경제 로그", style=discord.ButtonStyle.secondary, row=1)
    async def eco_log(self, itx: discord.Interaction, _: discord.ui.Button):
        if not is_owner(itx.user.id):
            return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        cur.execute(
            "SELECT admin_id, target_id, action, amount, created_at FROM admin_logs "
            "ORDER BY created_at DESC LIMIT 15"
        )
        rows = cur.fetchall()
        if not rows:
            return await itx.response.send_message(
                embed=_e("📊  로그 없음", "아직 관리자 조작 기록이 없습니다.", C["blue"]), ephemeral=True
            )
        lines = []
        for admin_id, target_id, action, amount, ts in rows:
            t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
            amt_str = f" `{amount:,}원`" if amount is not None else ""
            target_str = f" → <@{target_id}>" if target_id else ""
            lines.append(f"`{t}` <@{admin_id}>{target_str} **{action}**{amt_str}")
        await itx.response.send_message(
            embed=_e("📊  관리자 조작 로그 (최근 15건)", "\n".join(lines), C["purple"], "관리자 시스템"),
            ephemeral=True
        )

    # ── 새로고침 ──
    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary, row=1)
    async def refresh(self, itx: discord.Interaction, _: discord.ui.Button):
        if not is_owner(itx.user.id):
            return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
        await itx.response.edit_message(embed=self._panel_embed(), view=self)

    # ── 닫기 ──
    @discord.ui.button(label="❌ 닫기", style=discord.ButtonStyle.danger, row=1)
    async def close_panel(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.edit_message(
            embed=_e("⚙️  패널 종료", "관리자 패널을 닫았습니다.", C["blue"]), view=None
        )

# ── 돈 관리 서브뷰 ──
class MoneyMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)

    @discord.ui.button(label="➕ 돈 추가", style=discord.ButtonStyle.success)
    async def add(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("💰  돈 추가", "대상 유저를 선택하세요.", C["green"], "관리자 시스템"),
            view=AdminMoneySelectView("add"), ephemeral=True
        )

    @discord.ui.button(label="➖ 돈 차감", style=discord.ButtonStyle.danger)
    async def sub(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("💸  돈 차감", "대상 유저를 선택하세요.", C["red"], "관리자 시스템"),
            view=AdminMoneySelectView("sub"), ephemeral=True
        )

    @discord.ui.button(label="🔧 돈 설정", style=discord.ButtonStyle.primary)
    async def set_m(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("🔧  돈 설정", "대상 유저를 선택하세요.", C["purple"], "관리자 시스템"),
            view=AdminMoneySelectView("set"), ephemeral=True
        )

    @discord.ui.button(label="🌐 전체 지급", style=discord.ButtonStyle.secondary)
    async def give_all(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(BulkMoneyModal("add"))

    @discord.ui.button(label="🌐 전체 차감", style=discord.ButtonStyle.secondary)
    async def sub_all(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(BulkMoneyModal("sub"))

    @discord.ui.button(label="🗑️ 경제 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_eco(self, itx: discord.Interaction, _: discord.ui.Button):
        async def do_reset(i: discord.Interaction):
            cur.execute("DELETE FROM economy")
            conn.commit()
            write_log(i.user.id, None, "경제전체초기화", None)
            await i.followup.send(
                embed=_e("🗑️  경제 초기화 완료", "모든 경제 데이터가 삭제되었습니다.", C["red"], "관리자 시스템"),
                ephemeral=True
            )
        e = _e("⚠️  경제 초기화 확인",
               "정말 **모든** 유저의 경제 데이터를 삭제하시겠습니까?\n이 작업은 **되돌릴 수 없습니다.**",
               C["red"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=ConfirmView(do_reset), ephemeral=True)

    @discord.ui.button(label="🗑️ 포트폴리오 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_portfolio(self, itx: discord.Interaction, _: discord.ui.Button):
        async def do_reset(i: discord.Interaction):
            cur.execute("DELETE FROM portfolio")
            conn.commit()
            write_log(i.user.id, None, "포트폴리오전체초기화", None)
            await i.followup.send(
                embed=_e("🗑️  포트폴리오 초기화 완료", "모든 보유 주식이 삭제되었습니다.", C["red"], "관리자 시스템"),
                ephemeral=True
            )
        e = _e("⚠️  포트폴리오 초기화 확인",
               "정말 **모든** 유저의 보유 주식을 삭제하시겠습니까?",
               C["red"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=ConfirmView(do_reset), ephemeral=True)

# ── 전체 지급/차감 모달 ──
class BulkMoneyModal(discord.ui.Modal):
    금액 = discord.ui.TextInput(label="금액 입력", placeholder="예: 100000", max_length=12)

    def __init__(self, mode: str):
        super().__init__(title=f"🌐 전체 {'지급' if mode == 'add' else '차감'}")
        self.mode = mode

    async def on_submit(self, itx: discord.Interaction):
        try:
            amount = int(self.금액.value)
            if amount < 1: raise ValueError
            if amount > MAX_AMOUNT: raise OverflowError
        except OverflowError:
            return await itx.response.send_message(
                embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`까지 입력 가능합니다."), ephemeral=True
            )
        except ValueError:
            return await itx.response.send_message(
                embed=err("입력 오류", "1 이상의 정수를 입력하세요."), ephemeral=True
            )
        cur.execute("SELECT uid FROM economy")
        uids = [r[0] for r in cur.fetchall()]
        for uid in uids:
            if self.mode == "add": eco_add(uid, amount)
            else:                  eco_sub(uid, amount)
        action = "전체지급" if self.mode == "add" else "전체차감"
        write_log(itx.user.id, None, action, amount)
        await itx.response.send_message(
            embed=_e(f"🌐  {action} 완료",
                     f"**{len(uids)}명**에게 `{amount:,}원` {'지급' if self.mode == 'add' else '차감'} 완료",
                     C["purple"], "관리자 시스템"),
            ephemeral=True
        )

# ── 주식 관리 서브뷰 ──
class StockMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)

    @discord.ui.button(label="➕ 종목 추가", style=discord.ButtonStyle.success)
    async def add_stock(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(AdminAddStockModal())

    @discord.ui.button(label="🗑️ 종목 삭제", style=discord.ButtonStyle.danger)
    async def del_stock(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("🗑️  종목 삭제", "삭제할 종목을 선택하세요.", C["red"], "관리자 시스템"),
            view=AdminStockSelectView("delete"), ephemeral=True
        )

    @discord.ui.button(label="💲 가격 설정", style=discord.ButtonStyle.primary)
    async def set_price(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("💲  가격 설정", "가격을 변경할 종목을 선택하세요.", C["orange"], "관리자 시스템"),
            view=AdminStockSelectView("price"), ephemeral=True
        )

    @discord.ui.button(label="📈 전체 폭등", style=discord.ButtonStyle.success, row=1)
    async def boom(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(BulkStockModal("up"))

    @discord.ui.button(label="📉 전체 폭락", style=discord.ButtonStyle.danger, row=1)
    async def crash(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(BulkStockModal("down"))

    @discord.ui.button(label="🔄 주식 초기화", style=discord.ButtonStyle.danger, row=1)
    async def reset_stocks(self, itx: discord.Interaction, _: discord.ui.Button):
        async def do_reset(i: discord.Interaction):
            cur.execute("DELETE FROM stocks")
            cur.execute("DELETE FROM stock_history")
            cur.execute("DELETE FROM portfolio")
            conn.commit()
            restore_default_stocks()
            write_log(i.user.id, None, "주식전체초기화", None)
            await i.followup.send(
                embed=_e("🔄  주식 초기화 완료",
                         "모든 주식 데이터가 삭제되고 기본 종목이 복원되었습니다.", C["orange"], "관리자 시스템"),
                ephemeral=True
            )
        e = _e("⚠️  주식 초기화 확인",
               "모든 주식·포트폴리오·히스토리가 삭제됩니다.\n기본 종목 5개가 재생성됩니다.",
               C["red"], "관리자 시스템")
        await itx.response.send_message(embed=e, view=ConfirmView(do_reset), ephemeral=True)

# ── 전체 주식 폭등/폭락 모달 ──
class BulkStockModal(discord.ui.Modal):
    퍼센트 = discord.ui.TextInput(label="변동률 (%)", placeholder="예: 10  (1~100)", max_length=5)

    def __init__(self, mode: str):
        super().__init__(title=f"{'📈 전체 폭등' if mode == 'up' else '📉 전체 폭락'}")
        self.mode = mode

    async def on_submit(self, itx: discord.Interaction):
        try:
            pct = float(self.퍼센트.value)
            if not (0 < pct <= 100): raise ValueError
        except ValueError:
            return await itx.response.send_message(
                embed=err("입력 오류", "1 ~ 100 사이의 숫자를 입력하세요."), ephemeral=True
            )
        cur.execute("SELECT name, price, min_price, max_price FROM stocks")
        rows = cur.fetchall()
        now = int(time.time())
        for name, price, min_p, max_p in rows:
            if self.mode == "up":
                new_price = max(min_p, min(max_p, int(price * (1 + pct / 100))))
            else:
                new_price = max(min_p, min(max_p, max(1, int(price * (1 - pct / 100)))))
            stock_set_price(name, new_price)
            cur.execute(
                "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
                (name, new_price, 0, pct if self.mode == "up" else -pct, now)
            )
        conn.commit()
        action = f"전체폭등+{pct}%" if self.mode == "up" else f"전체폭락-{pct}%"
        write_log(itx.user.id, None, action, int(pct))
        sign = "▲" if self.mode == "up" else "▼"
        color = C["green"] if self.mode == "up" else C["red"]
        await itx.response.send_message(
            embed=_e(f"{'📈' if self.mode == 'up' else '📉'}  전체 주가 {'폭등' if self.mode == 'up' else '폭락'}",
                     f"모든 종목 `{sign} {pct}%` 변동 완료 ({len(rows)}종목)", color, "관리자 시스템"),
            ephemeral=True
        )

# ── 유저 관리 서브뷰 ──
class UserMgmtView(discord.ui.View):
    def __init__(self): super().__init__(timeout=60)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="조회할 유저를 선택하세요")
    async def select_user(self, itx: discord.Interaction, select: discord.ui.UserSelect):
        user = select.values[0]
        uid  = user.id

        cash  = eco_get(uid)
        daily = eco_get_daily(uid)
        daily_str = (datetime.datetime.utcfromtimestamp(daily).strftime("%Y/%m/%d %H:%M UTC")
                     if daily else "없음")

        cur.execute("SELECT stock, amount, buy_price FROM portfolio WHERE uid=?", (uid,))
        port_rows = cur.fetchall()
        total_stock = 0
        port_lines  = []
        for stock, amount, avg in port_rows:
            cur_p = stock_price(stock) or 0
            asset = cur_p * amount
            profit = ((cur_p - avg) / avg * 100) if avg else 0
            total_stock += asset
            port_lines.append(
                f"> **{stock}** {amount}주 | 현재가 `{cur_p:,}원` | 수익률 `{profit:+.2f}%`"
            )

        e = _e(f"👤  {user} 자산 조회", color=C["blue"], footer="관리자 시스템")
        e.set_thumbnail(url=user.display_avatar.url)
        e.add_field(name="🪪  ID",       value=f"`{uid}`",                inline=True)
        e.add_field(name="💵  현금",      value=f"`{cash:,}원`",           inline=True)
        e.add_field(name="📈  주식 자산", value=f"`{total_stock:,}원`",    inline=True)
        e.add_field(name="💎  총 자산",   value=f"`{cash + total_stock:,}원`", inline=True)
        e.add_field(name="📅  마지막 출석", value=daily_str,               inline=True)
        if port_lines:
            e.add_field(name="💼  보유 종목", value="\n".join(port_lines)[:1020], inline=False)
        else:
            e.add_field(name="💼  보유 종목", value="없음", inline=False)
        await itx.response.send_message(embed=e, ephemeral=True)

# ============================================================
# =====================  ADMIN SLASH COMMANDS  ================
# ============================================================

def _admin_check(itx: discord.Interaction) -> bool:
    return is_owner(itx.user.id)

@bot.tree.command(name="관리자패널", description="[오너 전용] 관리자 패널을 엽니다.")
async def cmd_admin_panel(itx: discord.Interaction):
    if not _admin_check(itx):
        return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    view = AdminPanelView()
    await itx.response.send_message(embed=view._panel_embed(), view=view, ephemeral=True)

@bot.tree.command(name="관리자돈추가", description="[오너 전용] 유저에게 돈을 추가합니다.")
async def cmd_admin_add(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 금액 < 1: return await itx.response.send_message(embed=err("입력 오류", "1 이상 입력하세요."), ephemeral=True)
    if 금액 > MAX_AMOUNT: return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
    before = eco_get(유저.id); eco_add(유저.id, 금액); after = eco_get(유저.id)
    write_log(itx.user.id, 유저.id, "돈추가", 금액)
    await itx.response.send_message(
        embed=_e("💰  돈 추가 완료", f"**대상:** {유저.mention}\n`{before:,}원` → `{after:,}원`", C["purple"], "관리자 시스템")
    )

@bot.tree.command(name="관리자돈차감", description="[오너 전용] 유저의 돈을 차감합니다.")
async def cmd_admin_sub(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 금액 < 1: return await itx.response.send_message(embed=err("입력 오류", "1 이상 입력하세요."), ephemeral=True)
    before = eco_get(유저.id); eco_sub(유저.id, 금액); after = eco_get(유저.id)
    write_log(itx.user.id, 유저.id, "돈차감", 금액)
    await itx.response.send_message(
        embed=_e("💸  돈 차감 완료", f"**대상:** {유저.mention}\n`{before:,}원` → `{after:,}원`", C["purple"], "관리자 시스템")
    )

@bot.tree.command(name="관리자돈설정", description="[오너 전용] 유저의 돈을 강제 설정합니다.")
async def cmd_admin_set(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 금액 < 0: return await itx.response.send_message(embed=err("입력 오류", "0 이상 입력하세요."), ephemeral=True)
    if 금액 > MAX_AMOUNT: return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
    before = eco_get(유저.id); eco_set(유저.id, 금액)
    write_log(itx.user.id, 유저.id, "돈설정", 금액)
    await itx.response.send_message(
        embed=_e("🔧  돈 설정 완료", f"**대상:** {유저.mention}\n`{before:,}원` → `{금액:,}원`", C["purple"], "관리자 시스템")
    )

@bot.tree.command(name="전체지급", description="[오너 전용] 모든 유저에게 돈을 지급합니다.")
async def cmd_give_all(itx: discord.Interaction, 금액: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 금액 < 1: return await itx.response.send_message(embed=err("입력 오류", "1 이상 입력하세요."), ephemeral=True)
    if 금액 > MAX_AMOUNT: return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
    await itx.response.defer()
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_add(uid, 금액)
    write_log(itx.user.id, None, "전체지급", 금액)
    await itx.followup.send(embed=_e("🌐  전체 지급 완료", f"**{len(uids)}명**에게 `{금액:,}원` 지급", C["purple"], "관리자 시스템"))

@bot.tree.command(name="전체차감", description="[오너 전용] 모든 유저의 돈을 차감합니다.")
async def cmd_sub_all(itx: discord.Interaction, 금액: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 금액 < 1: return await itx.response.send_message(embed=err("입력 오류", "1 이상 입력하세요."), ephemeral=True)
    await itx.response.defer()
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_sub(uid, 금액)
    write_log(itx.user.id, None, "전체차감", 금액)
    await itx.followup.send(embed=_e("🌐  전체 차감 완료", f"**{len(uids)}명**에서 `{금액:,}원` 차감", C["purple"], "관리자 시스템"))

@bot.tree.command(name="경제초기화", description="[오너 전용] 모든 경제 데이터를 초기화합니다.")
async def cmd_eco_reset(itx: discord.Interaction):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    async def do_reset(i: discord.Interaction):
        cur.execute("DELETE FROM economy"); conn.commit()
        write_log(i.user.id, None, "경제전체초기화", None)
        await i.followup.send(embed=_e("🗑️  완료", "경제 데이터가 초기화되었습니다.", C["red"], "관리자 시스템"), ephemeral=True)
    await itx.response.send_message(
        embed=_e("⚠️  확인 필요", "정말 **모든** 경제 데이터를 삭제하시겠습니까?", C["red"]),
        view=ConfirmView(do_reset), ephemeral=True
    )

@bot.tree.command(name="포트폴리오초기화", description="[오너 전용] 모든 보유 주식을 초기화합니다.")
async def cmd_port_reset(itx: discord.Interaction):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    async def do_reset(i: discord.Interaction):
        cur.execute("DELETE FROM portfolio"); conn.commit()
        write_log(i.user.id, None, "포트폴리오초기화", None)
        await i.followup.send(embed=_e("🗑️  완료", "모든 보유 주식이 초기화되었습니다.", C["red"], "관리자 시스템"), ephemeral=True)
    await itx.response.send_message(
        embed=_e("⚠️  확인 필요", "정말 모든 포트폴리오를 삭제하시겠습니까?", C["red"]),
        view=ConfirmView(do_reset), ephemeral=True
    )

@bot.tree.command(name="주식추가", description="[오너 전용] 새 주식 종목을 추가합니다.")
async def cmd_add_stock(itx: discord.Interaction, 종목명: str, 가격: int, 최소가격: int = None, 최대가격: int = None):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if 가격 < 1: return await itx.response.send_message(embed=err("입력 오류", "1 이상 입력하세요."), ephemeral=True)
    if 가격 > MAX_AMOUNT: return await itx.response.send_message(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"), ephemeral=True)
    if stock_price(종목명) is not None:
        return await itx.response.send_message(embed=err("종목 중복", f"**{종목명}** 은 이미 존재합니다."), ephemeral=True)
    min_p = 최소가격 or max(1, 가격 // 10)
    max_p = 최대가격 or 가격 * 10
    cur.execute(
        "INSERT INTO stocks (name, price, min_price, max_price, high_price, low_price) VALUES (?,?,?,?,?,?)",
        (종목명, 가격, min_p, max_p, 가격, 가격)
    )
    cur.execute(
        "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
        (종목명, 가격, 0, 0.0, int(time.time()))
    )
    conn.commit()
    write_log(itx.user.id, None, f"주식추가:{종목명}", 가격)
    await itx.response.send_message(
        embed=_e("📈  종목 추가", f"**{종목명}** `{가격:,}원` (범위: {min_p:,}~{max_p:,})", C["green"], "관리자 시스템")
    )

@bot.tree.command(name="주식삭제", description="[오너 전용] 주식 종목을 삭제합니다.")
async def cmd_del_stock(itx: discord.Interaction, 종목명: str):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if stock_price(종목명) is None:
        return await itx.response.send_message(embed=err("종목 없음", f"**{종목명}** 은 존재하지 않는 종목입니다."), ephemeral=True)
    cur.execute("DELETE FROM stocks WHERE name=?", (종목명,))
    cur.execute("DELETE FROM portfolio WHERE stock=?", (종목명,))
    cur.execute("DELETE FROM stock_history WHERE name=?", (종목명,))
    conn.commit()
    write_log(itx.user.id, None, f"주식삭제:{종목명}", None)
    await itx.response.send_message(embed=_e("🗑️  종목 삭제", f"**{종목명}** 삭제 완료", C["orange"], "관리자 시스템"))

@bot.tree.command(name="주식가격설정", description="[오너 전용] 주식 가격을 강제 설정합니다.")
async def cmd_set_stock_price(itx: discord.Interaction, 종목명: str, 가격: int):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if stock_price(종목명) is None:
        return await itx.response.send_message(embed=err("종목 없음", f"**{종목명}** 은 존재하지 않습니다."), ephemeral=True)
    if 가격 < 1: return await itx.response.send_message(embed=err("입력 오류", "최소 1원 이상입니다."), ephemeral=True)
    old = stock_price(종목명); stock_set_price(종목명, 가격)
    write_log(itx.user.id, None, f"주식가격설정:{종목명}", 가격)
    await itx.response.send_message(embed=_e("💲  가격 설정", f"**{종목명}** `{old:,}원` → `{가격:,}원`", C["orange"], "관리자 시스템"))

@bot.tree.command(name="주식전체폭등", description="[오너 전용] 모든 주식을 일정 % 올립니다.")
async def cmd_boom_all(itx: discord.Interaction, 퍼센트: float):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if not (0 < 퍼센트 <= 100): return await itx.response.send_message(embed=err("입력 오류", "1~100 사이 입력"), ephemeral=True)
    cur.execute("SELECT name, price, min_price, max_price FROM stocks")
    rows = cur.fetchall()
    now = int(time.time())
    for name, price, min_p, max_p in rows:
        np = max(min_p, min(max_p, int(price * (1 + 퍼센트 / 100))))
        stock_set_price(name, np)
        cur.execute(
            "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
            (name, np, 0, 퍼센트, now)
        )
    conn.commit(); write_log(itx.user.id, None, f"전체폭등+{퍼센트}%", int(퍼센트))
    await itx.response.send_message(embed=_e("📈  전체 폭등", f"모든 종목 `▲ {퍼센트}%` 상승 ({len(rows)}종목)", C["green"], "관리자 시스템"))

@bot.tree.command(name="주식전체폭락", description="[오너 전용] 모든 주식을 일정 % 내립니다.")
async def cmd_crash_all(itx: discord.Interaction, 퍼센트: float):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    if not (0 < 퍼센트 <= 100): return await itx.response.send_message(embed=err("입력 오류", "1~100 사이 입력"), ephemeral=True)
    cur.execute("SELECT name, price, min_price, max_price FROM stocks")
    rows = cur.fetchall()
    now = int(time.time())
    for name, price, min_p, max_p in rows:
        np = max(min_p, min(max_p, max(1, int(price * (1 - 퍼센트 / 100)))))
        stock_set_price(name, np)
        cur.execute(
            "INSERT INTO stock_history (name, price, volume, change_pct, recorded_at) VALUES (?,?,?,?,?)",
            (name, np, 0, -퍼센트, now)
        )
    conn.commit(); write_log(itx.user.id, None, f"전체폭락-{퍼센트}%", int(퍼센트))
    await itx.response.send_message(embed=_e("📉  전체 폭락", f"모든 종목 `▼ {퍼센트}%` 하락 ({len(rows)}종목)", C["red"], "관리자 시스템"))

@bot.tree.command(name="주식초기화", description="[오너 전용] 모든 주식을 삭제하고 기본 종목을 복원합니다.")
async def cmd_stock_reset(itx: discord.Interaction):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    async def do_reset(i: discord.Interaction):
        cur.execute("DELETE FROM stocks"); cur.execute("DELETE FROM stock_history")
        cur.execute("DELETE FROM portfolio"); conn.commit()
        restore_default_stocks()
        write_log(i.user.id, None, "주식전체초기화", None)
        await i.followup.send(embed=_e("🔄  주식 초기화 완료", "기본 종목 5개가 복원되었습니다.", C["orange"], "관리자 시스템"), ephemeral=True)
    await itx.response.send_message(
        embed=_e("⚠️  확인 필요", "모든 주식·히스토리·포트폴리오가 삭제됩니다.", C["red"]),
        view=ConfirmView(do_reset), ephemeral=True
    )

@bot.tree.command(name="유저정보", description="[오너 전용] 유저의 경제 정보를 조회합니다.")
async def cmd_user_info(itx: discord.Interaction, 유저: discord.Member):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    uid = 유저.id; cash = eco_get(uid)
    daily = eco_get_daily(uid)
    daily_str = datetime.datetime.utcfromtimestamp(daily).strftime("%Y/%m/%d %H:%M UTC") if daily else "없음"
    cur.execute("SELECT stock, amount, buy_price FROM portfolio WHERE uid=?", (uid,))
    port_rows = cur.fetchall()
    total_stock = 0; port_lines = []
    for stock, amount, avg in port_rows:
        cur_p = stock_price(stock) or 0; asset = cur_p * amount
        profit = ((cur_p - avg) / avg * 100) if avg else 0
        total_stock += asset
        port_lines.append(f"> **{stock}** {amount}주 | `{cur_p:,}원` | `{profit:+.2f}%`")
    e = _e(f"👤  {유저} 자산 조회", color=C["blue"], footer="관리자 시스템")
    e.set_thumbnail(url=유저.display_avatar.url)
    e.add_field(name="🪪  ID",       value=f"`{uid}`",                    inline=True)
    e.add_field(name="💵  현금",      value=f"`{cash:,}원`",               inline=True)
    e.add_field(name="📈  주식 자산", value=f"`{total_stock:,}원`",        inline=True)
    e.add_field(name="💎  총 자산",   value=f"`{cash + total_stock:,}원`", inline=True)
    e.add_field(name="📅  마지막 출석", value=daily_str,                   inline=True)
    e.add_field(name="💼  보유 종목", value="\n".join(port_lines)[:1020] if port_lines else "없음", inline=False)
    await itx.response.send_message(embed=e, ephemeral=True)

@bot.tree.command(name="경제로그", description="[오너 전용] 최근 관리자 조작 로그를 봅니다.")
async def cmd_eco_log(itx: discord.Interaction):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows:
        return await itx.response.send_message(embed=_e("📊  로그 없음", "기록이 없습니다.", C["blue"]), ephemeral=True)
    lines = []
    for admin_id, target_id, action, amount, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        amt_str = f" `{amount:,}원`" if amount is not None else ""
        target_str = f" → <@{target_id}>" if target_id else ""
        lines.append(f"`{t}` <@{admin_id}>{target_str} **{action}**{amt_str}")
    await itx.response.send_message(
        embed=_e("📊  관리자 로그 (최근 20건)", "\n".join(lines), C["purple"], "관리자 시스템"), ephemeral=True
    )

@bot.tree.command(name="경제뉴스", description="최근 경제 이벤트를 확인합니다.")
async def cmd_economic_news(itx: discord.Interaction):
    cur.execute("SELECT event_text, created_at FROM economic_events ORDER BY created_at DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await itx.response.send_message(
            embed=_e("📰  경제 뉴스", "최근 경제 이벤트가 없습니다.", C["blue"]), ephemeral=True
        )
    lines = []
    for text, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        lines.append(f"`{t}` {text}")
    await itx.response.send_message(
        embed=_e("📰  최근 경제 뉴스 (10건)", "\n\n".join(lines), C["orange"])
    )

@bot.tree.command(name="관리자도움말", description="[오너 전용] 관리자 명령어 목록을 봅니다.")
async def cmd_admin_help(itx: discord.Interaction):
    if not _admin_check(itx): return await itx.response.send_message(embed=admin_deny_embed(), ephemeral=True)
    e = discord.Embed(title="⚙️  관리자 명령어 목록", color=C["purple"],
                      timestamp=datetime.datetime.utcnow())
    e.add_field(name="💰  돈 관리", value=(
        "> `/관리자돈추가` `/관리자돈차감` `/관리자돈설정`\n"
        "> `/전체지급` `/전체차감`\n"
        "> `/경제초기화` `/포트폴리오초기화`"
    ), inline=False)
    e.add_field(name="📈  주식 관리", value=(
        "> `/주식추가` `/주식삭제` `/주식가격설정`\n"
        "> `/주식전체폭등` `/주식전체폭락` `/주식초기화`"
    ), inline=False)
    e.add_field(name="👤  유저·로그", value=(
        "> `/유저정보` `/경제로그` `/경제뉴스`"
    ), inline=False)
    e.add_field(name="⚙️  패널", value=(
        "> `/관리자패널` — 버튼 기반 통합 패널\n"
        "> prefix: `!관리자패널`"
    ), inline=False)
    e.set_footer(text="관리자 시스템 • OWNER_ID 보유자만 사용 가능")
    await itx.response.send_message(embed=e, ephemeral=True)

# ── 관리자 prefix 명령어 ──

@bot.command(name="관리자패널", aliases=["adminpanel"])
async def pfx_admin_panel(ctx: commands.Context):
    if not is_owner(ctx.author.id):
        return await ctx.send(embed=admin_deny_embed())
    view = AdminPanelView()
    await ctx.send(embed=view._panel_embed(), view=view)

@bot.command(name="관리자돈추가")
async def pfx_admin_add(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if 금액 < 1: return await ctx.send(embed=err("입력 오류", "1 이상 입력하세요."))
    if 금액 > MAX_AMOUNT: return await ctx.send(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"))
    before = eco_get(유저.id); eco_add(유저.id, 금액)
    write_log(ctx.author.id, 유저.id, "돈추가", 금액)
    await ctx.send(embed=_e("💰  돈 추가 완료", f"{유저.mention}: `{before:,}원` → `{eco_get(유저.id):,}원`", C["purple"], "관리자 시스템"))

@bot.command(name="관리자돈차감")
async def pfx_admin_sub(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if 금액 < 1: return await ctx.send(embed=err("입력 오류", "1 이상 입력하세요."))
    before = eco_get(유저.id); eco_sub(유저.id, 금액)
    write_log(ctx.author.id, 유저.id, "돈차감", 금액)
    await ctx.send(embed=_e("💸  돈 차감 완료", f"{유저.mention}: `{before:,}원` → `{eco_get(유저.id):,}원`", C["purple"], "관리자 시스템"))

@bot.command(name="관리자돈설정")
async def pfx_admin_set(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if 금액 < 0: return await ctx.send(embed=err("입력 오류", "0 이상 입력하세요."))
    if 금액 > MAX_AMOUNT: return await ctx.send(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"))
    before = eco_get(유저.id); eco_set(유저.id, 금액)
    write_log(ctx.author.id, 유저.id, "돈설정", 금액)
    await ctx.send(embed=_e("🔧  돈 설정", f"{유저.mention}: `{before:,}원` → `{금액:,}원`", C["purple"], "관리자 시스템"))

@bot.command(name="전체지급")
async def pfx_give_all(ctx: commands.Context, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if 금액 < 1: return await ctx.send(embed=err("입력 오류", "1 이상 입력하세요."))
    if 금액 > MAX_AMOUNT: return await ctx.send(embed=err("금액 초과", f"최대 `{MAX_AMOUNT:,}원`"))
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_add(uid, 금액)
    write_log(ctx.author.id, None, "전체지급", 금액)
    await ctx.send(embed=_e("🌐  전체 지급", f"**{len(uids)}명**에게 `{금액:,}원` 지급", C["purple"], "관리자 시스템"))

@bot.command(name="전체차감")
async def pfx_sub_all(ctx: commands.Context, 금액: int):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    if 금액 < 1: return await ctx.send(embed=err("입력 오류", "1 이상 입력하세요."))
    cur.execute("SELECT uid FROM economy"); uids = [r[0] for r in cur.fetchall()]
    for uid in uids: eco_sub(uid, 금액)
    write_log(ctx.author.id, None, "전체차감", 금액)
    await ctx.send(embed=_e("🌐  전체 차감", f"**{len(uids)}명**에서 `{금액:,}원` 차감", C["purple"], "관리자 시스템"))

@bot.command(name="유저정보", aliases=["userinfo"])
async def pfx_user_info(ctx: commands.Context, 유저: discord.Member):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    uid = 유저.id; cash = eco_get(uid)
    cur.execute("SELECT stock, amount, buy_price FROM portfolio WHERE uid=?", (uid,))
    port_rows = cur.fetchall(); total_stock = 0; port_lines = []
    for stock, amount, avg in port_rows:
        cur_p = stock_price(stock) or 0; asset = cur_p * amount
        profit = ((cur_p - avg) / avg * 100) if avg else 0
        total_stock += asset
        port_lines.append(f"> **{stock}** {amount}주 | `{cur_p:,}원` | `{profit:+.2f}%`")
    e = _e(f"👤  {유저} 자산", color=C["blue"], footer="관리자 시스템")
    e.set_thumbnail(url=유저.display_avatar.url)
    e.add_field(name="💵  현금",  value=f"`{cash:,}원`",               inline=True)
    e.add_field(name="📈  주식",  value=f"`{total_stock:,}원`",        inline=True)
    e.add_field(name="💎  합계",  value=f"`{cash + total_stock:,}원`", inline=True)
    e.add_field(name="💼  종목",  value="\n".join(port_lines)[:1020] if port_lines else "없음", inline=False)
    await ctx.send(embed=e)

@bot.command(name="경제로그", aliases=["adminlog"])
async def pfx_eco_log(ctx: commands.Context):
    if not is_owner(ctx.author.id): return await ctx.send(embed=admin_deny_embed())
    cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY created_at DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows: return await ctx.send(embed=_e("📊  로그 없음", "기록이 없습니다.", C["blue"]))
    lines = []
    for admin_id, target_id, action, amount, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        amt_str = f" `{amount:,}원`" if amount is not None else ""
        target_str = f" → <@{target_id}>" if target_id else ""
        lines.append(f"`{t}` <@{admin_id}>{target_str} **{action}**{amt_str}")
    await ctx.send(embed=_e("📊  관리자 로그", "\n".join(lines), C["purple"], "관리자 시스템"))

@bot.command(name="경제뉴스", aliases=["econews"])
async def pfx_economic_news(ctx: commands.Context):
    cur.execute("SELECT event_text, created_at FROM economic_events ORDER BY created_at DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await ctx.send(embed=_e("📰  경제 뉴스", "최근 경제 이벤트가 없습니다.", C["blue"]))
    lines = []
    for text, ts in rows:
        t = datetime.datetime.utcfromtimestamp(ts).strftime("%m/%d %H:%M")
        lines.append(f"`{t}` {text}")
    await ctx.send(embed=_e("📰  최근 경제 뉴스 (10건)", "\n\n".join(lines), C["orange"]))

# ============================================================
# =========================  EVENTS  =========================
# ============================================================

@bot.event
async def on_ready():
    init_db()
    await bot.tree.sync()
    stock_loop.start()  # tasks.loop 시작
    print(f"✅  {bot.user} ({bot.user.id}) 로그인 완료")
    print("📈  주식 자동 변동 루프 시작 (1분 간격, tasks.loop)")
    if OWNER_IDS:
        print(f"👑  오너 ID: {', '.join(str(i) for i in OWNER_IDS)}")
    else:
        print("⚠️  OWNER_ID 환경변수가 설정되지 않았습니다. 관리자 기능을 사용할 수 없습니다.")

# ================== RUN ==================
if __name__ == "__main__":
    keep_alive()
    bot.run(TOKEN)