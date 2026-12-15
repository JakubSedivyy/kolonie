"""Tři boti obchodující přes Alpaku. Každý má vlastní trh, aby si nelezli do pozic."""
from __future__ import annotations
from datetime import datetime, timedelta, time as dtime

import numpy as np
import pandas as pd

from .base import BarAgent, Entry
from ..indicators import ema, atr, rsi, session_vwap

NY = "America/New_York"


class OrbitAgent(BarAgent):
    """ORBIT - akcie, Opening Range Breakout.
    Prvních 15 minut po otevření burzy změří rozpětí. Když cena rozpětí prorazí nahoru
    se silným objemem a nad VWAP, koupí. Stop pod rozpětím, cíl 2x riziko.
    Před koncem obchodování všechno prodá (žádné držení přes noc)."""
    name = "Orbit"
    asset_class = "stock"
    minutes = 5
    lookback_bars = 120
    risk_per_trade = 0.01
    max_position_frac = 0.30
    max_positions = 3
    or_bars = 3                  # 3 x 5 min = 15 min
    vol_mult = 1.5
    max_stop_pct = 0.025
    rr = 2.0
    last_entry = dtime(11, 30)   # do kdy smí vstoupit
    core = ["SPY", "QQQ"]
    default_watch = ["NVDA", "TSLA", "AMD", "AAPL", "META", "AMZN", "PLTR", "COIN", "MSTR", "SMCI"]

    def __init__(self, wallet=None):
        super().__init__(wallet)
        self.traded_today: dict[str, str] = {}

    def universe(self, ctx):
        movers = ctx.get("stock_movers") or self.default_watch
        return list(dict.fromkeys(self.core + movers[:10]))

    def prepare(self, df):
        df = df.copy()
        ny = df.index.tz_convert(NY)
        df["t"] = ny.time
        df["day"] = ny.date
        df = df[(df["t"] >= dtime(9, 30)) & (df["t"] < dtime(16, 0))]
        if df.empty:
            return df
        df["bar_no"] = df.groupby("day").cumcount()
        first = df[df["bar_no"] < self.or_bars].groupby("day")
        df["or_high"] = df["day"].map(first["high"].max())
        df["or_low"] = df["day"].map(first["low"].min())
        df["or_vol"] = df["day"].map(first["volume"].mean())
        df["vwap"] = session_vwap(df, df["day"])
        # běžný objem posledních hodin (ranní rozpětí má vždy obří objem, srovnání s ním skoro nikdy neprošlo)
        df["vol_ref"] = df["volume"].rolling(12, min_periods=4).mean().shift(1)
        return df

    def can_enter(self, ts):
        t = ts.tz_convert(NY).time()
        first = (datetime.combine(datetime(2000, 1, 1), dtime(9, 30)) + timedelta(minutes=5 * self.or_bars)).time()
        return first <= t <= self.last_entry

    def must_flatten(self, ts):
        return ts.tz_convert(NY).time() >= dtime(15, 50)

    def entry(self, df, i, ctx):
        r = df.iloc[i]
        if r["bar_no"] < self.or_bars or pd.isna(r["or_high"]):
            return None
        key = f'{r["day"]}'
        sym = ctx.get("symbol")
        if self.traded_today.get(sym) == key:
            return None
        prev_close = df["close"].iloc[i - 1] if i > 0 else r["close"]
        broke = r["close"] > r["or_high"] and prev_close <= r["or_high"]
        vol_ref = r["vol_ref"] if not pd.isna(r["vol_ref"]) else r["or_vol"]
        if not (broke and r["close"] > r["vwap"] and r["volume"] > self.vol_mult * vol_ref):
            return None
        stop = r["or_low"]
        risk = (r["close"] - stop) / r["close"]
        if risk > self.max_stop_pct:            # moc široké rozpětí -> stop v půlce
            stop = (r["or_high"] + r["or_low"]) / 2
            risk = (r["close"] - stop) / r["close"]
            if risk > self.max_stop_pct or risk <= 0:
                return None
        self.traded_today[sym] = key
        return Entry(stop=stop, target=r["close"] * (1 + self.rr * risk),
                     reason=f"průraz ranního rozpětí {r['or_high']:.2f}, objem {r['volume']/vol_ref:.1f}x běžného")

    can_short = True

    def short_entry(self, df, i, ctx):
        """Zrcadlo průrazu: cena propadne pod ranní minimum se silným objemem a pod VWAP -> short."""
        r = df.iloc[i]
        if r["bar_no"] < self.or_bars or pd.isna(r["or_low"]):
            return None
        key, sym = f'{r["day"]}', ctx.get("symbol")
        if self.traded_today.get(sym) == key:
            return None
        prev_close = df["close"].iloc[i - 1] if i > 0 else r["close"]
        vol_ref = r["vol_ref"] if not pd.isna(r["vol_ref"]) else r["or_vol"]
        broke = r["close"] < r["or_low"] and prev_close >= r["or_low"]
        if not (broke and r["close"] < r["vwap"] and r["volume"] > self.vol_mult * vol_ref):
            return None
        stop = r["or_high"]
        risk = (stop - r["close"]) / r["close"]
        if risk > self.max_stop_pct:
            stop = (r["or_high"] + r["or_low"]) / 2
            risk = (stop - r["close"]) / r["close"]
            if risk > self.max_stop_pct or risk <= 0:
                return None
        self.traded_today[sym] = key
        return Entry(stop=stop, target=r["close"] * (1 - self.rr * risk),
                     reason=f"propad pod ranní minimum {r['or_low']:.2f}, objem {r['volume']/vol_ref:.1f}x běžného")


class TrendAgent(BarAgent):
    """TRENDY - velké kryptoměny 24/7, sleduje trend.
    Režim "cross": koupí, když EMA 20 překříží EMA 50 nad EMA 200.
    Režim "donchian": koupí průraz maxima posledních N svíček nad EMA 200 (méně obchodů, delší trendy).
    Stop 2.5x ATR + trailing. Laboratoř vybírá režim, délku svíček a počet coinů podle výsledků."""
    name = "Trendy"
    asset_class = "crypto"
    crypto = True
    minutes = 60
    lookback_bars = 400
    risk_per_trade = 0.01
    max_position_frac = 0.25
    max_positions = 3
    atr_mult = 2.5
    mode = "donchian"
    donchian_n = 48
    top_n = 3
    preferred = ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "LINK/USD", "AVAX/USD", "LTC/USD", "DOT/USD"]

    def universe(self, ctx):
        avail = ctx.get("crypto_majors") or self.preferred
        return [s for s in self.preferred if s in avail][: self.top_n] or avail[: self.top_n]

    def prepare(self, df):
        df = df.copy()
        df["ema20"], df["ema50"], df["ema200"] = ema(df["close"], 20), ema(df["close"], 50), ema(df["close"], 200)
        df["atr"] = atr(df, 14)
        df["hh"] = df["high"].rolling(self.donchian_n).max().shift(1)
        df["ll"] = df["low"].rolling(max(2, self.donchian_n // 2)).min().shift(1)
        return df

    def entry(self, df, i, ctx):
        if i < 210:
            return None
        r, p = df.iloc[i], df.iloc[i - 1]
        if r["close"] <= r["ema200"]:
            return None
        if self.mode == "cross":
            sig = p["ema20"] <= p["ema50"] and r["ema20"] > r["ema50"]
            why = "EMA20 překřížila EMA50"
        else:
            sig = r["close"] > r["hh"] and p["close"] <= p["hh"]
            why = f"průraz {self.donchian_n}-svíčkového maxima"
        if not sig:
            return None
        atr_pct = r["atr"] / r["close"]
        if not (0.002 <= atr_pct <= 0.04):
            return None
        stop_pct = self.atr_mult * atr_pct
        return Entry(stop=r["close"] * (1 - stop_pct), trail_pct=stop_pct, max_hold_min=7 * 24 * 60,
                     reason=f"{why}, ATR {atr_pct*100:.2f} %")

    def exit_signal(self, df, i, lot):
        r = df.iloc[i]
        if self.mode == "cross" and r["ema20"] < r["ema50"]:
            return "trend se otočil"
        if self.mode == "donchian" and r["close"] < r["ll"]:
            return "pád pod minimum kanálu"
        return None

    can_short = True

    def short_entry(self, df, i, ctx):
        """Zrcadlo: sestupný trend pod EMA 200 a propad pod minimum kanálu (nebo EMA20 pod EMA50)."""
        if i < 210:
            return None
        r, p = df.iloc[i], df.iloc[i - 1]
        if r["close"] >= r["ema200"]:
            return None
        lo = df["low"].rolling(self.donchian_n).min().shift(1)
        if self.mode == "cross":
            sig, why = p["ema20"] >= p["ema50"] and r["ema20"] < r["ema50"], "EMA20 klesla pod EMA50"
        else:
            sig, why = r["close"] < lo.iloc[i] and p["close"] >= lo.iloc[i - 1], f"propad pod {self.donchian_n}-svíčkové minimum"
        if not sig:
            return None
        atr_pct = r["atr"] / r["close"]
        if not (0.002 <= atr_pct <= 0.04):
            return None
        stop_pct = self.atr_mult * atr_pct
        return Entry(stop=r["close"] * (1 + stop_pct), trail_pct=stop_pct, max_hold_min=7 * 24 * 60,
                     reason=f"{why} pod EMA 200, ATR {atr_pct*100:.2f} %")

    def short_exit_signal(self, df, i, lot):
        r = df.iloc[i]
        hh = df["high"].rolling(max(2, self.donchian_n // 2)).max().shift(1).iloc[i]
        if self.mode == "cross" and r["ema20"] > r["ema50"]:
            return "trend se otočil nahoru"
        if self.mode == "donchian" and r["close"] > hh:
            return "průraz nad maximum kanálu"
        return None


class MemeAgent(BarAgent):
    """MEMEC - meme coiny na Alpace (DOGE, SHIB, PEPE…), 5min svíčky.
    Hledá náhlý výbuch objemu (3x víc než průměr za 24 h) spolu s průrazem 2hodinového maxima.
    Rychle dovnitř, rychle ven: stop -4 %, trailing 4 %, cíl +10 %, max 4 hodiny."""
    name = "Memec"
    asset_class = "meme"
    crypto = True
    minutes = 5
    lookback_bars = 320
    risk_per_trade = 0.01
    max_position_frac = 0.25
    max_positions = 3
    trades_in_risk_off = False
    vol_mult = 3.0
    stop_pct = 0.04
    target_pct = 0.10

    hot_vol_mult = 2.0           # coin, o kterém se mluví na internetu, stačí menší výbuch objemu
    # Nákupy (long) jen když je laboratoř doporučí: v laboratoři prodělávaly všechny varianty
    # (8. 11.: test 65 obch., PF 0.24) a naživo 6 z 6 nákupů skončilo ztrátou. Shorty zůstávají.
    # Laboratoř si longy dál zkouší, takže když začnou vydělávat, zapnou se samy.
    long_needs_lab = True
    # Objem tisíckrát větší než průměr = mrtvý trh (průměr je skoro nula, stačí jeden obchod).
    # Takový "výbuch" nic neznamená: naživo 4 z 4 takových shortů skončily ztrátou (14. 11.).
    max_vol_mult = 1000.0

    def _vol_ratio_ok(self, r) -> bool:
        return r["volume"] <= self.max_vol_mult * r["vol_avg"]

    def universe(self, ctx):
        memes = ctx.get("crypto_memes") or ["DOGE/USD", "SHIB/USD", "PEPE/USD"]
        radar = ctx.get("radar")
        if radar:                                         # nejdřív ty, co jsou zrovna v trendu
            memes = sorted(memes, key=lambda s: -radar.score(s))
        return memes

    def prepare(self, df):
        df = df.copy()
        df["vol_avg"] = df["volume"].rolling(288, min_periods=100).mean().shift(1)
        df["hh2h"] = df["high"].rolling(24).max().shift(1)
        df["rsi"] = rsi(df["close"], 14)
        return df

    def entry(self, df, i, ctx):
        if self.long_needs_lab and self.lab_warn:
            return None
        r = df.iloc[i]
        if pd.isna(r["vol_avg"]) or r["vol_avg"] <= 0 or pd.isna(r["hh2h"]):
            return None
        hype = ctx["radar"].score(ctx.get("symbol", "")) if ctx.get("radar") else 0.0
        mult = self.hot_vol_mult if hype >= 3 else self.vol_mult
        if r["volume"] > mult * r["vol_avg"] and self._vol_ratio_ok(r) and r["close"] > r["hh2h"] \
                and r["close"] > r["open"] and r["rsi"] < 85:
            why = f"objem {r['volume']/r['vol_avg']:.1f}x průměru, nové 2h maximum"
            if hype >= 3:
                why += f", v trendu na internetu (hype {hype:.1f})"
            return Entry(stop=r["close"] * (1 - self.stop_pct), target=r["close"] * (1 + self.target_pct),
                         trail_pct=self.stop_pct, max_hold_min=240, reason=why)
        return None

    can_short = True

    def short_entry(self, df, i, ctx):
        """Zrcadlo: výplach - obří objem, nové 2h minimum, červená svíčka -> short (simulace)."""
        r = df.iloc[i]
        if pd.isna(r["vol_avg"]) or r["vol_avg"] <= 0:
            return None
        ll2h = df["low"].rolling(24).min().shift(1).iloc[i]
        if pd.isna(ll2h):
            return None
        if r["volume"] > self.vol_mult * r["vol_avg"] and self._vol_ratio_ok(r) and r["close"] < ll2h and r["close"] < r["open"] and r["rsi"] > 15:
            return Entry(stop=r["close"] * (1 + self.stop_pct), target=r["close"] * (1 - self.target_pct),
                         trail_pct=self.stop_pct, max_hold_min=240,
                         reason=f"výplach: objem {r['volume']/r['vol_avg']:.1f}x průměru, nové 2h minimum")
        return None


class WaveAgent(BarAgent):
    """VLNA - swing trading na 3-7 dní, krypto i meme coiny, 1h svíčky.
    Naskočí na vlnu, když je coin v trendu na internetu (nebo prorazí 3denní maximum)
    a cena je v rostoucím trendu, ale ještě není přehřátá. Stop 3x ATR (6-15 %),
    trailing stop, nejdéle 7 dní, prodá i při otočení trendu."""
    name = "Vlna"
    asset_class = "crypto"
    crypto = True
    minutes = 60
    lookback_bars = 300
    risk_per_trade = 0.015
    max_position_frac = 0.30
    max_positions = 3
    max_same_side = 2            # 5. 11. ji 3 longy naráz (AVAX, ADA, ETH) shodil jeden propad krypta
    trades_in_risk_off = False
    min_hold_hours = 24          # otočení trendu řeší až po prvním dni, ať ji nevyhodí šum
    atr_mult = 3.0
    long_trend_filter = True     # 18. 11.: všech 25 longových signálů (7 skutečných + 18 stínových) v listopadu
                                 # prodělalo (průměr -5 až -7 %) - šlo o krátké odrazy v klesajícím trhu.
                                 # Long proto jen když je coin i v delším trendu (nad EMA 200 = cca 8 dní).

    def universe(self, ctx):
        syms = list(dict.fromkeys((ctx.get("crypto_majors") or []) + (ctx.get("crypto_memes") or [])))
        if not syms:
            syms = ["BTC/USD", "ETH/USD", "SOL/USD", "DOGE/USD"]
        radar = ctx.get("radar")
        return sorted(syms, key=lambda s: -radar.score(s)) if radar else syms

    def prepare(self, df):
        df = df.copy()
        df["ema20"], df["ema50"] = ema(df["close"], 20), ema(df["close"], 50)
        df["ema200"] = ema(df["close"], 200)
        df["atr"] = atr(df, 14)
        df["ret24"] = df["close"] / df["close"].shift(24) - 1
        df["hh72"] = df["high"].rolling(72).max().shift(1)
        df["rsi"] = rsi(df["close"], 14)
        return df

    def entry(self, df, i, ctx):
        if i < 80:
            return None
        r = df.iloc[i]
        hype = ctx["radar"].score(ctx.get("symbol", "")) if ctx.get("radar") else 0.0
        uptrend = r["close"] > r["ema50"] and r["ema20"] > r["ema50"]
        if self.long_trend_filter and i >= 200 and not r["close"] > r["ema200"]:
            uptrend = False                                      # jen odraz v sestupném trhu
        not_hot = 0.02 <= r["ret24"] <= 0.40 and r["rsi"] < 78      # roste, ale není to kolmice
        breakout = r["close"] > r["hh72"]
        if not (uptrend and not_hot and (hype >= 3 or breakout)):
            return None
        stop_pct = min(0.15, max(0.06, self.atr_mult * r["atr"] / r["close"]))
        why = f"hype {hype:.1f}" if hype >= 3 else "průraz 3denního maxima"
        return Entry(stop=r["close"] * (1 - stop_pct), trail_pct=stop_pct, max_hold_min=7 * 24 * 60,
                     reason=f"vlna: {why}, +{r['ret24']*100:.0f} % za 24 h")

    def exit_signal(self, df, i, lot):
        from datetime import datetime
        held_h = (df.index[i].to_pydatetime() - datetime.fromisoformat(lot.opened)).total_seconds() / 3600
        r = df.iloc[i]
        if held_h >= self.min_hold_hours and r["ema20"] < r["ema50"] and r["close"] < r["ema50"]:
            return "vlna opadla (trend se otočil)"
        return None

    can_short = True

    def short_entry(self, df, i, ctx):
        """Zrcadlo: sestupná vlna - pod EMA 50, EMA20 pod EMA50, propad pod 3denní minimum, ještě ne vyprodané."""
        if i < 80:
            return None
        r = df.iloc[i]
        ll72 = df["low"].rolling(72).min().shift(1).iloc[i]
        downtrend = r["close"] < r["ema50"] and r["ema20"] < r["ema50"]
        not_sold_out = -0.40 <= r["ret24"] <= -0.02 and r["rsi"] > 22
        if not (downtrend and not_sold_out and r["close"] < ll72):
            return None
        stop_pct = min(0.15, max(0.06, self.atr_mult * r["atr"] / r["close"]))
        return Entry(stop=r["close"] * (1 + stop_pct), trail_pct=stop_pct, max_hold_min=7 * 24 * 60,
                     reason=f"sestupná vlna: propad pod 3denní minimum, {r['ret24']*100:.0f} % za 24 h")

    def short_exit_signal(self, df, i, lot):
        from datetime import datetime
        held_h = (df.index[i].to_pydatetime() - datetime.fromisoformat(lot.opened)).total_seconds() / 3600
        r = df.iloc[i]
        if held_h >= self.min_hold_hours and r["ema20"] > r["ema50"] and r["close"] > r["ema50"]:
            return "sestupná vlna skončila (trend se otočil nahoru)"
        return None


class WhisperAgent(BarAgent):
    """ŠEPTAČ - meme coiny na Alpace, které právě rozjíždí internet. 15min svíčky.
    Kupuje jen když o coinu mluví aspoň 2 různé zdroje (X přes Groka, 4chan, StockTwits, Telegram,
    CoinGecko…) a cena to potvrzuje (nad EMA 20 i 50, roste poslední hodinu, ještě není přehřátá).
    Stop 2x ATR (3-10 %), trailing, nejdéle 24 h, prodá když cena spadne pod EMA 50."""
    name = "Šeptač"
    asset_class = "meme"
    crypto = True
    minutes = 15
    lookback_bars = 200
    risk_per_trade = 0.012
    max_position_frac = 0.30
    max_positions = 3
    trades_in_risk_off = False
    min_hype = 4.0
    min_sources = 2
    atr_mult = 2.0

    def universe(self, ctx):
        memes = ctx.get("crypto_memes") or ["DOGE/USD", "SHIB/USD", "PEPE/USD"]
        radar = ctx.get("radar")
        return sorted(memes, key=lambda s: -radar.score(s)) if radar else memes

    def prepare(self, df):
        df = df.copy()
        df["ema20"], df["ema50"] = ema(df["close"], 20), ema(df["close"], 50)
        df["atr"] = atr(df, 14)
        df["rsi"] = rsi(df["close"], 14)
        df["ret1h"] = df["close"] / df["close"].shift(4) - 1
        return df

    @staticmethod
    def _sources(radar, symbol):
        try:
            base = symbol.split("/")[0].upper()
            src = (radar.hot.get(base) or {}).get("sources", [])
            return len({s.split(":")[0].split(" (")[0].split(" ")[0] for s in src})
        except Exception:
            return 0

    def entry(self, df, i, ctx):
        radar = ctx.get("radar")
        if not radar or i < 60:
            return None
        s = ctx.get("symbol", "")
        hype = radar.score(s)
        n = self._sources(radar, s)
        if hype < self.min_hype or n < self.min_sources:
            return None
        r = df.iloc[i]
        if not (r["close"] > r["ema20"] > r["ema50"] and 0.005 <= r["ret1h"] <= 0.12 and r["rsi"] < 75):
            return None
        stop_pct = min(0.10, max(0.03, self.atr_mult * r["atr"] / r["close"]))
        return Entry(stop=r["close"] * (1 - stop_pct), trail_pct=stop_pct, max_hold_min=24 * 60,
                     reason=f"šeptá se o něm: hype {hype:.1f} z {n} zdrojů, +{r['ret1h']*100:.1f} % za hodinu")

    def exit_signal(self, df, i, lot):
        r = df.iloc[i]
        if r["close"] < r["ema50"]:
            return "hype vyprchal (cena pod EMA 50)"
        return None


class BearAgent(BarAgent):
    """MEDVĚD - vydělává, když trh padá. Kupuje inverzní ETF (rostou, když index klesá):
    SQQQ (Nasdaq ×3 dolů), SPXS (S&P ×3), SOXS (čipy ×3), SDOW (Dow ×3), TZA (malé firmy ×3), SH, PSQ.
    Vstup jen když pád potvrzuje trend (cena ETF nad EMA 20 i 50, roste poslední hodinu).
    Stop 2x ATR, trailing, nejdéle 3 dny (pákové ETF dlouhým držením ztrácejí)."""
    name = "Medvěd"
    asset_class = "stock"
    crypto = False
    minutes = 15
    lookback_bars = 160
    risk_per_trade = 0.01
    max_position_frac = 0.35
    max_positions = 2
    trades_in_risk_off = True
    inverse = ["SQQQ", "SPXS", "SOXS", "SDOW", "TZA", "SH", "PSQ"]
    atr_mult = 2.0
    first_entry, last_entry = dtime(10, 0), dtime(15, 30)

    def universe(self, ctx):
        return list(self.inverse)

    def prepare(self, df):
        df = df.copy()
        df["ema20"], df["ema50"] = ema(df["close"], 20), ema(df["close"], 50)
        df["atr"] = atr(df, 14)
        df["rsi"] = rsi(df["close"], 14)
        df["ret1h"] = df["close"] / df["close"].shift(4) - 1
        return df

    def can_enter(self, ts):
        t = ts.tz_convert("America/New_York").time() if ts.tzinfo else ts.time()
        return self.first_entry <= t <= self.last_entry

    def entry(self, df, i, ctx):
        if i < 55:
            return None
        r = df.iloc[i]
        if not (r["close"] > r["ema20"] > r["ema50"] and 0.003 <= r["ret1h"] <= 0.06 and r["rsi"] < 78):
            return None
        stop_pct = min(0.08, max(0.015, self.atr_mult * r["atr"] / r["close"]))
        return Entry(stop=r["close"] * (1 - stop_pct), trail_pct=stop_pct, max_hold_min=3 * 24 * 60,
                     reason=f"trh padá: {ctx.get('symbol', '')} +{r['ret1h']*100:.1f} % za hodinu, nad EMA 20/50")

    def exit_signal(self, df, i, lot):
        r = df.iloc[i]
        if r["close"] < r["ema50"]:
            return "pád se zastavil (ETF pod EMA 50)"
        return None


class CaptainAgent(BarAgent):
    """KAPITÁN - pomalý trend na velkých kryptoměnách (podle výzkumu "time-series momentum").
    Proč: krátké obchody na Alpace sežerou poplatky (0,25 % za nákup i prodej). Studie ukazují, že
    u krypta vydrží trendy týdny až měsíce, takže stačí málo obchodů.
    Signál: tři páry průměrů (8/24, 16/48 a 32/96 dní). Koupí, když roste aspoň 2 ze 3,
    prodá až když neroste žádný (méně zbytečných obchodů). Sázka podle kolísavosti:
    klidný coin dostane víc peněz, divoký méně (tzv. volatility targeting). Nouzový stop podle
    kolísavosti 6-25 % s posouváním nahoru. Svíčky 4 h, ale rozhoduje podle denních průměrů."""
    name = "Kapitán"
    asset_class = "crypto"
    crypto = True
    minutes = 240
    BARS_PER_DAY = 6
    lookback_bars = 6 * 140            # 96denní průměr potřebuje historii
    risk_per_trade = 0.02              # při nouzovém stopu ztratí max 2 % peněženky
    max_position_frac = 0.30
    max_positions = 4
    pairs = ((8, 24), (16, 48), (32, 96))
    vol_days = 30
    stop_mult = 3.0
    top_n = 5
    preferred = ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "LINK/USD", "LTC/USD", "AVAX/USD", "DOT/USD"]

    def universe(self, ctx):
        avail = ctx.get("crypto_majors") or self.preferred
        return [s for s in self.preferred if s in avail][: self.top_n] or avail[: self.top_n]

    def prepare(self, df):
        df = df.copy()
        d = self.BARS_PER_DAY
        votes = 0
        for fast, slow in self.pairs:
            votes = votes + (ema(df["close"], fast * d) > ema(df["close"], slow * d)).astype(int)
        df["votes"] = votes
        daily = df["close"].pct_change(d)                         # denní změna (z 4h svíček)
        df["dvol"] = daily.rolling(self.vol_days * d).std()
        return df

    def _ready(self, df, i):
        return i >= self.pairs[-1][1] * self.BARS_PER_DAY and not np.isnan(df["dvol"].iloc[i])

    def stop_pct(self, dvol: float) -> float:
        # ~3 týdenní pohyby; sizing podle stopu = sázka nepřímo úměrná kolísavosti
        return float(min(0.25, max(0.06, self.stop_mult * dvol * np.sqrt(7))))

    def entry(self, df, i, ctx):
        if not self._ready(df, i):
            return None
        r = df.iloc[i]
        if r["votes"] < 2:
            return None
        sp = self.stop_pct(r["dvol"])
        return Entry(stop=r["close"] * (1 - sp), trail_pct=sp,
                     reason=f"dlouhodobý trend nahoru ({int(r['votes'])}/3 průměrů roste), "
                            f"denní kolísání {r['dvol']*100:.1f} %, stop {sp*100:.0f} %")

    def exit_signal(self, df, i, lot):
        if df["votes"].iloc[i] == 0:
            return "trend se otočil (žádný průměr neroste)"
        return None


# ====================================================================== dlouhodobí boti (od 16. 11. 2026)
class DailyAgent(BarAgent):
    """Společný základ dlouhodobých botů: denní svíčky, akcie a ETF (na Alpace bez poplatků),
    pevný podíl peněženky na pozici (nezmenšuje se podle hodinové nálady trhu) a bez paměti
    (paměť se učí z krátkých obchodů, u dlouhodobých by zakazovala náhodné věci)."""
    asset_class = "stock"
    crypto = False
    minutes = 1440
    lookback_bars = 560        # kalendářních dní historie (~380 obchodních) - rezerva na díry v datech IEX
    stale_bars = 5             # víkend + svátek: poslední denní svíčka může být 4 dny stará
    use_memory = False
    slot_frac = 0.30           # kolik peněženky dostane jedna pozice

    def size_usd(self, price, stop, mood_mult=1.0):
        w = self.wallet
        usd = min(w.equity() * self.slot_frac, w.cash * 0.97)   # rezerva na ranní skok ceny (celé akcie)
        return usd if usd >= 10.0 else 0.0

    def stopped_since(self, symbol, since: str) -> bool:
        """Vyhodil tenhle symbol stop od data `since` (ISO)? Ať bot hned nekupuje zpátky, co ho právě vyhodilo."""
        for t in reversed(self.wallet.trades):
            if t["symbol"] == symbol:
                return t["why"] in ("stop-loss", "trailing stop") and t["closed"] >= since
        return False

    @staticmethod
    def sma(s, n):
        return s.rolling(n, min_periods=n).mean()


class RotationAgent(DailyAgent):
    """KOMPAS - rotace ETF podle síly (tzv. dual momentum, známá dlouhodobá strategie).
    Jednou měsíčně seřadí koš ETF (akcie USA, technologie, vyspělý svět, rozvíjející se trhy, zlato,
    dlouhé a střední dluhopisy, nemovitosti, komodity) podle průměrného růstu za 3, 6 a 12 měsíců.
    Drží 3 nejsilnější, ale jen ty, které za tu dobu opravdu rostly. Volná místa schová do
    krátkodobých státních dluhopisů USA (BIL ~ úrok). Nouzový stop -15 %. Drží týdny až měsíce."""
    name = "Kompas"
    basket = ["VTI", "XLK", "VEA", "VWO", "GLD", "TLT", "IEF", "VNQ", "DBC"]
    safe = "BIL"
    top_n = 3
    max_positions = 4
    stop_pct = 0.15

    def __init__(self, wallet=None):
        super().__init__(wallet)
        self.targets: dict[str, float] = {}       # symbol -> podíl peněženky
        self.month = ""
        self._sym = ""

    def universe(self, ctx):
        return self.basket + [self.safe]

    @staticmethod
    def score(close) -> float | None:
        """Průměrný růst za 3, 6 a 12 měsíců podle kalendáře (data z IEX mají u menších ETF občas díry,
        počítání svíček by pak lhalo nebo symbol úplně vyřadilo)."""
        if len(close) < 100:
            return None
        last = close.index[-1]
        rets = []
        for months in (3, 6, 12):
            cut = last - pd.DateOffset(months=months)
            past = close[close.index <= cut]
            if past.empty or cut - past.index[-1] > pd.Timedelta(days=20):
                return None                        # tak stará data nemáme
            rets.append(close.iloc[-1] / past.iloc[-1] - 1)
        return float(np.mean(rets))

    def on_bars(self, bars: dict, now):
        month = pd.Timestamp(now).strftime("%Y-%m")
        if month == self.month:
            return
        scores = {s: self.score(df["close"]) for s, df in bars.items() if s in self.basket}
        scores = {s: v for s, v in scores.items() if v is not None}
        if len(scores) < 5:                        # málo dat - radši nic neměnit
            return
        best = [s for s, v in sorted(scores.items(), key=lambda kv: -kv[1]) if v > 0][: self.top_n]
        frac = 0.98 / self.top_n
        self.targets = {s: frac for s in best}
        if len(best) < self.top_n:
            self.targets[self.safe] = frac * (self.top_n - len(best))
        self.month = month
        self.scores = scores
        best_txt = ", ".join(f"{s} {scores[s]*100:+.1f} %" for s in best) or "nic neroste"
        self.news = (f"🧭 Kompas: výběr na {month}: {best_txt}"
                     + (f"; {self.targets[self.safe]*100:.0f} % do krátkých dluhopisů (BIL)" if self.safe in self.targets else "")
                     + f" (hodnoceno {len(scores)} z {len(self.basket)} ETF)")

    STATE_V = 2                # 2 = hodnocení podle kalendáře (17. 11.); starší uložený výběr se přepočítá

    def state(self):
        return {"v": self.STATE_V, "month": self.month, "targets": self.targets, "scores": getattr(self, "scores", {})}

    def restore(self, st):
        """Po restartu (nasazení nové verze) pokračuje se stejným výběrem - rotace jen jednou měsíčně."""
        if st.get("v") != self.STATE_V:
            return
        self.month, self.targets, self.scores = st.get("month", ""), st.get("targets", {}), st.get("scores", {})

    def size_usd(self, price, stop, mood_mult=1.0):
        w = self.wallet
        usd = min(w.equity() * self.targets.get(self._sym, 0.0), w.cash * 0.97)
        return usd if usd >= 10.0 else 0.0

    def entry(self, df, i, ctx):
        s = ctx.get("symbol", "")
        self._sym = s
        if s not in self.targets or (self.month and self.stopped_since(s, self.month)):
            return None                            # po stopu do další rotace nekupuje znovu
        p = df["close"].iloc[i]
        why = ("bezpečný přístav (krátké dluhopisy) - málo ETF roste" if s == self.safe else
               f"mezi {self.top_n} nejsilnějšími ETF (průměrný růst 3/6/12 měs. {getattr(self, 'scores', {}).get(s, 0)*100:+.1f} %)")
        return Entry(stop=p * (1 - self.stop_pct), reason=why)

    def exit_signal(self, df, i, lot):
        if self.month and lot.symbol not in self.targets:
            return "měsíční rotace: už není mezi nejsilnějšími"
        return None

    def topup(self, df, i, lot, now):
        """15. 12. 2026: dokoupí jen to, co burza napoprvé nevyplnila (VNQ 1 kus ze 3, DBC 8 z 10 -> 35 % peněz
        leželo ladem). Měří se podle vložených peněz, ne podle ceny - pokles ceny tedy nikdy nedokupuje."""
        if lot.symbol not in self.targets:
            return None
        w = self.wallet
        plan = lot.meta.get("plan_usd") or w.start * self.targets[lot.symbol]   # starší pozice plán uložený nemají
        missing = min(plan - lot.cost, w.cash * 0.97)
        price = float(df["close"].iloc[i])
        if missing < max(0.15 * plan, 10.0):
            return None
        if float(lot.qty).is_integer() and missing < price:      # ETF jen po celých kusech a na další kus to nestačí
            return None
        return missing, pd.Timestamp(now).strftime("%Y-%m-%d"), "burza minule vyplnila jen část nákupu"


class LeaderAgent(DailyAgent):
    """LEV - velké americké firmy v dlouhodobém trendu (momentum).
    Každý den seřadí 16 velkých firem podle růstu za posledních 6 měsíců (bez posledního měsíce,
    ten bývá šum). Kupuje jen firmy nad 200denním průměrem, kde i 50denní průměr je nad 200denním.
    Drží 5 nejlepších; prodá, když firma vypadne z první desítky nebo spadne pod 200denní průměr.
    Posuvný stop 20 % od maxima. Drží týdny až měsíce."""
    name = "Lev"
    stocks = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA",
              "JPM", "LLY", "V", "MA", "COST", "NFLX", "ORCL", "WMT"]
    top_n, keep_n = 5, 10
    max_positions = 5
    slot_frac = 0.19
    stop_pct = 0.20
    cooldown_days = 30

    def __init__(self, wallet=None):
        super().__init__(wallet)
        self.rank: dict[str, int] = {}
        self.mom: dict[str, float] = {}
        self.ready = False                         # má data o dost firmách, aby mohl řadit

    def universe(self, ctx):
        return list(self.stocks)

    def on_bars(self, bars: dict, now):
        mom, seen = {}, 0
        for s, df in bars.items():
            c = df["close"]
            if len(c) < 200:
                continue
            seen += 1
            sma50, sma200 = c.tail(50).mean(), c.tail(200).mean()
            m = c.iloc[-22] / c.iloc[-127] - 1 if len(c) >= 127 else -1
            if c.iloc[-1] > sma200 and sma50 > sma200 and m > 0:
                mom[s] = float(m)
        self.mom, self.ready = mom, seen >= len(self.stocks) // 2
        self.rank = {s: k for k, (s, _) in enumerate(sorted(mom.items(), key=lambda kv: -kv[1]), 1)}

    def entry(self, df, i, ctx):
        s = ctx.get("symbol", "")
        k = self.rank.get(s)
        if not self.ready or not k or k > self.top_n:
            return None
        since = (pd.Timestamp(df.index[i]) - pd.Timedelta(days=self.cooldown_days)).isoformat()
        if self.stopped_since(s, since):
            return None                            # po posuvném stopu měsíc pauza (momentum se otáčí pomalu)
        p = df["close"].iloc[i]
        return Entry(stop=p * (1 - self.stop_pct), trail_pct=self.stop_pct,
                     reason=f"{k}. nejsilnější velká firma (6 měs. {self.mom[s]*100:+.0f} %), nad 200denním průměrem")

    def exit_signal(self, df, i, lot):
        if not self.ready:
            return None                            # chybí data o ostatních - nerozhodovat
        k = self.rank.get(lot.symbol)
        if not k:
            return "trend zlomen (pod 200denním průměrem nebo 6 měsíců bez růstu)"
        if k > self.keep_n:
            return f"vypadl z první desítky ({k}. místo)"
        return None


class LeaderBroadAgent(LeaderAgent):
    """LEV (poctivý test) - stejná pravidla jako Lev, ale vybírá z 50 největších firem USA podle stavu
    na KONCI ROKU 2021 (včetně těch, kterým se pak nedařilo: Intel, PayPal, Disney, Nike, Pfizer...).
    Lev s dnešními hvězdami v testu "ví", kdo bude za 5 let velký - tohle zkreslení odstraňuje.
    Jen pro dlouhodobý test, živě neobchoduje."""
    name = "Lev-50"
    stocks = ["AAPL", "MSFT", "GOOGL", "AMZN", "TSLA", "META", "NVDA", "UNH", "JNJ", "JPM",
              "V", "PG", "HD", "MA", "BAC", "DIS", "PFE", "XOM", "ADBE", "CSCO",
              "NFLX", "KO", "PEP", "TMO", "ABT", "AVGO", "CMCSA", "CRM", "COST", "INTC",
              "VZ", "WMT", "MRK", "ABBV", "ACN", "NKE", "LLY", "T", "DHR", "MCD",
              "QCOM", "TXN", "WFC", "PYPL", "NEE", "LIN", "ORCL", "UPS", "INTU", "AMD"]


class CopycatAgent(DailyAgent):
    """KOPÍRÁK - kopíruje portfolio známého investora podle jeho čtvrtletního hlášení 13F (SEC).
    V den, kdy hlášení vyjde (až ~45 dní po konci čtvrtletí), přestaví peněženku na jeho top N
    akcií ve stejném poměru (žádná nad 25 %). Co investor prodal, prodá; mezi hlášeními nic nemění.
    Nouzový stop -35 % (investoři jako Buffett drží i přes velké propady).
    Nápad z balíku trader-skill (/trader-copycat). JEN PRO DLOUHODOBÝ TEST - živě neobchoduje,
    dokud neprojde pravidlem 7."""
    name = "Kopírák"
    cik = "1067983"
    investor = "Buffett (Berkshire Hathaway)"
    top_n = 10
    cap = 0.25
    max_positions = 10
    stop_pct = 0.35
    gated = True                     # v dlouhodobém testu vypíše verdikt pravidla 7

    def __init__(self, wallet=None, hist=None):
        super().__init__(wallet)
        self.hist = hist or []           # [{filed, period, positions}] od nejstaršího (copycat.history)
        self.targets: dict[str, float] = {}
        self.filed = ""
        self._sym = ""

    def universe(self, ctx):
        from ..copycat import weights
        return sorted({s for h in self.hist for s in weights(h["positions"], self.top_n, self.cap)})

    def on_bars(self, bars: dict, now):
        from ..copycat import weights
        day = pd.Timestamp(now).strftime("%Y-%m-%d")
        known = [h for h in self.hist if h["filed"] < day]        # jen hlášení zveřejněná PŘED dneškem
        if not known or known[-1]["filed"] == self.filed:
            return
        h = known[-1]
        self.filed = h["filed"]
        self.targets = {s: v * 0.98 for s, v in weights(h["positions"], self.top_n, self.cap).items()}
        top = ", ".join(f"{s} {v*100:.0f} %" for s, v in sorted(self.targets.items(), key=lambda kv: -kv[1])[:5])
        self.news = f"📋 {self.name}: nové hlášení 13F ({h['period']}, vyšlo {h['filed']}): {top}"

    def size_usd(self, price, stop, mood_mult=1.0):
        w = self.wallet
        usd = min(w.equity() * self.targets.get(self._sym, 0.0), w.cash * 0.97)
        return usd if usd >= 10.0 else 0.0

    def entry(self, df, i, ctx):
        s = ctx.get("symbol", "")
        self._sym = s
        if s not in self.targets or (self.filed and self.stopped_since(s, self.filed)):
            return None
        p = df["close"].iloc[i]
        return Entry(stop=p * (1 - self.stop_pct),
                     reason=f"{self.investor} má {s} v top {self.top_n} (cíl {self.targets[s]*100:.0f} %, 13F z {self.filed})")

    def exit_signal(self, df, i, lot):
        if self.filed and lot.symbol not in self.targets:
            return f"{self.investor} už ji nemá v top {self.top_n} (13F z {self.filed})"
        return None


class CopycatAckmanAgent(CopycatAgent):
    name = "Kopírák-Ackman"
    cik = "1336528"
    investor = "Ackman (Pershing Square)"


class CopycatAkreAgent(CopycatAgent):
    name = "Kopírák-Akre"
    cik = "1112520"
    investor = "Akre Capital"


class TortoiseAgent(DailyAgent):
    """ŽELVA - pomalý trend na bitcoinu a etheru (rozhoduje jednou týdně).
    Každou neděli po zavření dne se podívá: je cena nad průměrem posledních 20 týdnů (140 dní)
    a ten průměr roste? Pak coin drží, jinak je v hotovosti. Obchoduje se v pondělí ráno.
    Žádné předpovídání - jen "drž, když roste, uteč, když padá". Málo obchodů = málo poplatků.
    Nouzový stop -30 % (krypto je divoké). Zatím jen v dlouhodobém testu; živě až když projde."""
    name = "Želva"
    asset_class = "crypto"
    crypto = True
    coins = ["BTC/USD", "ETH/USD"]
    max_positions = 2
    slot_frac = 0.48
    sma_days = 140
    stop_pct = 0.30

    def universe(self, ctx):
        return list(self.coins)

    def prepare(self, df):
        df = df.copy()
        df["sma"] = self.sma(df["close"], self.sma_days)
        df["sma_up"] = df["sma"] > df["sma"].shift(7)
        return df

    @staticmethod
    def decision_day(ts) -> bool:
        return pd.Timestamp(ts).weekday() == 6         # nedělní svíčka -> obchod v pondělí ráno

    def trend_up(self, r) -> bool:
        return not np.isnan(r["sma"]) and r["close"] > r["sma"] and bool(r["sma_up"])

    def entry(self, df, i, ctx):
        r = df.iloc[i]
        if not self.decision_day(df.index[i]) or not self.trend_up(r):
            return None
        return Entry(stop=r["close"] * (1 - self.stop_pct),
                     reason=f"týdenní trend nahoru (nad 20týdenním průměrem {r['sma']:.0f}, průměr roste)")

    def exit_signal(self, df, i, lot):
        r = df.iloc[i]
        if self.decision_day(df.index[i]) and not self.trend_up(r):
            return "týdenní trend skončil (pod 20týdenním průměrem nebo průměr klesá)"
        return None


class DipAgent(DailyAgent):
    """SOKOL - nákup krátkých poklesů indexů v dlouhodobém růstu (známá strategie "RSI 2").
    Hlídá S&P 500 (IVV), Nasdaq 100 (QQQM), Dow Jones (DIA) a malé firmy (IWM).
    Koupí, když je index nad 200denním průměrem (dlouhodobě roste), ale 2denní RSI spadne pod 10
    (pár dní prudkého prodávání). Prodá po odrazu nad 5denní průměr, nejpozději za 2 týdny.
    Nouzový stop -10 %. Hodně malých výher, občas větší ztráta."""
    name = "Sokol"
    indexes = ["IVV", "QQQM", "DIA", "IWM"]
    max_positions = 2
    slot_frac = 0.66          # 29. 11. 2026: z 0.48 - většina peněz do prvního poklesu (druhý dostane zbytek)
    rsi_max = 10
    stop_pct = 0.10

    def universe(self, ctx):
        return list(self.indexes)

    def prepare(self, df):
        df = df.copy()
        df["sma200"], df["sma5"] = self.sma(df["close"], 200), self.sma(df["close"], 5)
        df["rsi2"] = rsi(df["close"], 2)
        return df

    def entry(self, df, i, ctx):
        r = df.iloc[i]
        if np.isnan(r["sma200"]) or not (r["close"] > r["sma200"] and r["rsi2"] < self.rsi_max):
            return None
        return Entry(stop=r["close"] * (1 - self.stop_pct), max_hold_min=14 * 24 * 60,
                     reason=f"pokles v růstovém trendu (RSI 2 = {r['rsi2']:.0f}, nad 200denním průměrem)")

    def exit_signal(self, df, i, lot):
        r = df.iloc[i]
        if not np.isnan(r["sma5"]) and r["close"] > r["sma5"]:
            return "odraz hotový (nad 5denním průměrem)"
        return None


class SaverAgent(DailyAgent):
    """SPOŘIČ - pravidelné investování, srovnání pro ostatní boty.
    Každý týden přikoupí za $200 index S&P 500 (VOO) a za $200 bitcoin (přes ETF IBIT - akcie,
    takže bez poplatků za krypto), až má v každém ~$490. Nic nechytá, nic neprodává. Od 29. 11. 2026
    (Jakub chtěl, aby boti investovali většinu peněz) je plně zainvestovaný za ~3 týdny, pak jen drží.
    Ukazuje, jestli ostatní boti porazí obyčejné spoření."""
    name = "Spořič"
    plan = ["VOO", "IBIT"]
    weekly_usd = 200.0
    cap_usd = 490.0            # max vloženo do jednoho symbolu
    max_positions = 2

    def universe(self, ctx):
        return list(self.plan)

    @staticmethod
    def week(now) -> str:
        return pd.Timestamp(now).strftime("%G-%V")

    def size_usd(self, price, stop, mood_mult=1.0):
        usd = min(self.weekly_usd, self.wallet.cash * 0.98)
        return usd if usd >= 10.0 else 0.0

    def entry(self, df, i, ctx):
        return Entry(stop=df["close"].iloc[i] * 0.01, reason="pravidelné spoření: první týdenní nákup")

    def topup(self, df, i, lot, now):
        """Vrátí (dolary, klíč týdne, důvod), když je čas přikoupit, jinak None."""
        wk = self.week(now)
        last = lot.meta.get("topup_key") or self.week(lot.opened)
        if wk == last or lot.cost >= self.cap_usd - 10:
            return None
        usd = min(self.size_usd(0, 0), self.cap_usd - lot.cost)     # nepřestřelit strop na symbol
        usd = usd if usd >= 10.0 else 0.0
        return (usd, wk, f"pravidelné spoření (týden {wk})") if usd else None


class PortfolioAgent(DailyAgent):
    """PORTFOLIO - společné portfolio s hlídáním rizika (na přání Jakuba 29. 11. 2026).
    Cíl: vydělat podobně jako trh, ale s menšími propady. Tři části, každý týden přepočet:
      * jádro 50 % - celý americký trh (ITOT), jen když je nad 200denním průměrem, jinak krátké dluhopisy (SHV)
      * rotace 30 % - 3 nejsilnější ETF z koše jako u Kompasu (3 × 10 %, jen když opravdu rostou)
      * pojistka 20 % - zlato (IAU) a střední dluhopisy (VGIT) po 10 %, každé jen ve vlastním růstovém trendu
    Brzda: když trh divoce kolísá (roční kolísavost ITOT za 60 dní nad 16 %), akciové části se úměrně zmenší
    (nejvýš na polovinu) a rozdíl jde do SHV. Dorovnává jen při odchylce přes 4 body - málo obchodů.
    ETF jsou rovnocenná Kompasovým, ale jiné značky (na společném účtu nesmí dva boti držet stejný symbol).
    Obchodovat smí až po projití dlouhodobého testu (pravidlo 7) - do té doby jen v testu.

    Od 30. 11. 2026 (na přání Jakuba): kapitál $50 000 a 35 % jde do VÝBĚRU VELKÝCH FIREM podle průzkumu
    (`research_picks`, stejným dílem; zbylých 65 % má pravidla výše ve stejném poměru). Výběr udělal Claude podle
    čísel firem k 30. 11. 2026 - na historii se poctivě otestovat nedá (dnes víme, kdo je velký), proto v dlouhodobém
    testu tuhle část nahrazuje celý trh. Brzda a nouzový stop -30 % platí i pro vybrané firmy."""
    name = "Portfolio"
    capital = 50000.0
    w_research = 0.35
    may_share = True               # smí koupit i akcii, kterou drží jiný bot (např. Lev MSFT) - oba jen nakupují
    # výběr 30. 11. 2026 (data FMP): kvalitní velké firmy z různých odvětví, rozumné ocenění, rostoucí zisky
    research_picks = {
        "MSFT": "Microsoft - čistá marže 41 %, zisk na akcii +31 %, cloud a AI; P/E ~26",
        "GOOG": "Alphabet - P/E ~14, výnos z kapitálu 43 %, vyhledávání + cloud; po výprodeji AI −33 % od maxima",
        "NVDA": "Nvidia - tržby +65 %, marže 62 %, P/E ~16; nejvíc kolísá (−38 % od maxima)",
        "META": "Meta - tržby +22 %, P/E ~21; velké investice do AI",
        "AMZN": "Amazon - zisk na akcii +29 %, cloud AWS; teď hodně investuje (volné peníze záporné)",
        "V": "Visa - čistá marže 51 %, výnos z kapitálu 65 %, platby po celém světě",
        "JPM": "JPMorgan - největší banka USA, P/E ~13,5, dividenda ~2 %",
        "XOM": "Exxon - energie, nejvyšší volné peníze (6,6 %), skoro bez dluhu; dividenda ~2,6 %",
        "JNJ": "Johnson & Johnson - zdravotnictví, obranná firma, dividenda ~1,9 %",
    }
    # Od 1. 12. 2026 (Jakub: "ať je to jak ETF, fakt akcie těch největších firem na světě"): portfolio drží
    # 15 největších firem světa obchodovatelných v USA, váhy podle tržní hodnoty jako indexový fond (S&P 500 apod.).
    # Tržní hodnota k 1. 12. 2026 v mld. $ (FMP, chybějící z companiesmarketcap.com); dál se váhy hýbou s cenou
    # (hodnota = hodnota k 1. 12. × dnešní cena / cena 1. 12.), takže portfolio jen drží jako ETF a skoro neobchoduje.
    # Bez trendu, brzdy i stop-lossu (ETF taky neprodává při poklesu). Pravidla níž (ITOT, rotace, pojistka) se
    # použijí jen když je `giants` prázdné - tak běží dlouhodobý test (dnešní největší firmy zpětně = pohled do budoucnosti).
    giants = {
        "AAPL": 5100, "NVDA": 3770, "GOOGL": 3653, "MSFT": 3529, "AMZN": 2839, "TSM": 1959, "TSLA": 1677,
        "META": 1656, "AVGO": 1607, "LLY": 1257, "BRK.B": 1223, "WMT": 1014, "JPM": 860, "V": 793, "AMD": 761,
    }
    giants_ref = "2026-12-01"
    # 7. 12. 2026 (Jakub): k gigantům bitcoin, pevně 10 % portfolia přes bitcoinové ETF IBIT (bez krypto poplatků,
    # obchoduje se jako akcie). Giganti dostanou zbytek ve stejném poměru. Jen v režimu gigantů (ne v dlouhodobém testu).
    btc, w_btc = "IBIT", 0.10
    core, safe = "ITOT", "SHV"
    # stejné druhy jako Kompas (VTI, XLK, VEA, VWO, GLD, TLT, IEF, VNQ, DBC), jen jiní správci
    basket = ["ITOT", "VGT", "IEFA", "IEMG", "IAU", "VGLT", "VGIT", "XLRE", "PDBC"]
    shield = ["IAU", "VGIT"]
    w_core, w_rot, w_shield = 0.50, 0.30, 0.20
    rot_n = 3
    risky = {"ITOT", "VGT", "IEFA", "IEMG", "XLRE", "PDBC"}
    vol_target, min_scale = 0.16, 0.5
    band = 0.04
    invest = 0.98                  # 2 % hotovost na skluz a celé akcie
    max_positions = 20             # 1. 12.: plán má až ~14 symbolů (9 firem + ETF); se stropem 10 by 4 nikdy nekoupil
    stop_pct = 0.30               # jen nouzová pojistka; riziko hlídá trend a brzda
    family = "portfolio"
    gated = True                   # živě až po projití dlouhodobého testu (pravidlo 7)

    def __init__(self, wallet=None):
        if wallet is None:
            from ..wallet import Wallet
            c = self.capital
            wallet = Wallet(self.name, self.asset_class, cash=c, start=c, day_start_equity=c, peak_equity=c)
        super().__init__(wallet)
        self.research_picks = dict(type(self).research_picks)   # dlouhodobý test ji vypne (= {})
        self.giants = dict(type(self).giants)                   # dlouhodobý test vypne (= {}) -> původní pravidla
        self.targets: dict[str, float] = {}
        self.week, self.month = "", ""
        self.picks: list[str] = []
        self.scale = 1.0
        self._sym = ""

    @property
    def mode(self) -> str:
        return "giganti" if self.giants else "pravidla"

    def universe(self, ctx):
        if self.giants:
            return list(self.giants) + ([self.btc] if self.w_btc > 0 else [])
        return list(dict.fromkeys([self.core] + self.basket + self.shield + [self.safe] + list(self.research_picks)))

    def giant_weights(self, bars: dict) -> dict[str, float]:
        """Váhy jako indexový fond: tržní hodnota k 1. 12. posunutá o pohyb ceny od té doby."""
        ref = pd.Timestamp(self.giants_ref, tz="UTC")
        cap = {}
        for s, mc in self.giants.items():
            df = bars.get(s)
            if df is None or not len(df):
                continue
            c = df["close"]
            before = c[c.index <= ref + pd.Timedelta(days=1)]
            p0 = float(before.iloc[-1]) if len(before) else float(c.iloc[0])
            cap[s] = mc * float(c.iloc[-1]) / p0 if p0 > 0 else mc
        tot = sum(cap.values())
        if tot <= 0:
            return {}
        k = self.invest * (1 - self.w_btc)
        out = {s: round(v / tot * k, 4) for s, v in cap.items()}
        if self.w_btc > 0 and self.btc in bars and len(bars[self.btc]):
            out[self.btc] = round(self.invest * self.w_btc, 4)
        return out

    @staticmethod
    def above_sma(close, n=200) -> bool | None:
        if len(close) < n:
            return None
        return bool(close.iloc[-1] > close.tail(n).mean())

    @staticmethod
    def vol(close, n=60) -> float | None:
        r = close.pct_change().dropna().tail(n)
        return float(r.std() * np.sqrt(252)) if len(r) >= n // 2 else None

    def compute(self, bars: dict, now) -> dict[str, float]:
        """Cílové podíly peněženky pro všechny symboly (součet = invest)."""
        t: dict[str, float] = {}
        add = lambda s, w: t.__setitem__(s, t.get(s, 0.0) + w)
        close = {s: df["close"] for s, df in bars.items() if df is not None and len(df)}
        month = pd.Timestamp(now).strftime("%Y-%m")
        if month != self.month:                          # rotace jako Kompas: jednou měsíčně
            scores = {s: RotationAgent.score(close[s]) for s in self.basket if s in close}
            scores = {s: v for s, v in scores.items() if v is not None}
            if len(scores) >= 5:
                self.picks = [s for s, v in sorted(scores.items(), key=lambda kv: -kv[1]) if v > 0][: self.rot_n]
                self.month = month
        core_up = self.above_sma(close[self.core]) if self.core in close else None
        add(self.core if core_up else self.safe, self.w_core)
        for s in self.picks:
            add(s, self.w_rot / self.rot_n)
        add(self.safe, self.w_rot / self.rot_n * (self.rot_n - len(self.picks)))
        for s in self.shield:
            up = self.above_sma(close[s]) if s in close else None
            add(s if up else self.safe, self.w_shield / len(self.shield))
        picks = [s for s in self.research_picks if s in close]
        if picks:                                        # výběr firem: 35 %, pravidla výše dostanou zbylých 65 %
            t = {s: w * (1 - self.w_research) for s, w in t.items()}
            for s in picks:
                add(s, self.w_research / len(picks))
        v = self.vol(close[self.core]) if self.core in close else None
        self.scale = 1.0 if not v else float(min(1.0, max(self.min_scale, self.vol_target / v)))
        if self.scale < 1.0:
            for s in [s for s in t if s in self.risky or s in self.research_picks]:
                cut = t[s] * (1 - self.scale)
                t[s] -= cut
                add(self.safe, cut)
        return {s: round(w * self.invest, 4) for s, w in t.items() if w > 1e-9}

    def on_bars(self, bars: dict, now):
        week = pd.Timestamp(now).strftime("%G-%V")
        if week == self.week:
            return
        if self.giants:
            if sum(1 for s in self.giants if s in bars and len(bars[s])) < len(self.giants) * 2 // 3:
                return                                   # málo dat - radši nic neměnit
            old = self.targets
            self.targets = self.giant_weights(bars)
            self.week = week
            if {s: round(w, 2) for s, w in old.items()} != {s: round(w, 2) for s, w in self.targets.items()}:
                parts = ", ".join(f"{s} {w*100:.1f} %" for s, w in sorted(self.targets.items(), key=lambda kv: -kv[1]))
                self.news = f"💼 Portfolio (15 největších firem světa podle tržní hodnoty + bitcoin) {week}: {parts}"
            return
        if self.core not in bars or len(bars[self.core]) < 200:
            return
        old = self.targets
        self.targets = self.compute(bars, now)
        self.week = week
        if {s: round(w, 2) for s, w in old.items()} != {s: round(w, 2) for s, w in self.targets.items()}:
            parts = ", ".join(f"{s} {w*100:.0f} %" for s, w in sorted(self.targets.items(), key=lambda kv: -kv[1]))
            self.news = f"💼 Portfolio na týden {week}: {parts}" + (
                f" · brzda: trh kolísá, akcie jen na {self.scale*100:.0f} %" if self.scale < 1 else "")

    def state(self):
        return {"week": self.week, "month": self.month, "targets": self.targets, "picks": self.picks, "scale": self.scale,
                "mode": self.mode, "btc": self.w_btc if self.giants else 0}

    def restore(self, st):
        if st.get("mode", "pravidla") != self.mode:
            return                                       # změna režimu (1. 12.: na giganty) -> přepočítat hned
        if self.giants and st.get("btc", 0) != self.w_btc:
            return                                       # 7. 12.: přibyl bitcoin -> přepočítat hned, ne až příští týden
        self.week, self.month = st.get("week", ""), st.get("month", "")
        self.targets, self.picks, self.scale = st.get("targets", {}), st.get("picks", []), st.get("scale", 1.0)

    def weight(self, symbol, price) -> float:
        w, lot = self.wallet, self.wallet.lots.get(symbol)
        eq = w.equity()
        return lot.qty * price / eq if lot and eq > 0 else 0.0

    def size_usd(self, price, stop, mood_mult=1.0):
        w = self.wallet
        usd = min(w.equity() * self.targets.get(self._sym, 0.0), w.cash * 0.97)
        return usd if usd >= 10.0 else 0.0

    def entry(self, df, i, ctx):
        s = ctx.get("symbol", "")
        self._sym = s
        if self.targets.get(s, 0.0) <= 0:
            return None
        if self.giants and s == self.btc:
            return Entry(stop=df["close"].iloc[i] * 0.05,
                         reason=f"bitcoin přes ETF IBIT, pevně {self.w_btc*100:.0f} % portfolia (cíl {self.targets[s]*100:.1f} %)")
        if self.giants:                                  # jako ETF: bez stop-lossu (stop jen formálně, -95 %)
            return Entry(stop=df["close"].iloc[i] * 0.05,
                         reason=f"jedna z 15 největších firem světa, váha podle tržní hodnoty (cíl {self.targets[s]*100:.1f} %)")
        why = {self.core: "jádro: celý americký trh v růstovém trendu",
               self.safe: "bezpečná část: krátké státní dluhopisy (úrok, skoro bez kolísání)"}.get(s)
        if not why and s in self.research_picks:
            why = "výběr velkých firem: " + self.research_picks[s].split(" - ", 1)[-1][:80]
        if not why:
            why = ("rotace: mezi 3 nejsilnějšími ETF" if s in self.picks else "pojistka: zlato/dluhopisy v růstovém trendu")
        return Entry(stop=df["close"].iloc[i] * (1 - self.stop_pct), reason=f"{why} (cíl {self.targets[s]*100:.0f} %)")

    def exit_signal(self, df, i, lot):
        if self.week and self.targets.get(lot.symbol, 0.0) <= 0:
            return "přestavba portfolia: už v něm nemá místo"
        return None

    def _key(self) -> str:
        """Značka "tento týden už dorovnáno". V režimu gigantů jiná než v režimu pravidel: 3. 12. 2026 MSFT
        zůstal na 3 % místo cíle 11 %, protože ho 1. 12. dorovnala ještě stará pravidla a značka týdne 2026-49
        zablokovala dorovnání podle gigantů až do dalšího týdne."""
        return f"G{self.week}" if self.giants else self.week

    def topup(self, df, i, lot, now):
        """Dokoupit, když je pozice o víc než `band` pod cílem (jednou za týdenní přepočet).
        Od 1. 12. 2026 i když má méně než polovinu cíle - u malých podílů (firma ~2,4 %) by se jinak
        nedokončený nákup (30. 11. MSFT: vyplnil se 1 kus místo ~2) nikdy nedorovnal."""
        if not self.week or lot.meta.get("topup_key") == self._key():
            return None
        price = float(df["close"].iloc[i])
        target = self.targets.get(lot.symbol, 0.0)
        have = self.weight(lot.symbol, price)
        gap = target - have
        if gap <= self.band and have >= target * 0.5:
            return None
        usd = min(gap * self.wallet.equity(), self.wallet.cash * 0.97)
        return (usd, self._key(), f"dorovnání na cíl {self.targets[lot.symbol]*100:.0f} %") if usd >= 10 else None

    def trim(self, df, i, lot, now):
        """Prodat část, když je pozice o víc než `band` nad cílem. Vrátí (kusy, klíč týdne, důvod) nebo None."""
        if not self.week or lot.meta.get("trim_key") == self._key() or lot.symbol not in self.targets:
            return None
        price = float(df["close"].iloc[i])
        extra = self.weight(lot.symbol, price) - self.targets[lot.symbol]
        if extra <= self.band:
            return None
        qty = extra * self.wallet.equity() / price
        return (min(qty, lot.qty * 0.999), self._key(), f"zmenšení na cíl {self.targets[lot.symbol]*100:.0f} %") \
            if qty * price >= 10 else None
