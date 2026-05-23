# ================== IMPORT ==================
import asyncio
import datetime
import io
import os
import random
import sqlite3
import time
from collections import defaultdict
from threading import Thread

import discord
from discord.ext import commands, tasks
from flask import Flask, jsonify

# matplotlib 관련 import
import matplotlib
matplotlib.use('Agg')  # GUI 백엔드 대신 Agg 사용 (서버 환경 필수)
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
from matplotlib.dates import DateFormatter
import matplotlib.dates as mdates

# ================== CONFIG ==================
TOKEN           = os.getenv("TOKEN")
DAILY_MONEY     = 500_000   # 출석 보상
SALARY_AMOUNT   = 100_000   # 월급
SALARY_COOLDOWN = 10        # 월급 쿨타임(초)

# 관리자 ID 설정
OWNER_IDS = {
    int(x.strip())
    for x in os.getenv("OWNER_ID", "").split(",")
    if x.strip().isdigit()
}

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
        price INTEGER
    )""")
    # 보유 포트폴리오
    cur.execute("""CREATE TABLE IF NOT EXISTS portfolio (
        uid       INTEGER,
        stock     TEXT,
        amount    INTEGER,
        buy_price INTEGER,
        PRIMARY KEY (uid, stock)
    )""")
    # 관리자 로그
    cur.execute("""CREATE TABLE IF NOT EXISTS admin_logs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id   INTEGER,
        target_id  INTEGER,
        action     TEXT,
        amount     INTEGER,
        created_at INTEGER
    )""")
    # 주식 히스토리
    cur.execute("""CREATE TABLE IF NOT EXISTS stock_history (
        stock      TEXT,
        price      INTEGER,
        created_at INTEGER
    )""")
    conn.commit()

    # 기본 주식 데이터 (이미 있으면 무시)
    DEFAULT_STOCKS = {
        "Pollux전자": 10_000,
        "Qua게임즈":  50_000,
        "냥냥코인":    1_000,
        "디코테크":   75_000,
        "Render엔터": 30_000,
    }
    for name, price in DEFAULT_STOCKS.items():
        cur.execute("INSERT OR IGNORE INTO stocks VALUES (?,?)", (name, price))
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

# ================== OWNER CHECK ==================
def is_owner(user_id: int) -> bool:
    return user_id in OWNER_IDS

async def check_owner_interaction(interaction: discord.Interaction) -> bool:
    if not is_owner(interaction.user.id):
        await interaction.response.send_message(
            embed=err("권한 부족", "관리자만 사용할 수 있는 명령어입니다."), ephemeral=True
        )
        return False
    return True

async def check_owner_context(ctx: commands.Context) -> bool:
    if not is_owner(ctx.author.id):
        await ctx.send(embed=err("권한 부족", "관리자만 사용할 수 있는 명령어입니다."))
        return False
    return True

# ================== LOG FUNCTION ==================
def log_admin_action(admin_id: int, target_id: int, action: str, amount: int = 0):
    try:
        now = int(time.time())
        cur.execute(
            "INSERT INTO admin_logs (admin_id, target_id, action, amount, created_at) VALUES (?,?,?,?,?)",
            (admin_id, target_id, action, amount, now)
        )
        conn.commit()
        print(f"[ADMIN LOG] Admin:{admin_id} | Target:{target_id} | Action:{action} | Amount:{amount}")
    except Exception as e:
        print(f"[ERROR] Failed to log admin action: {e}")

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

def stock_set_price(name: str, price: int):
    cur.execute("UPDATE stocks SET price=? WHERE name=?", (max(1, price), name))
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

# ================== 자동 주가 변동 루프 ==================
async def stock_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(60)  # 1분마다 변동
        try:
            cur.execute("SELECT name, price FROM stocks")
            for name, old_price in cur.fetchall():
                # 5% 확률로 급등/급락 (-10% ~ +10%)
                event_text = ""
                if random.random() < 0.05:
                    pct = random.uniform(-10.0, 10.0)
                    if pct > 0:
                        event_text = "[급등]"
                    else:
                        event_text = "[급락]"
                else:
                    pct = random.uniform(-2.0, 2.0)
                
                new_price = max(1, int(old_price * (1 + pct / 100)))
                stock_set_price(name, new_price)
                
                # 주식 히스토리 저장
                now = int(time.time())
                cur.execute(
                    "INSERT INTO stock_history (stock, price, created_at) VALUES (?,?,?)",
                    (name, new_price, now)
                )
                conn.commit()
                
                log_msg = f"[주가변동] {name}: {old_price:,} → {new_price:,} ({pct:+.2f}%) {event_text}"
                if event_text:
                    print(f"\033[93m{log_msg}\033[0m")  # 노란색 강조
                else:
                    print(log_msg)
        except Exception as e:
            print(f"[ERROR] Stock loop error: {e}")

# ================== 주식 히스토리 정리 루프 ==================
async def cleanup_history_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(3600)  # 1시간마다 정리
        try:
            now = int(time.time())
            seven_days_ago = now - 604800
            cur.execute("DELETE FROM stock_history WHERE created_at < ?", (seven_days_ago,))
            conn.commit()
            print("[정리] 7일 이상 지난 주가 기록 삭제 완료")
        except Exception as e:
            print(f"[ERROR] Cleanup error: {e}")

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
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        options = [
            discord.SelectOption(
                label=name,
                description=f"현재가: {price:,}원",
                emoji="📈"
            )
            for name, price in rows
        ]
        label = "구매할 종목을 선택하세요" if action == "buy" else "판매할 종목을 선택하세요"
        super().__init__(placeholder=label, options=options, min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        stock_name = self.values[0]
        await itx.response.send_modal(StockAmountModal(self.action, stock_name))

class StockSelectView(discord.ui.View):
    def __init__(self, action: str):
        super().__init__(timeout=60)
        self.add_item(StockSelectMenu(action))

# ── 주식 그래프 기간 선택 드롭다운 ──
class GraphPeriodSelect(discord.ui.Select):
    def __init__(self, stock_name: str):
        self.stock_name = stock_name
        options = [
            discord.SelectOption(label="최근 1시간", value="1h", emoji="⏱️"),
            discord.SelectOption(label="최근 6시간", value="6h", emoji="🕕"),
            discord.SelectOption(label="최근 24시간", value="24h", emoji="📅"),
        ]
        super().__init__(placeholder="조회할 기간을 선택하세요", options=options, min_values=1, max_values=1)

    async def callback(self, itx: discord.Interaction):
        period = self.values[0]
        await itx.response.defer(ephemeral=True)
        
        try:
            file, embed = await generate_stock_graph(self.stock_name, period)
            if file:
                await itx.followup.send(embed=embed, file=file, ephemeral=True)
            else:
                await itx.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            await itx.followup.send(
                embed=err("그래프 생성 오류", f"오류가 발생했습니다: {e}"), ephemeral=True
            )

class GraphPeriodView(discord.ui.View):
    def __init__(self, stock_name: str):
        super().__init__(timeout=60)
        self.add_item(GraphPeriodSelect(stock_name))

# ── 메인 주식 패널 버튼 ──
class StockPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    def _market_embed(self) -> discord.Embed:
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        desc = "\n".join(f"📈 **{name}** ─ `{price:,}원`" for name, price in rows)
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

    @discord.ui.button(label="그래프", emoji="📊", style=discord.ButtonStyle.secondary)
    async def graph_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        cur.execute("SELECT name FROM stocks ORDER BY name")
        rows = cur.fetchall()
        options = [
            discord.SelectOption(label=name, emoji="📈")
            for (name,) in rows
        ]
        if not options:
            return await itx.response.send_message(
                embed=err("종목 없음", "현재 거래 가능한 종목이 없습니다."), ephemeral=True
            )
        
        class GraphStockSelect(discord.ui.Select):
            def __init__(self):
                super().__init__(placeholder="그래프를 볼 종목을 선택하세요", options=options, min_values=1, max_values=1)
            async def callback(self, sel_itx: discord.Interaction):
                await sel_itx.response.send_message(
                    embed=_e("📊  기간 선택", f"**{self.values[0]}**의 그래프를 조회할 기간을 선택하세요.", C["blue"]),
                    view=GraphPeriodView(self.values[0]), ephemeral=True
                )
        
        view = discord.ui.View(timeout=60)
        view.add_item(GraphStockSelect())
        await itx.response.send_message(
            embed=_e("📊  종목 선택", "그래프를 조회할 종목을 선택하세요.", C["blue"]),
            view=view, ephemeral=True
        )

    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary)
    async def refresh_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.edit_message(embed=self._market_embed(), view=self)

@bot.tree.command(name="주식", description="주식 시장을 엽니다. 구매·판매·조회를 버튼으로!")
async def cmd_stock_panel(itx: discord.Interaction):
    view = StockPanelView()
    await itx.response.send_message(embed=view._market_embed(), view=view)

@bot.tree.command(name="주식그래프", description="주식 가격 변동 그래프를 확인합니다.")
async def cmd_stock_graph_slash(itx: discord.Interaction, 종목: str):
    try:
        if not stock_price(종목):
            return await itx.response.send_message(
                embed=err("종목 오류", f"'{종목}' 종목을 찾을 수 없습니다."), ephemeral=True
            )
        await itx.response.send_message(
            embed=_e("📊  기간 선택", f"**{종목}**의 그래프를 조회할 기간을 선택하세요.", C["blue"]),
            view=GraphPeriodView(종목), ephemeral=True
        )
    except Exception as e:
        await itx.response.send_message(
            embed=err("오류", f"그래프 조회 중 오류가 발생했습니다: {e}"), ephemeral=True
        )

# ================== 관리자 패널 (UI) ==================

class AdminMoneyManageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.action = None

    @discord.ui.select(
        placeholder="💰 돈 관리 작업을 선택하세요",
        options=[
            discord.SelectOption(label="돈 추가", value="add", emoji="💸"),
            discord.SelectOption(label="돈 차감", value="remove", emoji="📉"),
            discord.SelectOption(label="돈 설정", value="set", emoji="⚙️"),
        ]
    )
    async def money_action_select(self, itx: discord.Interaction, select: discord.ui.Select):
        self.action = select.values[0]
        await itx.response.send_modal(AdminMoneyModal(self.action))

    @discord.ui.button(label="전체 지급", emoji="💰", style=discord.ButtonStyle.success)
    async def give_all_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(AdminMoneyAllModal("give"))

    @discord.ui.button(label="전체 차감", emoji="💸", style=discord.ButtonStyle.danger)
    async def take_all_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(AdminMoneyAllModal("take"))

class AdminMoneyModal(discord.ui.Modal):
    amount = discord.ui.TextInput(label="금액", placeholder="금액을 입력하세요", min_length=1, max_length=10)
    user = discord.ui.TextInput(label="유저 ID", placeholder="대상 유저의 ID를 입력하세요", min_length=1, max_length=20)

    def __init__(self, action: str):
        super().__init__(title=f"돈 {action}")
        self.action = action

    async def on_submit(self, itx: discord.Interaction):
        if not await check_owner_interaction(itx): return
        try:
            amount = int(self.amount.value)
            user_id = int(self.user.value)
            if amount <= 0:
                return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
            
            if self.action == "add":
                eco_add(user_id, amount)
                log_admin_action(itx.user.id, user_id, "MONEY_ADD", amount)
                await itx.response.send_message(embed=ok("돈 추가 완료", f"<@{user_id}>에게 `{amount:,}원` 추가"), ephemeral=True)
            elif self.action == "remove":
                if eco_get(user_id) < amount:
                    return await itx.response.send_message(embed=err("잔액 부족", f"대상 유저의 잔액이 부족합니다."), ephemeral=True)
                eco_sub(user_id, amount)
                log_admin_action(itx.user.id, user_id, "MONEY_REMOVE", amount)
                await itx.response.send_message(embed=ok("돈 차감 완료", f"<@{user_id}>에게서 `{amount:,}원` 차감"), ephemeral=True)
            elif self.action == "set":
                eco_set(user_id, amount)
                log_admin_action(itx.user.id, user_id, "MONEY_SET", amount)
                await itx.response.send_message(embed=ok("돈 설정 완료", f"<@{user_id}>의 잔액을 `{amount:,}원`으로 설정"), ephemeral=True)
        except ValueError:
            await itx.response.send_message(embed=err("입력 오류", "유효한 숫자를 입력하세요."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

class AdminMoneyAllModal(discord.ui.Modal):
    amount = discord.ui.TextInput(label="금액", placeholder="금액을 입력하세요", min_length=1, max_length=10)

    def __init__(self, action: str):
        super().__init__(title=f"전체 {'지급' if action == 'give' else '차감'}")
        self.action = action

    async def on_submit(self, itx: discord.Interaction):
        if not await check_owner_interaction(itx): return
        try:
            amount = int(self.amount.value)
            if amount <= 0:
                return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
            
            cur.execute("SELECT uid FROM economy")
            uids = [r[0] for r in cur.fetchall()]
            
            if self.action == "give":
                for uid in uids:
                    eco_add(uid, amount)
                log_admin_action(itx.user.id, 0, "MONEY_ALL_GIVE", amount)
                await itx.response.send_message(embed=ok("전체 지급 완료", f"모든 유저에게 `{amount:,}원` 지급"), ephemeral=True)
            else:
                for uid in uids:
                    eco_sub(uid, amount)
                log_admin_action(itx.user.id, 0, "MONEY_ALL_TAKE", amount)
                await itx.response.send_message(embed=ok("전체 차감 완료", f"모든 유저에게서 `{amount:,}원` 차감"), ephemeral=True)
        except ValueError:
            await itx.response.send_message(embed=err("입력 오류", "유효한 숫자를 입력하세요."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

class AdminStockManageView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.select(
        placeholder="📈 주식 관리 작업을 선택하세요",
        options=[
            discord.SelectOption(label="주식 추가", value="add", emoji="🆕"),
            discord.SelectOption(label="주식 삭제", value="remove", emoji="🗑️"),
            discord.SelectOption(label="가격 설정", value="set", emoji="⚙️"),
        ]
    )
    async def stock_action_select(self, itx: discord.Interaction, select: discord.ui.Select):
        await itx.response.send_modal(AdminStockModal(select.values[0]))

    @discord.ui.button(label="전체 폭등", emoji="🚀", style=discord.ButtonStyle.success)
    async def all_rise_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(AdminStockAllModal("rise"))

    @discord.ui.button(label="전체 폭락", emoji="📉", style=discord.ButtonStyle.danger)
    async def all_fall_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_modal(AdminStockAllModal("fall"))

class AdminStockModal(discord.ui.Modal):
    name = discord.ui.TextInput(label="종목명", placeholder="종목명을 입력하세요", min_length=1, max_length=50)
    price = discord.ui.TextInput(label="가격", placeholder="가격을 입력하세요", min_length=1, max_length=10, required=False)

    def __init__(self, action: str):
        super().__init__(title=f"주식 {action}")
        self.action = action
        if action == "remove":
            self.remove_item(self.price)

    async def on_submit(self, itx: discord.Interaction):
        if not await check_owner_interaction(itx): return
        try:
            name = self.name.value
            if self.action == "add":
                price = int(self.price.value)
                if price <= 0: return await itx.response.send_message(embed=err("오류", "가격은 1 이상이어야 합니다."), ephemeral=True)
                cur.execute("INSERT OR REPLACE INTO stocks VALUES (?,?)", (name, price))
                conn.commit()
                log_admin_action(itx.user.id, 0, f"STOCK_ADD {name}", price)
                await itx.response.send_message(embed=ok("주식 추가 완료", f"**{name}** 종목 추가 (가격: `{price:,}원`)"), ephemeral=True)
            elif self.action == "remove":
                cur.execute("DELETE FROM stocks WHERE name=?", (name,))
                cur.execute("DELETE FROM portfolio WHERE stock=?", (name,))
                conn.commit()
                log_admin_action(itx.user.id, 0, f"STOCK_REMOVE {name}")
                await itx.response.send_message(embed=ok("주식 삭제 완료", f"**{name}** 종목 삭제"), ephemeral=True)
            elif self.action == "set":
                price = int(self.price.value)
                if price <= 0: return await itx.response.send_message(embed=err("오류", "가격은 1 이상이어야 합니다."), ephemeral=True)
                if not stock_price(name):
                    return await itx.response.send_message(embed=err("종목 없음", f"'{name}' 종목이 존재하지 않습니다."), ephemeral=True)
                stock_set_price(name, price)
                log_admin_action(itx.user.id, 0, f"STOCK_SET_PRICE {name}", price)
                await itx.response.send_message(embed=ok("가격 설정 완료", f"**{name}** 가격을 `{price:,}원`으로 설정"), ephemeral=True)
        except ValueError:
            await itx.response.send_message(embed=err("입력 오류", "유효한 숫자를 입력하세요."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

class AdminStockAllModal(discord.ui.Modal):
    percent = discord.ui.TextInput(label="퍼센트", placeholder="예: 10 (10% 상승/하락)", min_length=1, max_length=5)

    def __init__(self, action: str):
        super().__init__(title=f"전체 {'폭등' if action == 'rise' else '폭락'}")
        self.action = action

    async def on_submit(self, itx: discord.Interaction):
        if not await check_owner_interaction(itx): return
        try:
            pct = float(self.percent.value)
            cur.execute("SELECT name, price FROM stocks")
            for name, price in cur.fetchall():
                new_price = max(1, int(price * (1 + pct/100))) if self.action == "rise" else max(1, int(price * (1 - pct/100)))
                stock_set_price(name, new_price)
            action_name = "폭등" if self.action == "rise" else "폭락"
            log_admin_action(itx.user.id, 0, f"STOCK_ALL_{action_name.upper()}", int(pct))
            await itx.response.send_message(embed=ok(f"전체 {action_name} 완료", f"모든 주식이 `{pct}%` {action_name}했습니다."), ephemeral=True)
        except ValueError:
            await itx.response.send_message(embed=err("입력 오류", "유효한 숫자를 입력하세요."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

class AdminUserInfoModal(discord.ui.Modal):
    user_id = discord.ui.TextInput(label="유저 ID", placeholder="정보를 조회할 유저의 ID를 입력하세요", min_length=1, max_length=20)

    async def on_submit(self, itx: discord.Interaction):
        if not await check_owner_interaction(itx): return
        try:
            uid = int(self.user_id.value)
            money = eco_get(uid)
            last_daily_ts = eco_get_daily(uid)
            last_daily_str = "기록 없음"
            if last_daily_ts:
                last_daily_str = f"<t:{last_daily_ts}:F>"

            cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
            portfolio = cur.fetchall()
            total_stock_value = 0
            stock_list = ""
            if portfolio:
                for stock, amount in portfolio:
                    price = stock_price(stock) or 0
                    val = price * amount
                    total_stock_value += val
                    stock_list += f"**{stock}**: `{amount}주` (평가액: `{val:,}원`)\n"
            else:
                stock_list = "보유 주식 없음"

            e = discord.Embed(title="👤 유저 정보", color=C["purple"], timestamp=datetime.datetime.utcnow())
            e.add_field(name="🆔 유저 ID", value=f"<@{uid}>", inline=False)
            e.add_field(name="💰 현금", value=f"`{money:,}원`", inline=True)
            e.add_field(name="📊 주식 자산", value=f"`{total_stock_value:,}원`", inline=True)
            e.add_field(name="💎 총 자산", value=f"`{money + total_stock_value:,}원`", inline=True)
            e.add_field(name="📅 마지막 출석", value=last_daily_str, inline=False)
            e.add_field(name="📈 보유 종목", value=stock_list, inline=False)
            e.set_footer(text="경제·주식 시스템")
            await itx.response.send_message(embed=e, ephemeral=True)
        except ValueError:
            await itx.response.send_message(embed=err("오류", "유효한 유저 ID를 입력하세요."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

class AdminLogView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="최근 로그 보기", emoji="📋", style=discord.ButtonStyle.primary)
    async def show_logs_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        try:
            cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY id DESC LIMIT 10")
            rows = cur.fetchall()
            if not rows:
                return await itx.response.send_message(embed=_e("📋 경제 로그", "기록된 로그가 없습니다.", C["blue"]), ephemeral=True)
            
            log_text = ""
            for admin_id, target_id, action, amount, ts in rows:
                time_str = f"<t:{ts}:R>"
                log_text += f"👤 <@{admin_id}> → "
                if target_id != 0:
                    log_text += f"<@{target_id}> "
                log_text += f"**{action}**"
                if amount:
                    log_text += f" (`{amount:,}`)"
                log_text += f" {time_str}\n"
            
            await itx.response.send_message(embed=_e("📋 최근 관리자 로그", log_text, C["purple"]), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"로그 조회 중 오류 발생: {e}"), ephemeral=True)

class AdminResetConfirmView(discord.ui.View):
    def __init__(self, reset_type: str):
        super().__init__(timeout=60)
        self.reset_type = reset_type

    @discord.ui.button(label="확인", emoji="✅", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        try:
            if self.reset_type == "economy":
                cur.execute("DELETE FROM economy")
                conn.commit()
                log_admin_action(itx.user.id, 0, "ECONOMY_RESET")
                await itx.response.send_message(embed=ok("경제 초기화 완료", "모든 경제 데이터가 초기화되었습니다."), ephemeral=True)
            elif self.reset_type == "portfolio":
                cur.execute("DELETE FROM portfolio")
                conn.commit()
                log_admin_action(itx.user.id, 0, "PORTFOLIO_RESET")
                await itx.response.send_message(embed=ok("포트폴리오 초기화 완료", "모든 포트폴리오 데이터가 초기화되었습니다."), ephemeral=True)
            elif self.reset_type == "stock":
                cur.execute("DELETE FROM stocks")
                cur.execute("DELETE FROM portfolio")
                cur.execute("DELETE FROM stock_history")
                conn.commit()
                log_admin_action(itx.user.id, 0, "STOCK_RESET")
                await itx.response.send_message(embed=ok("주식 초기화 완료", "모든 주식 데이터가 초기화되었습니다."), ephemeral=True)
        except Exception as e:
            await itx.response.send_message(embed=err("오류", f"초기화 중 오류 발생: {e}"), ephemeral=True)

    @discord.ui.button(label="취소", emoji="❌", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(embed=_e("ℹ️ 취소됨", "작업이 취소되었습니다.", C["blue"]), ephemeral=True)

class AdminMainView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="💰 돈 관리", style=discord.ButtonStyle.primary, emoji="💰")
    async def money_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        await itx.response.send_message(embed=_e("💰 돈 관리", "원하는 작업을 선택하세요.", C["gold"]), view=AdminMoneyManageView(), ephemeral=True)

    @discord.ui.button(label="📈 주식 관리", style=discord.ButtonStyle.success, emoji="📈")
    async def stock_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        await itx.response.send_message(embed=_e("📈 주식 관리", "원하는 작업을 선택하세요.", C["green"]), view=AdminStockManageView(), ephemeral=True)

    @discord.ui.button(label="👤 유저 관리", style=discord.ButtonStyle.secondary, emoji="👤")
    async def user_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        await itx.response.send_modal(AdminUserInfoModal())

    @discord.ui.button(label="📋 로그", style=discord.ButtonStyle.secondary, emoji="📋")
    async def log_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        await itx.response.send_message(embed=_e("📋 경제 로그", "로그를 조회하려면 버튼을 클릭하세요.", C["blue"]), view=AdminLogView(), ephemeral=True)

    @discord.ui.button(label="🔥 초기화", style=discord.ButtonStyle.danger, emoji="🔥")
    async def reset_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        if not await check_owner_interaction(itx): return
        options = [
            discord.SelectOption(label="경제 초기화", value="economy", emoji="💸"),
            discord.SelectOption(label="포트폴리오 초기화", value="portfolio", emoji="📊"),
            discord.SelectOption(label="주식 초기화", value="stock", emoji="📈"),
        ]
        class ResetSelect(discord.ui.Select):
            def __init__(self):
                super().__init__(placeholder="초기화할 항목을 선택하세요", options=options, min_values=1, max_values=1)
            async def callback(self, sel_itx: discord.Interaction):
                await sel_itx.response.send_message(
                    embed=_e("⚠️ 초기화 확인", "정말로 초기화하시겠습니까? 이 작업은 되돌릴 수 없습니다.", C["red"]),
                    view=AdminResetConfirmView(self.values[0]), ephemeral=True
                )
        view = discord.ui.View(timeout=60)
        view.add_item(ResetSelect())
        await itx.response.send_message(
            embed=_e("🔥 초기화", "초기화할 항목을 선택하세요.", C["red"]),
            view=view, ephemeral=True
        )

    @discord.ui.button(label="❌ 닫기", style=discord.ButtonStyle.danger, emoji="❌")
    async def close_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.edit_message(embed=_e("관리자 패널 종료", "패널이 종료되었습니다.", C["blue"]), view=None)

@bot.tree.command(name="관리자패널", description="관리자 전용 패널을 엽니다.")
async def cmd_admin_panel(itx: discord.Interaction):
    if not await check_owner_interaction(itx): return
    e = discord.Embed(title="🛡️ 관리자 패널", description="원하는 관리 작업을 선택하세요.", color=C["purple"], timestamp=datetime.datetime.utcnow())
    e.set_footer(text="경제·주식 관리자 시스템")
    await itx.response.send_message(embed=e, view=AdminMainView(), ephemeral=True)

# ================== 관리자 개별 명령어 (슬래시) ==================

@bot.tree.command(name="관리자돈추가", description="특정 유저에게 돈을 추가합니다. (관리자 전용)")
async def cmd_admin_money_add(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not await check_owner_interaction(itx): return
    if 금액 <= 0: return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
    eco_add(유저.id, 금액)
    log_admin_action(itx.user.id, 유저.id, "MONEY_ADD", 금액)
    await itx.response.send_message(embed=ok("돈 추가 완료", f"{유저.mention}에게 `{금액:,}원` 추가"), ephemeral=True)

@bot.tree.command(name="관리자돈차감", description="특정 유저의 돈을 차감합니다. (관리자 전용)")
async def cmd_admin_money_remove(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not await check_owner_interaction(itx): return
    if 금액 <= 0: return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
    if eco_get(유저.id) < 금액: return await itx.response.send_message(embed=err("잔액 부족", "대상 유저의 잔액이 부족합니다."), ephemeral=True)
    eco_sub(유저.id, 금액)
    log_admin_action(itx.user.id, 유저.id, "MONEY_REMOVE", 금액)
    await itx.response.send_message(embed=ok("돈 차감 완료", f"{유저.mention}에게서 `{금액:,}원` 차감"), ephemeral=True)

@bot.tree.command(name="관리자돈설정", description="특정 유저의 돈을 설정합니다. (관리자 전용)")
async def cmd_admin_money_set(itx: discord.Interaction, 유저: discord.Member, 금액: int):
    if not await check_owner_interaction(itx): return
    if 금액 < 0: return await itx.response.send_message(embed=err("오류", "금액은 0 이상이어야 합니다."), ephemeral=True)
    eco_set(유저.id, 금액)
    log_admin_action(itx.user.id, 유저.id, "MONEY_SET", 금액)
    await itx.response.send_message(embed=ok("돈 설정 완료", f"{유저.mention}의 잔액을 `{금액:,}원`으로 설정"), ephemeral=True)

@bot.tree.command(name="전체지급", description="모든 유저에게 돈을 지급합니다. (관리자 전용)")
async def cmd_money_all_give(itx: discord.Interaction, 금액: int):
    if not await check_owner_interaction(itx): return
    if 금액 <= 0: return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
    cur.execute("SELECT uid FROM economy")
    for (uid,) in cur.fetchall():
        eco_add(uid, 금액)
    log_admin_action(itx.user.id, 0, "MONEY_ALL_GIVE", 금액)
    await itx.response.send_message(embed=ok("전체 지급 완료", f"모든 유저에게 `{금액:,}원` 지급"), ephemeral=True)

@bot.tree.command(name="전체차감", description="모든 유저의 돈을 차감합니다. (관리자 전용)")
async def cmd_money_all_take(itx: discord.Interaction, 금액: int):
    if not await check_owner_interaction(itx): return
    if 금액 <= 0: return await itx.response.send_message(embed=err("오류", "금액은 1 이상이어야 합니다."), ephemeral=True)
    cur.execute("SELECT uid, money FROM economy")
    for uid, money in cur.fetchall():
        eco_set(uid, max(0, money - 금액))
    log_admin_action(itx.user.id, 0, "MONEY_ALL_TAKE", 금액)
    await itx.response.send_message(embed=ok("전체 차감 완료", f"모든 유저에게서 `{금액:,}원` 차감"), ephemeral=True)

@bot.tree.command(name="경제초기화", description="모든 경제 데이터를 초기화합니다. (관리자 전용)")
async def cmd_economy_reset(itx: discord.Interaction):
    if not await check_owner_interaction(itx): return
    await itx.response.send_message(
        embed=_e("⚠️ 경제 초기화 확인", "정말로 모든 경제 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("economy"), ephemeral=True
    )

@bot.tree.command(name="포트폴리오초기화", description="모든 포트폴리오 데이터를 초기화합니다. (관리자 전용)")
async def cmd_portfolio_reset(itx: discord.Interaction):
    if not await check_owner_interaction(itx): return
    await itx.response.send_message(
        embed=_e("⚠️ 포트폴리오 초기화 확인", "정말로 모든 포트폴리오 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("portfolio"), ephemeral=True
    )

@bot.tree.command(name="주식추가", description="새로운 주식 종목을 추가합니다. (관리자 전용)")
async def cmd_stock_add(itx: discord.Interaction, 종목명: str, 가격: int):
    if not await check_owner_interaction(itx): return
    if 가격 <= 0: return await itx.response.send_message(embed=err("오류", "가격은 1 이상이어야 합니다."), ephemeral=True)
    cur.execute("INSERT OR REPLACE INTO stocks VALUES (?,?)", (종목명, 가격))
    conn.commit()
    log_admin_action(itx.user.id, 0, f"STOCK_ADD {종목명}", 가격)
    await itx.response.send_message(embed=ok("주식 추가 완료", f"**{종목명}** 종목 추가 (가격: `{가격:,}원`)"), ephemeral=True)

@bot.tree.command(name="주식삭제", description="주식 종목을 삭제합니다. (관리자 전용)")
async def cmd_stock_remove(itx: discord.Interaction, 종목명: str):
    if not await check_owner_interaction(itx): return
    if not stock_price(종목명): return await itx.response.send_message(embed=err("종목 없음", f"'{종목명}' 종목이 존재하지 않습니다."), ephemeral=True)
    cur.execute("DELETE FROM stocks WHERE name=?", (종목명,))
    cur.execute("DELETE FROM portfolio WHERE stock=?", (종목명,))
    conn.commit()
    log_admin_action(itx.user.id, 0, f"STOCK_REMOVE {종목명}")
    await itx.response.send_message(embed=ok("주식 삭제 완료", f"**{종목명}** 종목 삭제"), ephemeral=True)

@bot.tree.command(name="주식가격설정", description="특정 주식의 가격을 설정합니다. (관리자 전용)")
async def cmd_stock_set_price(itx: discord.Interaction, 종목: str, 가격: int):
    if not await check_owner_interaction(itx): return
    if 가격 <= 0: return await itx.response.send_message(embed=err("오류", "가격은 1 이상이어야 합니다."), ephemeral=True)
    if not stock_price(종목): return await itx.response.send_message(embed=err("종목 없음", f"'{종목}' 종목이 존재하지 않습니다."), ephemeral=True)
    stock_set_price(종목, 가격)
    log_admin_action(itx.user.id, 0, f"STOCK_SET_PRICE {종목}", 가격)
    await itx.response.send_message(embed=ok("가격 설정 완료", f"**{종목}** 가격을 `{가격:,}원`으로 설정"), ephemeral=True)

@bot.tree.command(name="주식전체폭등", description="모든 주식 가격을 일정 비율로 폭등시킵니다. (관리자 전용)")
async def cmd_stock_all_rise(itx: discord.Interaction, 퍼센트: float):
    if not await check_owner_interaction(itx): return
    cur.execute("SELECT name, price FROM stocks")
    for name, price in cur.fetchall():
        new_price = max(1, int(price * (1 + 퍼센트/100)))
        stock_set_price(name, new_price)
    log_admin_action(itx.user.id, 0, "STOCK_ALL_RISE", int(퍼센트))
    await itx.response.send_message(embed=ok("전체 폭등 완료", f"모든 주식이 `{퍼센트}%` 상승했습니다."), ephemeral=True)

@bot.tree.command(name="주식전체폭락", description="모든 주식 가격을 일정 비율로 폭락시킵니다. (관리자 전용)")
async def cmd_stock_all_fall(itx: discord.Interaction, 퍼센트: float):
    if not await check_owner_interaction(itx): return
    cur.execute("SELECT name, price FROM stocks")
    for name, price in cur.fetchall():
        new_price = max(1, int(price * (1 - 퍼센트/100)))
        stock_set_price(name, new_price)
    log_admin_action(itx.user.id, 0, "STOCK_ALL_FALL", int(퍼센트))
    await itx.response.send_message(embed=ok("전체 폭락 완료", f"모든 주식이 `{퍼센트}%` 하락했습니다."), ephemeral=True)

@bot.tree.command(name="주식초기화", description="모든 주식 데이터를 초기화합니다. (관리자 전용)")
async def cmd_stock_reset(itx: discord.Interaction):
    if not await check_owner_interaction(itx): return
    await itx.response.send_message(
        embed=_e("⚠️ 주식 초기화 확인", "정말로 모든 주식 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("stock"), ephemeral=True
    )

@bot.tree.command(name="유저정보", description="특정 유저의 경제 정보를 조회합니다. (관리자 전용)")
async def cmd_user_info(itx: discord.Interaction, 유저: discord.Member):
    if not await check_owner_interaction(itx): return
    try:
        uid = 유저.id
        money = eco_get(uid)
        last_daily_ts = eco_get_daily(uid)
        last_daily_str = "기록 없음"
        if last_daily_ts:
            last_daily_str = f"<t:{last_daily_ts}:F>"

        cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
        portfolio = cur.fetchall()
        total_stock_value = 0
        stock_list = ""
        if portfolio:
            for stock, amount in portfolio:
                price = stock_price(stock) or 0
                val = price * amount
                total_stock_value += val
                stock_list += f"**{stock}**: `{amount}주` (평가액: `{val:,}원`)\n"
        else:
            stock_list = "보유 주식 없음"

        e = discord.Embed(title="👤 유저 정보", color=C["purple"], timestamp=datetime.datetime.utcnow())
        e.set_thumbnail(url=유저.display_avatar.url)
        e.add_field(name="🆔 유저", value=유저.mention, inline=False)
        e.add_field(name="💰 현금", value=f"`{money:,}원`", inline=True)
        e.add_field(name="📊 주식 자산", value=f"`{total_stock_value:,}원`", inline=True)
        e.add_field(name="💎 총 자산", value=f"`{money + total_stock_value:,}원`", inline=True)
        e.add_field(name="📅 마지막 출석", value=last_daily_str, inline=False)
        e.add_field(name="📈 보유 종목", value=stock_list, inline=False)
        e.set_footer(text="경제·주식 시스템")
        await itx.response.send_message(embed=e, ephemeral=True)
    except Exception as e:
        await itx.response.send_message(embed=err("오류", f"처리 중 오류 발생: {e}"), ephemeral=True)

@bot.tree.command(name="경제로그", description="최근 관리자 경제 로그를 확인합니다. (관리자 전용)")
async def cmd_economy_log(itx: discord.Interaction):
    if not await check_owner_interaction(itx): return
    try:
        cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY id DESC LIMIT 15")
        rows = cur.fetchall()
        if not rows:
            return await itx.response.send_message(embed=_e("📋 경제 로그", "기록된 로그가 없습니다.", C["blue"]), ephemeral=True)
        
        log_text = ""
        for admin_id, target_id, action, amount, ts in rows:
            time_str = f"<t:{ts}:R>"
            log_text += f"👤 <@{admin_id}> → "
            if target_id != 0:
                log_text += f"<@{target_id}> "
            log_text += f"**{action}**"
            if amount:
                log_text += f" (`{amount:,}`)"
            log_text += f" {time_str}\n"
        
        await itx.response.send_message(embed=_e("📋 최근 관리자 로그", log_text, C["purple"]), ephemeral=True)
    except Exception as e:
        await itx.response.send_message(embed=err("오류", f"로그 조회 중 오류 발생: {e}"), ephemeral=True)

# ================== 그래프 생성 함수 ==================
async def generate_stock_graph(stock_name: str, period: str):
    """
    주식 그래프를 생성합니다.
    period: '1h', '6h', '24h'
    """
    try:
        now = int(time.time())
        if period == "1h":
            start_time = now - 3600
        elif period == "6h":
            start_time = now - 21600
        else:  # 24h
            start_time = now - 86400

        cur.execute(
            "SELECT price, created_at FROM stock_history WHERE stock=? AND created_at >= ? ORDER BY created_at ASC",
            (stock_name, start_time)
        )
        rows = cur.fetchall()
        
        if len(rows) < 2:
            return None, err("데이터 부족", f"'{stock_name}'의 {period} 기간 데이터가 부족합니다.")

        prices = [r[0] for r in rows]
        times = [datetime.datetime.fromtimestamp(r[1]) for r in rows]

        # 한글 폰트 설정
        font_path = None
        try:
            # Render 환경에서 나눔고딕 또는 맑은 고딕 폰트를 찾습니다.
            for f in fm.findSystemFonts():
                if 'nanum' in f.lower() or 'malgun' in f.lower():
                    font_path = f
                    break
            if font_path:
                font_prop = fm.FontProperties(fname=font_path)
                plt.rcParams['font.family'] = font_prop.get_name()
        except Exception:
            pass
        
        plt.rcParams['axes.unicode_minus'] = False  # 마이너스 부호 깨짐 방지

        # 그래프 스타일 설정
        plt.style.use('dark_background')
        fig, ax = plt.subplots(figsize=(10, 5))
        
        # 그라데이션 효과를 위한 배경색 설정
        fig.patch.set_facecolor('#1e1e1e')
        ax.set_facecolor('#2d2d2d')
        
        # 라인 그래프 (glow 효과)
        ax.plot(times, prices, color='#00ffcc', linewidth=2.5, alpha=0.9)
        ax.fill_between(times, prices, min(prices), color='#00ffcc', alpha=0.1)

        # 현재가, 변동률 계산
        current_price = prices[-1]
        first_price = prices[0]
        change_pct = ((current_price - first_price) / first_price) * 100
        
        # 최고가, 최저가
        max_price = max(prices)
        min_price = min(prices)
        max_time = times[prices.index(max_price)]
        min_time = times[prices.index(min_price)]

        # 포맷터 설정
        if period == "1h":
            date_fmt = mdates.DateFormatter('%H:%M')
        elif period == "6h":
            date_fmt = mdates.DateFormatter('%H:%M')
        else:
            date_fmt = mdates.DateFormatter('%m/%d %H:00')
        
        ax.xaxis.set_major_formatter(date_fmt)
        plt.xticks(rotation=45)
        
        # 그리드
        ax.grid(True, linestyle='--', alpha=0.3, color='white')
        
        # 레이블 및 제목
        ax.set_ylabel('가격 (원)', fontsize=12, color='white')
        ax.set_xlabel('시간', fontsize=12, color='white')
        
        title = f"{stock_name} 주가 그래프"
        ax.set_title(title, fontsize=16, color='white', pad=20)
        
        # 정보 박스 (우측 상단)
        info_text = f"현재가: {current_price:,}원\n변동률: {change_pct:+.2f}%\n최고가: {max_price:,}원\n최저가: {min_price:,}원"
        props = dict(boxstyle='round', facecolor='#2d2d2d', alpha=0.8, edgecolor='#00ffcc')
        ax.text(0.98, 0.97, info_text, transform=ax.transAxes, fontsize=10,
                verticalalignment='top', horizontalalignment='right', bbox=props, color='white')
        
        # 최고가/최저가 포인트 표시
        ax.scatter(max_time, max_price, color='red', s=50, zorder=5, label=f'최고가 ({max_price:,}원)')
        ax.scatter(min_time, min_price, color='blue', s=50, zorder=5, label=f'최저가 ({min_price:,}원)')
        ax.legend(loc='upper left', fontsize=10)

        plt.tight_layout()
        
        # BytesIO로 저장
        buf = io.BytesIO()
        plt.savefig(buf, format='png', dpi=100, bbox_inches='tight')
        buf.seek(0)
        plt.close(fig)  # 메모리 누수 방지

        file = discord.File(buf, filename=f"{stock_name}_graph.png")
        embed = _e(f"📊 {stock_name} 그래프 ({period})", f"현재가: **{current_price:,}원** | 변동률: **{change_pct:+.2f}%**", C["blue"])
        embed.set_image(url=f"attachment://{stock_name}_graph.png")
        embed.set_footer(text=f"최고가: {max_price:,}원 | 최저가: {min_price:,}원")
        
        return file, embed
    except Exception as e:
        print(f"[ERROR] 그래프 생성 실패: {e}")
        return None, err("그래프 생성 오류", f"그래프를 생성하는 중 오류가 발생했습니다.")

# ============================================================
# =====================  PREFIX COMMANDS  =====================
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

# prefix — 주식목록은 텍스트로도 볼 수 있게 유지, 구매/판매는 패널 안내
@bot.command(name="주식", aliases=["stocks", "주식목록"])
async def pfx_stock(ctx: commands.Context):
    view = StockPanelView()
    await ctx.send(embed=view._market_embed(), view=view)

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

@bot.command(name="주식랭킹", aliases=["stockrank"])
async def pfx_stock_rank(ctx: commands.Context):
    cur.execute("SELECT uid, money FROM economy")
    ranking = []
    for uid, cash in cur.fetchall():
        total = cash
        cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
        for stock, amount in cur.fetchall():
            p = stock_price(stock) or 0
            total += p * amount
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

@bot.command(name="주식그래프", aliases=["stockgraph", "그래프"])
async def pfx_stock_graph(ctx: commands.Context, 종목: str):
    try:
        if not stock_price(종목):
            return await ctx.send(embed=err("종목 오류", f"'{종목}' 종목을 찾을 수 없습니다."))
        await ctx.send(
            embed=_e("📊  기간 선택", f"**{종목}**의 그래프를 조회할 기간을 선택하세요.", C["blue"]),
            view=GraphPeriodView(종목)
        )
    except Exception as e:
        await ctx.send(embed=err("오류", f"그래프 조회 중 오류가 발생했습니다: {e}"))

@bot.command(name="관리자패널", aliases=["admin", "관리자"])
async def pfx_admin_panel(ctx: commands.Context):
    if not await check_owner_context(ctx): return
    e = discord.Embed(title="🛡️ 관리자 패널", description="원하는 관리 작업을 선택하세요.", color=C["purple"], timestamp=datetime.datetime.utcnow())
    e.set_footer(text="경제·주식 관리자 시스템")
    await ctx.send(embed=e, view=AdminMainView())

@bot.command(name="관리자돈추가", aliases=["admoney"])
async def pfx_admin_money_add(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not await check_owner_context(ctx): return
    if 금액 <= 0: return await ctx.send(embed=err("오류", "금액은 1 이상이어야 합니다."))
    eco_add(유저.id, 금액)
    log_admin_action(ctx.author.id, 유저.id, "MONEY_ADD", 금액)
    await ctx.send(embed=ok("돈 추가 완료", f"{유저.mention}에게 `{금액:,}원` 추가"))

@bot.command(name="관리자돈차감", aliases=["rmmoney"])
async def pfx_admin_money_remove(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not await check_owner_context(ctx): return
    if 금액 <= 0: return await ctx.send(embed=err("오류", "금액은 1 이상이어야 합니다."))
    if eco_get(유저.id) < 금액: return await ctx.send(embed=err("잔액 부족", "대상 유저의 잔액이 부족합니다."))
    eco_sub(유저.id, 금액)
    log_admin_action(ctx.author.id, 유저.id, "MONEY_REMOVE", 금액)
    await ctx.send(embed=ok("돈 차감 완료", f"{유저.mention}에게서 `{금액:,}원` 차감"))

@bot.command(name="관리자돈설정", aliases=["setmoney"])
async def pfx_admin_money_set(ctx: commands.Context, 유저: discord.Member, 금액: int):
    if not await check_owner_context(ctx): return
    if 금액 < 0: return await ctx.send(embed=err("오류", "금액은 0 이상이어야 합니다."))
    eco_set(유저.id, 금액)
    log_admin_action(ctx.author.id, 유저.id, "MONEY_SET", 금액)
    await ctx.send(embed=ok("돈 설정 완료", f"{유저.mention}의 잔액을 `{금액:,}원`으로 설정"))

@bot.command(name="전체지급", aliases=["giveall"])
async def pfx_money_all_give(ctx: commands.Context, 금액: int):
    if not await check_owner_context(ctx): return
    if 금액 <= 0: return await ctx.send(embed=err("오류", "금액은 1 이상이어야 합니다."))
    cur.execute("SELECT uid FROM economy")
    for (uid,) in cur.fetchall():
        eco_add(uid, 금액)
    log_admin_action(ctx.author.id, 0, "MONEY_ALL_GIVE", 금액)
    await ctx.send(embed=ok("전체 지급 완료", f"모든 유저에게 `{금액:,}원` 지급"))

@bot.command(name="전체차감", aliases=["takeall"])
async def pfx_money_all_take(ctx: commands.Context, 금액: int):
    if not await check_owner_context(ctx): return
    if 금액 <= 0: return await ctx.send(embed=err("오류", "금액은 1 이상이어야 합니다."))
    cur.execute("SELECT uid, money FROM economy")
    for uid, money in cur.fetchall():
        eco_set(uid, max(0, money - 금액))
    log_admin_action(ctx.author.id, 0, "MONEY_ALL_TAKE", 금액)
    await ctx.send(embed=ok("전체 차감 완료", f"모든 유저에게서 `{금액:,}원` 차감"))

@bot.command(name="경제초기화", aliases=["reseteco"])
async def pfx_economy_reset(ctx: commands.Context):
    if not await check_owner_context(ctx): return
    await ctx.send(
        embed=_e("⚠️ 경제 초기화 확인", "정말로 모든 경제 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("economy")
    )

@bot.command(name="포트폴리오초기화", aliases=["resetport"])
async def pfx_portfolio_reset(ctx: commands.Context):
    if not await check_owner_context(ctx): return
    await ctx.send(
        embed=_e("⚠️ 포트폴리오 초기화 확인", "정말로 모든 포트폴리오 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("portfolio")
    )

@bot.command(name="주식추가", aliases=["addstock"])
async def pfx_stock_add(ctx: commands.Context, 종목명: str, 가격: int):
    if not await check_owner_context(ctx): return
    if 가격 <= 0: return await ctx.send(embed=err("오류", "가격은 1 이상이어야 합니다."))
    cur.execute("INSERT OR REPLACE INTO stocks VALUES (?,?)", (종목명, 가격))
    conn.commit()
    log_admin_action(ctx.author.id, 0, f"STOCK_ADD {종목명}", 가격)
    await ctx.send(embed=ok("주식 추가 완료", f"**{종목명}** 종목 추가 (가격: `{가격:,}원`)"))

@bot.command(name="주식삭제", aliases=["removestock"])
async def pfx_stock_remove(ctx: commands.Context, 종목명: str):
    if not await check_owner_context(ctx): return
    if not stock_price(종목명): return await ctx.send(embed=err("종목 없음", f"'{종목명}' 종목이 존재하지 않습니다."))
    cur.execute("DELETE FROM stocks WHERE name=?", (종목명,))
    cur.execute("DELETE FROM portfolio WHERE stock=?", (종목명,))
    conn.commit()
    log_admin_action(ctx.author.id, 0, f"STOCK_REMOVE {종목명}")
    await ctx.send(embed=ok("주식 삭제 완료", f"**{종목명}** 종목 삭제"))

@bot.command(name="주식가격설정", aliases=["setstockprice"])
async def pfx_stock_set_price(ctx: commands.Context, 종목: str, 가격: int):
    if not await check_owner_context(ctx): return
    if 가격 <= 0: return await ctx.send(embed=err("오류", "가격은 1 이상이어야 합니다."))
    if not stock_price(종목): return await ctx.send(embed=err("종목 없음", f"'{종목}' 종목이 존재하지 않습니다."))
    stock_set_price(종목, 가격)
    log_admin_action(ctx.author.id, 0, f"STOCK_SET_PRICE {종목}", 가격)
    await ctx.send(embed=ok("가격 설정 완료", f"**{종목}** 가격을 `{가격:,}원`으로 설정"))

@bot.command(name="주식전체폭등", aliases=["allrise"])
async def pfx_stock_all_rise(ctx: commands.Context, 퍼센트: float):
    if not await check_owner_context(ctx): return
    cur.execute("SELECT name, price FROM stocks")
    for name, price in cur.fetchall():
        new_price = max(1, int(price * (1 + 퍼센트/100)))
        stock_set_price(name, new_price)
    log_admin_action(ctx.author.id, 0, "STOCK_ALL_RISE", int(퍼센트))
    await ctx.send(embed=ok("전체 폭등 완료", f"모든 주식이 `{퍼센트}%` 상승했습니다."))

@bot.command(name="주식전체폭락", aliases=["allfall"])
async def pfx_stock_all_fall(ctx: commands.Context, 퍼센트: float):
    if not await check_owner_context(ctx): return
    cur.execute("SELECT name, price FROM stocks")
    for name, price in cur.fetchall():
        new_price = max(1, int(price * (1 - 퍼센트/100)))
        stock_set_price(name, new_price)
    log_admin_action(ctx.author.id, 0, "STOCK_ALL_FALL", int(퍼센트))
    await ctx.send(embed=ok("전체 폭락 완료", f"모든 주식이 `{퍼센트}%` 하락했습니다."))

@bot.command(name="주식초기화", aliases=["resetstock"])
async def pfx_stock_reset(ctx: commands.Context):
    if not await check_owner_context(ctx): return
    await ctx.send(
        embed=_e("⚠️ 주식 초기화 확인", "정말로 모든 주식 데이터를 초기화하시겠습니까?", C["red"]),
        view=AdminResetConfirmView("stock")
    )

@bot.command(name="유저정보", aliases=["userinfo"])
async def pfx_user_info(ctx: commands.Context, 유저: discord.Member):
    if not await check_owner_context(ctx): return
    try:
        uid = 유저.id
        money = eco_get(uid)
        last_daily_ts = eco_get_daily(uid)
        last_daily_str = "기록 없음"
        if last_daily_ts:
            last_daily_str = f"<t:{last_daily_ts}:F>"

        cur.execute("SELECT stock, amount FROM portfolio WHERE uid=?", (uid,))
        portfolio = cur.fetchall()
        total_stock_value = 0
        stock_list = ""
        if portfolio:
            for stock, amount in portfolio:
                price = stock_price(stock) or 0
                val = price * amount
                total_stock_value += val
                stock_list += f"**{stock}**: `{amount}주` (평가액: `{val:,}원`)\n"
        else:
            stock_list = "보유 주식 없음"

        e = discord.Embed(title="👤 유저 정보", color=C["purple"], timestamp=datetime.datetime.utcnow())
        e.set_thumbnail(url=유저.display_avatar.url)
        e.add_field(name="🆔 유저", value=유저.mention, inline=False)
        e.add_field(name="💰 현금", value=f"`{money:,}원`", inline=True)
        e.add_field(name="📊 주식 자산", value=f"`{total_stock_value:,}원`", inline=True)
        e.add_field(name="💎 총 자산", value=f"`{money + total_stock_value:,}원`", inline=True)
        e.add_field(name="📅 마지막 출석", value=last_daily_str, inline=False)
        e.add_field(name="📈 보유 종목", value=stock_list, inline=False)
        e.set_footer(text="경제·주식 시스템")
        await ctx.send(embed=e)
    except Exception as e:
        await ctx.send(embed=err("오류", f"처리 중 오류 발생: {e}"))

@bot.command(name="경제로그", aliases=["economylog"])
async def pfx_economy_log(ctx: commands.Context):
    if not await check_owner_context(ctx): return
    try:
        cur.execute("SELECT admin_id, target_id, action, amount, created_at FROM admin_logs ORDER BY id DESC LIMIT 15")
        rows = cur.fetchall()
        if not rows:
            return await ctx.send(embed=_e("📋 경제 로그", "기록된 로그가 없습니다.", C["blue"]))
        
        log_text = ""
        for admin_id, target_id, action, amount, ts in rows:
            time_str = f"<t:{ts}:R>"
            log_text += f"👤 <@{admin_id}> → "
            if target_id != 0:
                log_text += f"<@{target_id}> "
            log_text += f"**{action}**"
            if amount:
                log_text += f" (`{amount:,}`)"
            log_text += f" {time_str}\n"
        
        await ctx.send(embed=_e("📋 최근 관리자 로그", log_text, C["purple"]))
    except Exception as e:
        await ctx.send(embed=err("오류", f"로그 조회 중 오류 발생: {e}"))

# ============================================================
# =========================  EVENTS  =========================
# ============================================================

@bot.event
async def on_ready():
    init_db()
    await bot.tree.sync()
    bot.loop.create_task(stock_loop())
    bot.loop.create_task(cleanup_history_loop())
    
    print(f"✅  {bot.user} ({bot.user.id}) 로그인 완료")
    print(f"👑  관리자 ID: {OWNER_IDS}")
    print("📈  주식 자동 변동 루프 시작 (1분 간격)")
    print("🧹  주식 히스토리 정리 루프 시작 (1시간 간격)")

# ================== RUN ==================
if __name__ == "__main__":
    keep_alive()
    import asyncio
    asyncio.run(bot.start(TOKEN))