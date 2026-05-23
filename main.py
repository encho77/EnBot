# ================== IMPORT ==================
import asyncio
import datetime
import os
import random
import sqlite3
import time
from threading import Thread

import discord
from discord.ext import commands
from flask import Flask, jsonify

# ================== CONFIG ==================
TOKEN       = os.getenv("TOKEN")
DAILY_MONEY     = 500_000   # 출석 보상
SALARY_AMOUNT   = 100_000   # 월급
SALARY_COOLDOWN = 10        # 월급 쿨타임(초)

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
        await asyncio.sleep(300)  # 5분마다 변동
        cur.execute("SELECT name, price FROM stocks")
        for name, old_price in cur.fetchall():
            pct       = random.uniform(-3.0, 3.0)
            new_price = max(1, int(old_price * (1 + pct / 100)))
            stock_set_price(name, new_price)
            print(f"[주가변동] {name}: {old_price:,} → {new_price:,} ({pct:+.2f}%)")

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

# ── 메인 주식 패널 버튼 ──
class StockPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)

    def _market_embed(self) -> discord.Embed:
        cur.execute("SELECT name, price FROM stocks ORDER BY name")
        rows = cur.fetchall()
        desc = "\n".join(f"📈 **{name}** ─ `{price:,}원`" for name, price in rows)
        e = _e("📊  주식 시장", desc, C["blue"])
        e.set_footer(text="5분마다 시세가 자동으로 변동됩니다.")
        return e

    @discord.ui.button(label="구매", emoji="📈", style=discord.ButtonStyle.success)
    async def buy_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.send_message(
            embed=_e("📈  종목 선택", "구매할 종목을 드롭다운에서 선택하세요.", C["green"]),
            view=StockSelectView("buy"), ephemeral=True
        )

    @discord.ui.button(label="판매", emoji="💸", style=discord.ButtonStyle.danger)
    async def sell_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        # 보유 종목이 있는지 먼저 확인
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

    @discord.ui.button(label="🔄 새로고침", style=discord.ButtonStyle.secondary)
    async def refresh_btn(self, itx: discord.Interaction, _: discord.ui.Button):
        await itx.response.edit_message(embed=self._market_embed(), view=self)

@bot.tree.command(name="주식", description="주식 시장을 엽니다. 구매·판매·조회를 버튼으로!")
async def cmd_stock_panel(itx: discord.Interaction):
    view = StockPanelView()
    await itx.response.send_message(embed=view._market_embed(), view=view)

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
# =========================  EVENTS  =========================
# ============================================================

@bot.event
async def on_ready():
    init_db()
    await bot.tree.sync()
    bot.loop.create_task(stock_loop())
    print(f"✅  {bot.user} ({bot.user.id}) 로그인 완료")
    print("📈  주식 자동 변동 루프 시작 (5분 간격)")

# ================== RUN ==================
if __name__ == "__main__":
    keep_alive()
    import asyncio
    asyncio.run(bot.start(TOKEN))
