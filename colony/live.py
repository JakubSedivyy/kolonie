"""Živá kolonie: smyčka, která každých 30 s projde trh, nechá boty jednat a hlídá jejich přežití."""
from __future__ import annotations
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from . import config, survival, report, riskgate, longtest as longtest_mod
from .agents.base import Executor, BarAgent
from .agents.strategies import (OrbitAgent, TrendAgent, MemeAgent, WaveAgent, WhisperAgent, BearAgent, CaptainAgent,
                                RotationAgent, LeaderAgent, DipAgent, SaverAgent, PortfolioAgent)
from .agents.degen import DegenAgent, HunterAgent
from .agents.shadow import ShadowAgent, SHADOW_CLONES
from .broker import AlpacaBroker
from .indicators import ema
from .market import AlpacaData, AlpacaAssets, DexScreener
from .notify import Telegram
from .trends import TrendRadar
from .grok import Grok
from .agents.oracle import OracleAgent
from . import dashboard
from .wallet import Wallet, utcnow, is_short
from .memory import Memory, hour_bucket
from .kronika import Kronika
from .research import Research

log = logging.getLogger("colony")
PRAGUE = ZoneInfo("Europe/Prague")
MOOD_MULT = {"risk_on": 1.0, "neutral": 0.7, "risk_off": 0.4}


class Colony:
    def __init__(self):
        os.makedirs(config.STATE_DIR, exist_ok=True)
        self.state_path = os.path.join(config.STATE_DIR, "colony.json")
        self.tg = Telegram()
        self.events: list = []                       # posledních 150 událostí pro dashboard
        _raw_send = self.tg.send

        def send(msg):
            self.events.append((utcnow().isoformat(timespec="seconds"), msg))
            del self.events[:-150]
            _raw_send(msg)
        self.tg.send = send
        self.grok = Grok()
        self.radar = TrendRadar(grok=self.grok)
        self.data = AlpacaData()
        self.broker = AlpacaBroker()
        self.assets = AlpacaAssets(self.broker.tc)
        self.dex = DexScreener()
        self.exec = Executor(self.broker, self._on_trade)
        # společná kontrola rizika pro všechny boty (páka zakázaná, max 25 % v jednom symbolu, 5 % hotovost)
        riskgate.ACTIVE = riskgate.RiskGate(lambda: self.wallets, self._on_trade)
        self.bar_agents: list[BarAgent] = [OrbitAgent(), TrendAgent(), MemeAgent(), WaveAgent(), WhisperAgent(), BearAgent(),
                                           CaptainAgent(), RotationAgent(), LeaderAgent(), DipAgent(), SaverAgent()]
        self.degen = DegenAgent(self.dex, radar=self.radar)
        self.lovec = HunterAgent(self.dex, radar=self.radar)
        self.stin = ShadowAgent(self.data)
        self.stiny = [self.stin] + [c(self.data) for c in SHADOW_CLONES]   # Stín + pokusné klony (29. 11. 2026)
        self.oracle = OracleAgent(self.grok)
        # Společné portfolio (29. 11. 2026): do kolonie až po projití dlouhodobého testu (pravidlo 7).
        # Peněženka vznikne až v den zapojení - do té doby neplatí nájem a neběží mu lhůta na zisk.
        self.portfolio = PortfolioAgent()
        self.portfolio_verdict, self._pf_checked = (None, "čeká na dlouhodobý test"), 0.0
        try:
            if os.path.exists(self.state_path) and "Portfolio" in json.load(open(self.state_path)).get("wallets", {}):
                self.bar_agents.append(self.portfolio)      # už zapojené - obnoví se v load()
        except Exception as e:
            log.warning("portfolio ze stavu: %s", e)
        try:                                            # stránka Výzkum: vlastní klient dat (běží ve vlákně)
            self.research = Research(AlpacaData())
        except Exception as e:
            log.warning("výzkum: %s", e)
            self.research = Research(None)
        self.retired = dict(config.RETIRED)          # boti, kteří mají odejít na hřbitov
        self.lab, self._lab_mtime, self._lab_checked = {}, 0.0, 0.0
        self.memory = Memory(os.path.join(config.STATE_DIR, "memory.json"))
        # zkušenosti z prvního běhu (14.-19. 10. 2026, starý server) - převezmou se jen jednou
        n = self.memory.import_once(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                 "learning", "pamet-2026-10-19.json"))
        if n:
            log.info("paměť: převzato %d zkušeností z minulého běhu", n)
        self.kronika = Kronika(os.path.join(config.STATE_DIR, "kronika.db"))
        self._kronika_hour = ""
        self._skip_told: set = set()
        self.graveyard: list[Wallet] = []          # mrtví boti, kteří už nemají agenta (např. původní Degen)
        for ag in (self.degen, self.lovec, *self.stiny):
            ag.memory = self.memory
            ag.kronika = self.kronika
        self.mood, self.mood_at = "neutral", None
        self.bench: dict = {}                      # srovnání s trhem: cena S&P 500 a BTC při startu kolonie a teď
        self.ctx = {"radar": self.radar}
        self.last_bar: dict[str, str] = {}
        self.retry_bar: dict[str, tuple] = {}         # denní bot: neprošlý nákup -> (svíčka, pokusů, kdy znovu)
        self.blacklist: dict[str, int] = {}        # sdílené: symbol -> počet stop-lossů dnes
        self.blacklist_day = ""
        self._quote_warned: set = set()
        self.last_quote: dict = {}                    # (bot, symbol) -> čas poslední ceny z guard_stops
        self.paused = False
        self.started = utcnow().isoformat()
        self.last_summary = ""
        self.eval_sent = False
        self._clock, self._clock_at = None, 0
        self.load()

    # ------------------------------------------------------------------ stav
    def _on_trade(self, msg):
        """Po každém skutečném obchodu hned uložit stav - restart uprostřed průchodu (nasazení nové verze)
        by jinak zapomněl nákup a bot by koupil podruhé."""
        self.tg.send(msg)
        try:
            self.save()
        except Exception as e:
            log.warning("save po obchodu: %s", e)

    def all_agents(self) -> list:
        return self.bar_agents + [self.degen, self.lovec, *self.stiny, self.oracle]

    @property
    def wallets(self) -> list[Wallet]:
        return [a.wallet for a in self.bar_agents] + [self.degen.wallet, self.lovec.wallet] + [a.wallet for a in self.stiny] + [self.oracle.wallet] + self.graveyard

    def save(self):
        st = {"wallets": {w.name: w.to_dict() for w in self.wallets}, "last_bar": self.last_bar,
              "orbit_traded": self.bar_agents[0].traded_today, "degen_blacklist": sorted(self.degen.blacklist),
              "lovec_blacklist": sorted(self.lovec.blacklist),
              "cooldowns": {a.name: {t: d.isoformat() for t, d in a.cooldown.items()
                                     if (utcnow() - d).total_seconds() < a.cooldown_min * 60}
                            for a in (self.degen, self.lovec)},
              "oracle": {"last_scan": self.oracle.last_scan, "evaluated": self.oracle.evaluated,
                         "estimates": self.oracle.last_estimates},
              "grok": {**self.grok.status(), "paused_until": self.grok.paused_until.isoformat()
                       if self.grok.paused_until else None},
              "paused": self.paused, "started": self.started, "last_summary": self.last_summary,
              "eval_sent": self.eval_sent, "events": self.events[-150:],
              "bench": self.bench,
              "agent_state": {a.name: a.state() for a in self.bar_agents if hasattr(a, "state")}}
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, self.state_path)

    def load(self):
        if not os.path.exists(self.state_path):
            return
        st = json.load(open(self.state_path))
        names = set()
        for a in self.all_agents():
            names.add(a.name)
            if a.name in st["wallets"]:
                a.wallet = Wallet.from_dict(st["wallets"][a.name])
        self.graveyard = [Wallet.from_dict(d) for n, d in st["wallets"].items()
                          if n not in names and d.get("status") == "DEAD"]
        self.last_bar = st.get("last_bar", {})
        self.bar_agents[0].traded_today = st.get("orbit_traded", {})
        self.degen.blacklist = set(st.get("degen_blacklist", []))
        self.lovec.blacklist = set(st.get("lovec_blacklist", []))
        for a in (self.degen, self.lovec):          # pauza po prodeji přežije restart (nasazení nové verze)
            try:
                a.cooldown = {t: datetime.fromisoformat(d) for t, d in st.get("cooldowns", {}).get(a.name, {}).items()}
            except (TypeError, ValueError):
                a.cooldown = {}
        o = st.get("oracle", {})
        self.oracle.last_scan, self.oracle.evaluated = o.get("last_scan", ""), o.get("evaluated", {})
        self.oracle.last_estimates = o.get("estimates", [])
        self.paused = st.get("paused", False)
        self.started = st.get("started", self.started)
        self.last_summary = st.get("last_summary", "")
        self.eval_sent = st.get("eval_sent", False)
        self.events = [tuple(e) for e in st.get("events", [])]
        self.bench = st.get("bench", {})
        for a in self.bar_agents:
            if hasattr(a, "restore") and a.name in st.get("agent_state", {}):
                a.restore(st["agent_state"][a.name])

    # ------------------------------------------------------------------ trh
    def market_open(self):
        if time.time() - self._clock_at > 60:
            try:
                self._clock = self.broker.clock()
                self._clock_at = time.time()
            except Exception as e:
                log.warning("clock: %s", e)
        return bool(self._clock and self._clock.is_open)

    def update_mood(self, now):
        """Společná nálada trhu pro všechny boty (spolupráce): BTC a S&P 500 v trendu?"""
        if self.mood_at and now - self.mood_at < timedelta(hours=1):
            return
        score, parts = 0, []
        try:
            btc = self.data.bars(["BTC/USD"], 60, now - timedelta(days=12), crypto=True)["BTC/USD"]
            up = btc["close"].iloc[-1] > ema(btc["close"], 50).iloc[-1]
            score += up; parts.append(f"BTC {'↑' if up else '↓'}")
            spy = self.data.bars(["SPY"], 60 * 24, now - timedelta(days=45))["SPY"]
            up = spy["close"].iloc[-1] > spy["close"].tail(20).mean()
            score += up; parts.append(f"S&P {'↑' if up else '↓'}")
        except Exception as e:
            log.warning("mood: %s", e)
            return
        try:
            self.update_bench(btc["close"].iloc[-1], spy["close"].iloc[-1])
        except Exception as e:
            log.warning("srovnání s trhem: %s", e)
        new = {2: "risk_on", 1: "neutral", 0: "risk_off"}[score]
        if new != self.mood:
            self.tg.send(f"🌡️ Nálada trhu: {self.mood} → {new} ({', '.join(parts)})")
        self.mood, self.mood_at = new, now

    def update_bench(self, btc_now: float, spy_now: float):
        """Jak by dopadlo obyčejné držení S&P 500 a bitcoinu od startu kolonie (porážejí boti trh?)."""
        if "start" not in self.bench:
            since = datetime.fromisoformat(self.started)
            first = {}
            for sym, crypto in (("SPY", False), ("BTC/USD", True)):
                df = self.data.bars([sym], 1440, since - timedelta(days=4), crypto=crypto).get(sym)
                df = df[df.index >= pd.Timestamp(since).floor("1D") - pd.Timedelta(days=1)] if df is not None else None
                if df is None or df.empty:
                    return
                first[sym] = float(df["close"].iloc[0])
            self.bench["start"] = first
        self.bench["now"] = {"SPY": float(spy_now), "BTC/USD": float(btc_now)}

    def refresh_universe(self, now):
        day = now.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        if self.ctx.get("crypto_day") != day:
            try:
                self.ctx["crypto_majors"] = self.assets.majors()
                self.ctx["crypto_memes"] = self.assets.memes()
                self.ctx["crypto_day"] = day
                log.info("krypto: %s | meme: %s", self.ctx["crypto_majors"], self.ctx["crypto_memes"])
            except Exception as e:
                log.warning("assets: %s", e)
        ny = now.astimezone(ZoneInfo("America/New_York"))
        if self.ctx.get("movers_day") != day and ny.hour == 9 and ny.minute >= 35 and self.market_open():
            movers = self.data.stock_movers()
            if movers:
                self.ctx["stock_movers"] = movers
                self.ctx["movers_day"] = day
                msg = self.orbit_watch_msg()
                if msg:
                    self.tg.send(msg)

    def orbit_watch_msg(self):
        """Ranní zpráva, co Orbit sleduje - jen když Orbit ještě žije (vyřazený ji nemá posílat)."""
        orbit = self.bar_agents[0]
        if orbit.wallet.status == "DEAD" or orbit.name in self.retired:
            return None
        return "🔭 Orbit dnes sleduje: " + ", ".join(orbit.universe(self.ctx))

    # ------------------------------------------------------------------ boti
    def _close_all(self, agent, why, now):
        prices = self.data.latest_prices(list(agent.wallet.lots), crypto=agent.crypto) if agent.wallet.lots else {}
        for s in list(agent.wallet.lots):
            self.exec.exit(agent, s, prices.get(s, agent.wallet.lots[s].entry), why, now)

    # ------------------------------------------------------------------ paměť (učení z vlastních obchodů)
    def bar_features(self, a, symbol, now) -> dict:
        hype = self.radar.score(symbol) if self.radar else 0.0
        return {"coin": symbol, "denní doba": hour_bucket(now), "nálada trhu": self.mood,
                "o coinu se mluví": "ano" if hype >= 3 else "ne"}

    def _k(self, fn, *args, **kw):
        """Kronika nesmí nikdy shodit obchodování."""
        try:
            return fn(*args, **kw)
        except Exception as e:
            log.warning("kronika: %s", e)

    def chronicle_hour(self, now):
        """Jednou za hodinu: snímek radaru, archiv obchodů a událostí, dopočet stínových obchodů."""
        hour = now.strftime("%Y-%m-%dT%H")
        if self._kronika_hour == hour:
            return
        self._kronika_hour = hour
        self._k(self.kronika.radar_snapshot, now, self.mood, self.radar.snapshot(25))
        self._k(self.kronika.trades, self.wallets)
        self._k(self.kronika.events, self.events)
        learned = 0
        for sgn in (self._k(self.kronika.due_signals, now) or []):
            ret, note = self._k(self.shadow_outcome, sgn) or (None, "chyba")
            self._k(self.kronika.resolve, sgn["id"], ret, note)
            if ret is not None:
                self.memory.record(sgn["bot"], sgn["features"], ret, sgn["t"].isoformat(), weight=0.5)
                learned += 1
        if learned:
            self.memory.save()
            log.info("kronika: %d stínových obchodů dopočítáno a zapsáno do paměti", learned)
        try:
            open(os.path.join(config.STATE_DIR, "kronika.txt"), "w").write(self.kronika.report())
        except Exception as e:
            log.warning("kronika report: %s", e)

    def shadow_outcome(self, sgn):
        """Jak by dopadl nekoupený signál."""
        meta, end = sgn["meta"], sgn["t"] + timedelta(minutes=sgn["horizon_min"])
        if meta.get("pair"):                                   # DEX coin: známe jen cenu teď (po uplynutí doby)
            p = self.dex.pair(meta["pair"])
            if not p or not float(p.get("priceUsd") or 0) or "liquidity" not in p:
                return None, "pool nenalezen / neúplná data"
            now_px = float(p.get("priceUsd") or 0)
            liq = float((p.get("liquidity") or {}).get("usd") or 0)
            if liq < meta.get("liq", 0) * 0.5:
                return -0.9, "rug pull"
            ret = now_px / sgn["price"] - 1
            lo = sgn["stop"] / sgn["price"] - 1 if sgn["stop"] else -1
            hi = sgn["target"] / sgn["price"] - 1 if sgn["target"] else 10
            return max(lo, min(hi, ret)) - self._round_trip(sgn["bot"], False), "cena po uplynutí doby"
        minutes, crypto = meta.get("minutes", 60), meta.get("crypto", True)
        bars = self.data.bars([sgn["symbol"]], minutes, sgn["t"], end, crypto=crypto).get(sgn["symbol"])
        if bars is None or bars.empty:
            return None, "chybí data"
        bars = bars[bars.index > pd.Timestamp(sgn["t"])]
        ret, note = Kronika.simulate(sgn["price"], sgn["stop"], sgn["target"], bars, short=meta.get("short", False))
        return (None if ret is None else ret - self._round_trip(sgn["bot"], meta.get("short"))), note

    def _round_trip(self, bot, short) -> float:
        """Poplatky a skluz tam i zpět podle skutečného trhu bota (stínové obchody nesmí vypadat lépe než skutečné)."""
        w = next((x for x in self.wallets if x.name == bot), None)
        asset = w.asset_class if w else "crypto"
        c = config.COSTS["short" if short and asset in ("crypto", "meme", "short") else asset]   # krypto shorty = perp burza
        return 2 * (c["fee"] + c["slip"])

    def _memory_skip(self, bot, symbol, note):
        key = (bot, symbol, utcnow().strftime("%Y-%m-%d %H"))
        if key not in self._skip_told:                 # stejnou věc hlas nejvýš jednou za hodinu
            self._skip_told.add(key)
            log.info("%s nekoupil %s - %s", bot, symbol, note)
            self.events.append((utcnow().isoformat(timespec="seconds"), f"🧠 {bot} nekoupil {symbol} - {note}"))
            del self.events[:-150]

    RETRIES = 3

    def run_bar_agent(self, a: BarAgent, now):
        w = a.wallet
        if w.status == "DEAD":
            return
        if not a.crypto and not self.market_open():
            return
        boundary = pd.Timestamp(now).floor(f"{a.minutes}min")
        key = boundary.isoformat()
        if (now - boundary.to_pydatetime()).total_seconds() < 15:
            return
        if self.last_bar.get(a.name) == key:
            r = self.retry_bar.get(a.name)            # 1. 12. 2026: neprošlý nákup denního bota zkusit znovu týž den
            if not (r and r[0] == key and r[2] and now >= r[2]):
                return
        syms = list(dict.fromkeys(a.universe(self.ctx) + list(w.lots)))
        start = now - timedelta(minutes=a.minutes * (a.lookback_bars + 5))
        if isinstance(a, OrbitAgent):
            start = now - timedelta(hours=20)        # dnešní seance včetně ranního rozpětí
        try:
            bars = self.data.bars(syms, a.minutes, start, crypto=a.crypto)
        except Exception as e:
            log.warning("%s bars: %s", a.name, e)
            return                                      # svíčka se zkusí znovu při dalším průchodu
        self.last_bar[a.name] = key
        mult = MOOD_MULT[self.mood]
        failed = False
        closed = {s: raw[raw.index + pd.Timedelta(minutes=a.minutes) <= pd.Timestamp(now)]   # jen zavřené svíčky
                  for s, raw in bars.items()}
        if hasattr(a, "on_bars"):                       # boti, kteří porovnávají symboly mezi sebou (žebříček)
            a.on_bars({s: r for s, r in closed.items() if len(r)}, now)
            if getattr(a, "news", ""):
                self.tg.send(a.news)
                a.news = ""
        # nejdřív držené pozice (prodeje uvolní hotovost pro nákupy, např. měsíční rotace)
        for s, raw in sorted(closed.items(), key=lambda kv: kv[0] not in w.lots):
            if len(raw) < 3:
                continue
            df = a.prepare(raw)
            if df is None or df.empty:
                continue
            i = len(df) - 1
            r, ts = df.iloc[i], df.index[i]
            if (pd.Timestamp(now) - ts) > pd.Timedelta(minutes=a.minutes * getattr(a, "stale_bars", 3)):
                continue                                # stará data, nejednat
            price = float(r["close"])
            w.mark({s: price}, now)
            lot = w.lots.get(s)
            if lot:
                if a.must_flatten(ts):
                    self.exec.exit(a, s, price, "konec obchodního dne", now)
                    continue
                # pojistka: guard_stops pro tenhle coin nedostal cenu (11. 11. Vlna kvůli tomu držela short TRUMP
                # 6 dní přes stop +15 % a skončila na -32 %) -> stop/časový limit zkontrolovat ze zavřené svíčky
                seen = self.last_quote.get((a.name, s))
                if seen is None or (now - seen).total_seconds() > a.minutes * 60 * max(2, getattr(a, "stale_bars", 2)):
                    hi, lo, op = float(r["high"]), float(r["low"]), float(r["open"])
                    x = a.check_exit_short(lot, hi, lo, price, op, now) if is_short(lot) \
                        else a.check_exit(lot, hi, lo, price, op, now)
                    if x:
                        log.warning("%s %s: stop podle svíčky (chybí živá cena)", a.name, s)
                        self.exec.exit(a, s, price, x[1], now)
                        continue
                why = a.short_exit_signal(df, i, lot) if is_short(lot) else a.exit_signal(df, i, lot)
                if why:
                    self.exec.exit(a, s, price, why, now)
                    continue
                cut = a.trim(df, i, lot, now) if hasattr(a, "trim") and not self.paused else None
                if cut:                                     # dorovnání portfolia: prodat část nad cílem
                    if self.exec.reduce(a, s, price, cut[0], cut[2], now) and s in w.lots:
                        w.lots[s].meta["trim_key"] = cut[1]
                elif hasattr(a, "topup") and not is_short(lot) and not self.paused and w.status == "ALIVE":
                    add = a.topup(df, i, lot, now)          # pravidelné přikupování (Spořič)
                    if add and self.exec.add(a, s, price, add[0], now, add[2]):
                        lot.meta["topup_key"] = add[1]
                    elif add:                               # 7. 12. 2026: nevyplněné dokoupení (AAPL, AMZN, MSFT
                        failed = True                       # v 14:32) dřív čekalo do zítřka -> 28 % hotovosti
                continue
            if self.paused or a.benched or w.status != "ALIVE":
                continue
            if self.mood == "risk_off" and not a.trades_in_risk_off and not config.RISK_OFF_TRADING:
                continue
            if not a.can_enter(ts):
                continue
            e = a.entry(df, i, {**self.ctx, "symbol": s})
            short = False
            if not (e and e.stop < price):
                e = None
                if a.can_short and self.mood != "risk_on":          # sázka na pokles - ne když trh jasně roste
                    e = a.short_entry(df, i, {**self.ctx, "symbol": s})
                    short = bool(e and e.stop > price)
                if not short:
                    continue
            # bot vidí signál - zapíše se do kroniky, ať ho koupí, nebo ne (u nekoupených se později dopočítá výsledek)
            feats = self.bar_features(a, s, now)
            if short:
                feats["směr"] = "short"
            sig = dict(stop=e.stop, target=e.target, horizon_min=int(e.max_hold_min or a.minutes * 48),
                       reason=e.reason, features=feats, meta={"minutes": a.minutes, "crypto": a.crypto, "short": short},
                       now=now)
            skip, usd, note = "", 0.0, ""
            if len(w.lots) >= a.max_positions:
                skip = "plno pozic"
            elif a.side_full(short):
                skip = "moc sázek stejným směrem"
            elif not a.fees_ok(price, e.stop):
                skip = "poplatky by sežraly zisk (stop moc blízko)"
            elif self.blacklist.get(s, 0) >= 2:
                skip = "dnes už 2x stop-loss"
            elif any(s in o.wallet.lots and not (getattr(a, "may_share", False) and not short and not is_short(o.wallet.lots[s]))
                     for o in self.bar_agents if o is not a):
                skip = "coin drží kolega"            # na účtu se pozice nesmí míchat (výjimka: portfolio + nákup u obou)
            else:
                ok, mem_mult, note = self.memory.judge(a.name, feats) if getattr(a, "use_memory", True) else (True, 1.0, "")
                if not ok:
                    skip = note
                    self._memory_skip(a.name, s, note)
                else:
                    risk_stop = 2 * price - e.stop if short else e.stop       # u shortu je riziko nad cenou
                    usd = a.size_usd(price, risk_stop, mult * mem_mult)
                    if not usd:
                        skip = "málo peněz"
            if skip:
                self._k(self.kronika.signal, a.name, s, price, taken=False, skip_reason=skip, **sig)
                continue
            if note:
                e.reason += f" · {note}"
            lot = self.exec.enter(a, s, price, e, usd, now, meta={"features": feats}, short=short)
            failed = failed or not lot
            self._k(self.kronika.signal, a.name, s, price, taken=bool(lot), skip_reason="" if lot else "příkaz neprošel", **sig)

        if a.minutes >= 1440:                           # denní bot jinak čeká na další den (30. 11. Portfolio: 12 z 14 nákupů)
            r = self.retry_bar.get(a.name)
            n = r[1] if r and r[0] == key else 0
            if failed and n < self.RETRIES:
                self.retry_bar[a.name] = (key, n + 1, now + timedelta(minutes=10))
                log.warning("%s: nákup neprošel, zkusím znovu za 10 min (pokus %d/%d)", a.name, n + 1, self.RETRIES)
            else:
                self.retry_bar.pop(a.name, None)

        if isinstance(a, OrbitAgent) and w.lots and a.must_flatten(pd.Timestamp(now)):
            self._close_all(a, "konec obchodního dne", now)

    def guard_stops(self, now):
        """Každých 30 s kontrola stop-lossů a cílů podle poslední ceny."""
        for a in self.bar_agents:
            try:                                         # chyba u jednoho bota nesmí vypnout stopy ostatním
                self._guard_agent(a, now)
            except Exception as e:
                log.exception("stops %s: %s", a.name, e)

    def _guard_agent(self, a, now):
        w = a.wallet
        if not w.lots or (not a.crypto and not self.market_open()):
            return
        prices = self.data.latest_prices(list(w.lots), crypto=a.crypto)
        w.mark(prices, now)
        if w.status == "DEAD":                       # mrtvý bot s neprodanou pozicí -> zkusit znovu
            for s, p in prices.items():
                self.exec.exit(a, s, p, "smrt bota", now)
            return
        missing = [s for s in w.lots if s not in prices]
        for s in missing:
            if (a.name, s) not in self._quote_warned:
                self._quote_warned.add((a.name, s))
                log.warning("%s: chybí živá cena %s - stop hlídá jen hodinová svíčka", a.name, s)
        for s, p in prices.items():
            self.last_quote[(a.name, s)] = now
            lot = w.lots.get(s)
            if not lot:
                continue
            x = a.check_exit_short(lot, p, p, p, p, now) if is_short(lot) else a.check_exit(lot, p, p, p, p, now)
            if x:
                t = self.exec.exit(a, s, p, x[1], now)
                if t and x[1] == "stop-loss":
                    self.blacklist[s] = self.blacklist.get(s, 0) + 1
                    if self.blacklist[s] == 2:
                        self.tg.send(f"🚫 {s} dnes 2x vyhodil stop-loss - kolonie ho do zítřka nebude obchodovat")

    def retire_bots(self, now):
        """Boti ze seznamu config.RETIRED prodají pozice a odejdou na hřbitov (historie zůstane)."""
        for a in self.all_agents():
            why, w = self.retired.get(a.name), a.wallet
            if not why or w.status == "DEAD":
                continue
            if isinstance(a, BarAgent):
                self._close_all(a, "vyřazení z kolonie", now)
            else:                                      # simulace (DEX): prodej za poslední známou cenu
                for s in list(w.lots):
                    w.close(s, w.real_price(s), "vyřazení z kolonie", now)
            survival.kill(w, now, why)                 # neprodané pozice dál zkouší prodat guard_stops
            st = w.stats()
            self.tg.send(f"🪦 {w.name} odchází na hřbitov: {why}. Končí s ${w.equity():.2f}, "
                         f"{st['trades']} obchodů, úspěšnost {st['win_rate']*100:.0f} %.")

    def check_survival(self, now):
        agents = self.all_agents()
        for a in agents:
            w = a.wallet
            if w.status == "DEAD":
                continue
            for typ, txt in survival.check(w, now, w.equity()):
                if typ == "DEATH":
                    if isinstance(a, BarAgent):
                        self._close_all(a, "smrt bota", now)
                    else:
                        for s in list(w.lots):
                            real = w.real_price(s)        # u shortu skutečná cena, ne zrcadlo (jinak ztráta vypadala jako zisk)
                            haircut = real * 1.05 if is_short(w.lots[s]) else real * 0.95
                            w.close(s, haircut, "smrt bota", now, apply_slippage=False)
                    survival.kill(w, now, txt)
                    s = w.stats()
                    self.tg.send(f"💀 {w.name} UMŘEL: {txt}\nŽil {(now - datetime.fromisoformat(w.born)).days} dní, "
                                 f"{s['trades']} obchodů, úspěšnost {s['win_rate']*100:.0f} %. Odpočívej v pokoji.")
                elif typ in ("INJURED", "HEALED"):
                    self.tg.send(("🤕 " if typ == "INJURED" else "💪 ") + txt)
        total = sum(w.equity() for w in self.wallets)
        start = sum(w.start for w in self.wallets)
        if not self.paused and total < start * config.COLONY_KILL_SWITCH:
            self.paused = True
            self.tg.send(f"🛑 Celá kolonie je pod {config.COLONY_KILL_SWITCH*100:.0f} % startu (${total:.0f}). "
                         f"Nové obchody zastaveny. Pošli /pokracuj pro obnovení.")

    # ------------------------------------------------------------------ příkazy a reporty
    def handle_commands(self, now):
        for c in self.tg.commands():
            if c in ("/status", "/stav"):
                self.tg.send(report.text_summary(self.wallets, self.mood))
            elif c == "/pauza":
                self.paused = True
                self.tg.send("⏸️ Kolonie pozastavena - žádné nové nákupy, stopy dál hlídám.")
            elif c == "/pokracuj":
                self.paused = False
                self.tg.send("▶️ Kolonie zase obchoduje.")
            elif c == "/prodej_vse":
                self.paused = True
                for a in self.bar_agents:
                    self._close_all(a, "příkaz /prodej_vse", now)
                self.tg.send("🧯 Vše prodáno a kolonie pozastavena.")
            elif c == "/hodnoceni":
                days = (now - datetime.fromisoformat(self.started)).total_seconds() / 86400
                self.tg.send(report.eval_text(self.wallets, days))
            elif c in ("/start", "/help", "/pomoc"):
                self.tg.send("Příkazy: /stav, /pauza, /pokracuj, /prodej_vse, /hodnoceni")

    def daily(self, now):
        local = now.astimezone(PRAGUE)
        day = local.strftime("%Y-%m-%d")
        if self.blacklist_day != day:
            self.blacklist, self.blacklist_day = {}, day
        if local.hour == 22 and local.minute >= 15 and self.last_summary != day:
            self.last_summary = day
            self.tg.send(report.text_summary(self.wallets, self.mood, f"Denní souhrn {local:%d.%m.}"))
        days = (now - datetime.fromisoformat(self.started)).total_seconds() / 86400
        if days >= 10 and not self.eval_sent:
            self.eval_sent = True
            self.tg.send(report.eval_text(self.wallets, days))

    # ------------------------------------------------------------------ smyčka
    def load_lab(self):
        """Nastavení z laboratoře (state/lab.json) - zkontroluje jednou za hodinu, jestli není nové."""
        path = os.path.join(config.STATE_DIR, "lab.json")
        if time.time() - self._lab_checked < 3600 or not os.path.exists(path):
            return
        self._lab_checked = time.time()
        m = os.path.getmtime(path)
        if m == self._lab_mtime:
            return
        self._lab_mtime = m
        try:
            self.lab = json.load(open(path))
        except Exception as e:
            log.warning("lab.json: %s", e)
            return
        msgs = []
        for a in self.bar_agents:
            r = self.lab.get("bots", {}).get(a.name)
            if not r:
                continue
            a.apply(r.get("chosen") or {})
            a.lab_warn = bool(r.get("benched"))
            a.benched = a.lab_warn and (config.IS_LIVE or config.LAB_BENCH_ON_PAPER)
            state = "💤 odpočívá" if a.benched else ("⚠️ obchoduje na papíře, laboratoř ho zatím nedoporučuje" if a.lab_warn else "✅ doporučen")
            msgs.append(f"{a.name}: {state} {r.get('chosen')} "
                        f"(test {r.get('test', {}).get('return', 0)*100:+.1f} %)")
        sig = json.dumps({n: (v.get("chosen"), v.get("benched")) for n, v in (self.lab.get("bots") or {}).items()},
                         sort_keys=True, default=str)
        if msgs and sig != getattr(self, "_lab_sig", None):      # laboratoř běží často - hlas jen změny
            self.tg.send("🧪 Laboratoř: nové nastavení botů\n" + "\n".join(msgs))
        self._lab_sig = sig

    def fund_portfolio(self, now):
        """Portfolio má kapitál PortfolioAgent.capital ($50 000 od 30. 11. 2026). Starší peněženku s $1000 dorovná
        vkladem (start i hotovost se zvednou o stejnou částku, výnos se tím nezkreslí)."""
        w, cap = self.portfolio.wallet, self.portfolio.capital
        if self.portfolio not in self.bar_agents or w.start >= cap - 0.01:
            return
        d = cap - w.start
        w.start += d; w.cash += d; w.day_start_equity += d; w.peak_equity += d
        w.equity_curve = [(t, round(v + d, 2)) for t, v in w.equity_curve]
        self.tg.send(f"💼 Portfolio dostalo vklad ${d:,.0f} - teď hospodaří s ${cap:,.0f}.".replace(",", " "))

    def plan_portfolio(self, now):
        """Týdenní plán portfolia spočítat hned (i o víkendu / před otevřením burzy), ať je na dashboardu vidět,
        do čeho půjdou peníze. Nákupy pak proběhnou normálně při otevřené burze."""
        pf = self.portfolio
        if pf not in self.bar_agents or pf.week == pd.Timestamp(now).strftime("%G-%V"):
            return
        bars = self.data.bars(pf.universe(self.ctx), 1440, now - timedelta(days=pf.lookback_bars))
        closed = {s: r[r.index + pd.Timedelta(days=1) <= pd.Timestamp(now)] for s, r in bars.items()}
        pf.on_bars({s: r for s, r in closed.items() if len(r)}, now)
        if pf.week == pd.Timestamp(now).strftime("%G-%V"):
            # 8. 12. 2026: nový plán ať se nakoupí hned při otevřené burze, ne až zítra. 7. 12. restart v 16:34
            # (po ranním běhu) spočítal plán s bitcoinem, ale značka "dnes už proběhlo" nákup IBIT odložila o den.
            # Bezpečné: dokoupení/zmenšení má vlastní týdenní značku, takže se nic nezopakuje dvakrát.
            getattr(self, "last_bar", {}).pop(pf.name, None)
            getattr(self, "retry_bar", {}).pop(pf.name, None)
        if getattr(pf, "news", ""):
            self.tg.send(pf.news)
            pf.news = ""

    def check_portfolio(self, now, force=False):
        """Jednou za hodinu: prošlo Portfolio dlouhodobým testem? Pak ho zapoj (jen jednou, pak už zůstává
        a o jeho osudu rozhodují pravidla přežití jako u ostatních)."""
        if not force and time.time() - self._pf_checked < 3600:
            return
        self._pf_checked = time.time()
        lt = {}
        try:
            path = os.path.join(config.STATE_DIR, "longtest.json")
            if os.path.exists(path):
                lt = json.load(open(path))
        except Exception as e:
            log.warning("longtest.json: %s", e)
        self.portfolio_verdict = longtest_mod.rule7(lt, self.portfolio.name)
        if self.portfolio in self.bar_agents:
            self.fund_portfolio(now)
            try:
                self.plan_portfolio(now)
            except Exception as e:
                log.warning("plán portfolia: %s", e)
            return
        if not self.portfolio_verdict[0]:
            return
        self.portfolio.wallet.born = now.isoformat()
        self.bar_agents.append(self.portfolio)
        self.tg.send(f"💼 Společné portfolio prošlo dlouhodobým testem ({self.portfolio_verdict[1]}) "
                     f"a začíná obchodovat na papíře s ${self.portfolio.wallet.start:.0f}.")

    def tick(self):
        now = utcnow()
        self.load_lab()
        try:
            self.check_portfolio(now)
        except Exception as e:
            log.warning("portfolio: %s", e)
        self.handle_commands(now)
        self.refresh_universe(now)
        self.update_mood(now)
        try:
            self.retire_bots(now)
        except Exception as e:
            log.exception("vyřazení: %s", e)
        try:
            if self.radar.maybe_refresh():
                top = [h["symbol"] for h in self.radar.snapshot(8)["hot"]]
                log.info("radar: %s", top)
        except Exception as e:
            log.warning("radar: %s", e)
        try:
            self.research.maybe_refresh()
        except Exception as e:
            log.warning("výzkum: %s", e)
        for a in self.bar_agents:
            try:
                self.run_bar_agent(a, now)
            except Exception as e:
                log.exception("%s: %s", a.name, e)
        try:
            self.guard_stops(now)
        except Exception as e:
            log.exception("stops: %s", e)
        entries = int(time.time() // 30) % 4 == 0      # nové nákupy degen/lovec každé ~2 min, hlídání pozic každých 30 s
        for sim in (self.degen, self.lovec):
            if not (entries or sim.wallet.lots):
                continue
            try:
                m = "neutral" if self.mood == "risk_off" and config.RISK_OFF_TRADING else self.mood
                sim.tick(now, "risk_off" if self.paused else m, self.tg.send, allow_entries=entries)
            except Exception as e:
                log.exception("%s: %s", sim.name, e)
        try:                                           # Stín si sám hlídá hodinové svíčky
            uni = list(dict.fromkeys((self.ctx.get("crypto_majors") or []) + (self.ctx.get("crypto_memes") or [])))
        except Exception as e:
            log.exception("stín: %s", e)
            uni = []
        for st in self.stiny:
            try:
                st.tick(now, self.mood, self.tg.send, uni, paused=self.paused)
            except Exception as e:
                log.exception("%s: %s", st.name, e)
        if int(time.time() // 30) % 20 == 1:           # Věštec každých ~10 minut
            try:
                self.oracle.tick(now, self.tg.send, paused=self.paused)
            except Exception as e:
                log.exception("oracle: %s", e)
        self.check_survival(now)
        try:
            for msg in self.memory.learn_from(self.wallets):
                self.tg.send(msg)
        except Exception as e:
            log.exception("paměť: %s", e)
        if self.kronika:
            self._k(self.chronicle_hour, now)
        self.daily(now)
        self.save()
        dashboard.publish(self.snapshot(now))

    def snapshot(self, now):
        agents = self.all_agents()
        agents = [a for a in agents if a.wallet.status != "DEAD"]     # mrtví boti v dashboardu nejsou (historie zůstává v datech)
        bots = []
        since14 = (now - timedelta(days=14)).isoformat()
        for a in agents:
            w = a.wallet
            s = w.stats()
            recent = [t for t in w.trades if t["closed"] >= since14]
            turnover = sum(abs(t["entry"] * t["qty"]) for t in w.trades) + sum(l.cost for l in w.lots.values())
            turn14 = sum(abs(t["entry"] * t["qty"]) for t in recent)
            active = len(recent) >= 4 or turn14 >= w.start      # hodně obchoduje / protočí víc než svůj kapitál
            age = (now - datetime.fromisoformat(w.born)).total_seconds() / 86400
            pos = []
            for sym, l in w.lots.items():
                last = w.last_prices.get(sym, l.entry)
                pos.append({"symbol": sym, "qty": l.qty, "entry": l.entry, "last": last, "stop": l.stop,
                            "target": l.target, "opened": l.opened, "reason": l.reason,
                            "pnl": l.qty * last - l.cost, "pnl_pct": (l.qty * last / l.cost - 1) if l.cost else 0,
                            "url": l.meta.get("url", ""), "question": l.meta.get("question", ""),
                            "side": l.meta.get("side", ""), "p": l.meta.get("p"),
                            "chart_entry": l.meta.get("p0", l.entry),
                            "chart_stop": l.meta.get("stop_px", l.stop) if l.stop else None,
                            "chart_target": l.meta.get("target_px") if l.meta.get("side") == "short" else l.target})
            bots.append({**s, "asset_class": w.asset_class, "family": getattr(a, "family", "other"), "desc": (a.__doc__ or "").strip().split("\n")[0],
                         "start": w.start, "cash": w.cash, "born": w.born, "died": w.died, "age_days": age,
                         "days_left": max(0, config.profit_deadline(w.name) - age), "curve": w.equity_curve[-600:],
                         "positions": pos, "simulated": w.asset_class in ("degen", "dexmeme", "short", "predict"),
                         "benched": bool(getattr(a, "benched", False)),
                         "lab_warn": bool(getattr(a, "lab_warn", False)),
                         "waiting": (a is self.oracle and not self.grok.enabled),
                         "symbols": self.chart_symbols(a), "minutes": getattr(a, "minutes", 60),
                         "lessons": self.memory.lessons(a.name),
                         "kronika": self._k(self.kronika.bot_summary, a.name) or {},
                         "bot_trades": [dict(t, bot=w.name) for t in w.trades[-40:]],
                         "trades_14d": len(recent), "turnover": turnover, "turnover_14d": turn14,
                         "group": "active" if active else "calm",
                         "realized": sum(t["pnl"] for t in w.trades),
                         "invested": sum(l.qty * w.last_prices.get(sym, l.entry) for sym, l in w.lots.items()),
                         "profit_factor": None if s["profit_factor"] == float("inf") else s["profit_factor"]})
        live_names = {a.wallet.name for a in agents}
        trades = sorted((dict(t, bot=w.name) for w in self.wallets if w.name in live_names for t in w.trades),
                        key=lambda t: t["closed"])
        longtest = {}
        try:
            lt = os.path.join(config.STATE_DIR, "longtest.json")
            if os.path.exists(lt):
                longtest = json.load(open(lt))
        except Exception as e:
            log.warning("longtest.json: %s", e)
        return {"generated": now.isoformat(timespec="seconds"), "mode": "live" if config.IS_LIVE else "paper",
                "mood": self.mood, "paused": self.paused, "started": self.started,
                "days_running": (now - datetime.fromisoformat(self.started)).total_seconds() / 86400,
                "rules": {"start": config.START_CAPITAL, "death": config.DEATH_EQUITY,
                          "deadline_days": config.PROFIT_DEADLINE_DAYS, "daily_loss": config.DAILY_LOSS_LIMIT,
                          "kill_switch": config.COLONY_KILL_SWITCH},
                "bots": bots, "trades": trades[-150:], "events": self.events[-80:],
                "radar": self.radar.snapshot(), "blacklist": self.blacklist,
                "oracle": {"estimates": self.oracle.last_estimates[-10:], "last_scan": self.oracle.last_scan},
                "lab": {k: self.lab.get(k) for k in ("updated", "train", "test")} | {
                    "bots": {n: {kk: v.get(kk) for kk in ("chosen", "benched", "train", "test")}
                             for n, v in (self.lab.get("bots") or {}).items()}},
                "eval": [{"bot": w.name, "ok": ok, "checks": c} for w in self.wallets if w.name in live_names
                         for ok, c in [report.evaluate(w, 0)]],
                "bench": self.bench, "longtest": longtest, "research": self.research.snapshot(),
                "portfolio": {"active": self.portfolio in self.bar_agents, "passed": self.portfolio_verdict[0],
                              "verdict": self.portfolio_verdict[1], "targets": self.portfolio.targets, "picks": self.portfolio.picks,
                              "research": self.portfolio.research_picks, "w_research": self.portfolio.w_research,
                              "scale": self.portfolio.scale, "week": self.portfolio.week,
                              "rules": (PortfolioAgent.__doc__ or "").strip()}}

    # ------------------------------------------------------------------ grafy pro dashboard
    TF = {"5": 5, "15": 15, "60": 60, "1440": 1440}

    def chart_symbols(self, a) -> list[str]:
        """Co má smysl u bota ukázat v grafu: otevřené pozice, poslední obchody, pak jeho trh."""
        w = a.wallet
        syms = list(w.lots) + [t["symbol"] for t in reversed(w.trades[-30:])]
        if isinstance(a, BarAgent):
            try:
                syms += a.universe(self.ctx)[:4]
            except Exception:
                pass
        elif a in self.stiny:
            syms += (self.ctx.get("crypto_majors") or ["BTC/USD", "ETH/USD"])[:3]
        return list(dict.fromkeys(syms))[:10]

    def _dex_pair(self, a, symbol):
        lot = a.wallet.lots.get(symbol)
        if lot and lot.meta.get("pair"):
            return lot.meta["pair"]
        return next((t.get("pair") for t in reversed(a.wallet.trades) if t["symbol"] == symbol and t.get("pair")), None)

    def candles(self, bot: str, symbol: str, tf: str) -> dict:
        a = next((x for x in self.all_agents() if x.name == bot), None)
        if a is None:
            return {"error": "neznámý bot"}
        if a in (self.degen, self.lovec):                       # DEX: GeckoTerminal OHLCV podle poolu
            pair = self._dex_pair(a, symbol)
            if not pair:
                return {"error": "u tohoto coinu chybí adresa poolu"}
            minutes = self.TF.get(tf, 5)
            unit, agg = ("minute", min(minutes, 15)) if minutes < 60 else ("hour", 1) if minutes == 60 else ("day", 1)
            r = self.radar.s.get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pair}/ohlcv/{unit}",
                                 params={"aggregate": agg, "limit": 300}, timeout=15,
                                 headers={"Accept": "application/json;version=20230302"})
            r.raise_for_status()
            rows = ((r.json().get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
            bars = [{"t": int(x[0]), "o": x[1], "h": x[2], "l": x[3], "c": x[4], "v": x[5]} for x in reversed(rows)]
            return {"kind": "candles", "bars": bars, "tf": minutes}
        if a is self.oracle:                                    # Polymarket: vývoj ceny sázky
            lot = a.wallet.lots.get(symbol)
            meta = lot.meta if lot else next((t for t in reversed(a.wallet.trades) if t["symbol"] == symbol), {})
            mid, side = meta.get("market"), meta.get("side", "YES")
            if not mid:
                return {"error": "chybí trh"}
            m = self.radar.s.get(f"https://gamma-api.polymarket.com/markets/{mid}", timeout=15).json()
            toks = json.loads(m.get("clobTokenIds") or "[]")
            if len(toks) < 2:
                return {"error": "trh nemá historii"}
            tok = toks[0] if side == "YES" else toks[1]
            h = self.radar.s.get("https://clob.polymarket.com/prices-history",
                                 params={"market": tok, "interval": "max", "fidelity": 60}, timeout=15).json()
            pts = [{"t": int(x["t"]), "c": float(x["p"])} for x in h.get("history", [])]
            return {"kind": "line", "bars": pts, "tf": 60, "label": f"cena {side}"}
        minutes = self.TF.get(tf) or getattr(a, "minutes", 60)
        now = utcnow()
        span = timedelta(minutes=minutes * 300)
        if not a.crypto:
            span *= 3                                            # akcie: noci a víkendy bez svíček
        df = self.data.bars([symbol], minutes, now - span, crypto=a.crypto).get(symbol)
        if df is None or df.empty:
            return {"error": "žádná data"}
        df = df.tail(400)
        bars = [{"t": int(ts.timestamp()), "o": float(r.open), "h": float(r.high), "l": float(r.low),
                 "c": float(r.close), "v": float(r.volume)} for ts, r in df.iterrows()]
        out = {"kind": "candles", "bars": bars, "tf": minutes}
        if hasattr(a, "prepare") and isinstance(a, BarAgent) and minutes == a.minutes:
            try:                                                # čáry, podle kterých bot rozhoduje
                p = a.prepare(df)
                out["lines"] = {c: [[int(ts.timestamp()), float(v)] for ts, v in p[c].dropna().items()]
                                for c in ("ema20", "ema50", "ema200", "vwap", "or_high", "or_low", "hh", "ll", "hh2h", "hh72") if c in p.columns}
            except Exception as e:
                log.debug("lines %s: %s", a.name, e)
        return out

    def run(self):
        dashboard.providers["candles"] = self.candles
        dashboard.serve()
        mode = "SKUTEČNÉ PENÍZE" if config.IS_LIVE else "papírový účet"
        self.tg.send(f"🐣 Kolonie startuje ({mode}). Boti: " + ", ".join(w.name for w in self.wallets)
                     + ". Příkazy: /stav /pauza /pokracuj /prodej_vse /hodnoceni")
        while True:
            t0 = time.time()
            try:
                self.tick()
            except Exception as e:
                log.exception("tick: %s", e)
            if all(w.status == "DEAD" for w in self.wallets):
                self.tg.send("⚰️ Všichni boti jsou mrtví. Kolonie končí.")
                self.save()
                return
            time.sleep(max(1, config.LOOP_SECONDS - (time.time() - t0)))
