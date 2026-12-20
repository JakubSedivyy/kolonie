"""VÝZKUM - přehled trhů a ekonomiky pro stránku "Výzkum" na dashboardu (na přání Jakuba 29. 11. 2026).

Co sbírá (jen zdroje zdarma, každé ~2 hodiny, ve vlastním vlákně - nesmí zdržet boty):
  * trhy, sektory, bezpečné přístavy a krypto z Alpaky (denní svíčky): růst za týden/měsíc/3/12 měsíců,
    jestli je cena nad 200denním průměrem (dlouhý trend), RSI
  * velké firmy (stejný seznam jako Lev): kdo je nejsilnější a kdo je v rostoucím trendu krátce vyprodaný
  * ekonomika z FRED (americká centrální databáze, CSV bez klíče): úroky, inflace, nezaměstnanost,
    výnosová křivka, VIX (strach na trhu), rizikové prémie dluhopisů
  * zprávy z ekonomických RSS (BBC Business, MarketWatch, Guardian Business)

Z toho pravidla poskládají "body k zamyšlení" - každý s důvodem a rizikem. NENÍ to investiční
doporučení: jsou to fakta a signály, rozhoduje Jakub. Žádný bot podle toho neobchoduje.
"""
from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pandas as pd

from . import config
from .indicators import rsi

log = logging.getLogger("colony.research")

REFRESH_S = 2 * 3600

MARKETS = {   # symbol -> (skupina, český název)
    "SPY": ("trhy", "S&P 500 (500 největších US firem)"), "QQQ": ("trhy", "Nasdaq 100 (technologie)"),
    "IWM": ("trhy", "Russell 2000 (malé US firmy)"), "DIA": ("trhy", "Dow Jones"),
    "VEA": ("trhy", "Vyspělé trhy mimo USA"), "VWO": ("trhy", "Rozvíjející se trhy"),
    "XLK": ("sektory", "Technologie"), "XLF": ("sektory", "Banky a finance"), "XLE": ("sektory", "Energie"),
    "XLV": ("sektory", "Zdravotnictví"), "XLY": ("sektory", "Zbytné spotřební zboží"),
    "XLP": ("sektory", "Základní spotřeba"), "XLI": ("sektory", "Průmysl"), "XLB": ("sektory", "Materiály"),
    "XLU": ("sektory", "Energetické sítě a vodárny"), "XLRE": ("sektory", "Nemovitosti"),
    "XLC": ("sektory", "Komunikace a média"),
    "GLD": ("přístavy", "Zlato"), "SLV": ("přístavy", "Stříbro"), "TLT": ("přístavy", "Dlouhé US dluhopisy"),
    "IEF": ("přístavy", "Střední US dluhopisy"), "DBC": ("přístavy", "Suroviny"), "USO": ("přístavy", "Ropa"),
    "UUP": ("přístavy", "Americký dolar"),
}
CRYPTO = {"BTC/USD": ("krypto", "Bitcoin"), "ETH/USD": ("krypto", "Ethereum"), "SOL/USD": ("krypto", "Solana")}
STOCKS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "TSLA", "JPM", "LLY", "V", "MA",
          "UNH", "XOM", "JNJ", "PG", "HD", "COST", "ABBV", "MRK", "WMT", "KO", "PEP", "ORCL", "CRM", "AMD",
          "NFLX", "ADBE", "CVX", "BAC", "TMO", "MCD", "CSCO", "ACN", "LIN", "ABT", "DIS", "INTC", "QCOM"]

FRED = {   # id -> (název, jednotka, převod) ; převod "yoy" = meziroční změna indexu v %
    "FEDFUNDS": ("Úrok centrální banky USA (Fed)", "%", None),
    "CPIAUCSL": ("Inflace v USA (meziročně)", "%", "yoy"),
    "UNRATE": ("Nezaměstnanost v USA", "%", None),
    "DGS10": ("Výnos 10letého dluhopisu USA", "%", None),
    "T10Y2Y": ("Výnosová křivka (10 let minus 2 roky)", "b.", None),
    "VIXCLS": ("VIX - index strachu na akciích", "", None),
    "BAMLH0A0HYM2": ("Riziková prémie rizikových dluhopisů", "%", None),
}
MACRO_FRESH_H = 12    # čísla se mění nejvýš denně -> mladší než tohle znovu nestahovat (FRED při častých dotazech blokuje)
MACRO_KEEP_DAYS = 7   # jak dlouho při výpadku FRED ukazovat poslední stažené číslo
# 4. 12. 2026: CNBC (403) a Yahoo Finance (429) server na Hetzneru trvale blokovaly -> BBC a Guardian
NEWS = {"BBC Business": "https://feeds.bbci.co.uk/news/business/rss.xml",
        "MarketWatch": "https://feeds.content.dowjones.io/public/rss/mw_topstories",
        "Guardian Business": "https://www.theguardian.com/business/rss"}


# ---------------------------------------------------------------------- výpočty (bez internetu - testované)
def _ret(close: pd.Series, now: pd.Timestamp, days: int):
    """Růst od posledního obchodního dne před `days` kalendářními dny (odolné vůči dírám v datech IEX)."""
    past = close[close.index <= now - pd.Timedelta(days=days)]
    if past.empty or not past.iloc[-1]:
        return None
    return float(close.iloc[-1] / past.iloc[-1] - 1)


def describe(df: pd.DataFrame, now: datetime) -> dict | None:
    """Jedna řádka přehledu pro symbol z denních svíček."""
    if df is None or len(df) < 30:
        return None
    c = df["close"].astype(float)
    ts = pd.Timestamp(now)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
    sma200 = float(c.tail(200).mean()) if len(c) >= 200 else None
    out = {"price": float(c.iloc[-1]), "date": c.index[-1].isoformat()[:10],
           "r1w": _ret(c, ts, 7), "r1m": _ret(c, ts, 30), "r3m": _ret(c, ts, 91), "r6m": _ret(c, ts, 182),
           "r12m": _ret(c, ts, 365), "sma200": sma200,
           "above200": None if sma200 is None else bool(c.iloc[-1] > sma200),
           "rsi14": float(rsi(c, 14).iloc[-1]), "rsi2": float(rsi(c, 2).iloc[-1]),
           "from_high": float(c.iloc[-1] / c.tail(252).max() - 1)}
    tail = c.tail(126)                                             # ~půl roku pro mini-graf (každý 2. den)
    out["spark"] = [round(float(v) / float(tail.iloc[0]), 4) for v in tail.iloc[::2]] if len(tail) > 4 else []
    moms = [out[k] for k in ("r3m", "r6m", "r12m") if out[k] is not None]
    out["momentum"] = sum(moms) / len(moms) if moms else None      # jako Kompas: průměr 3/6/12 měsíců
    return out


def macro_from_csv(text: str, kind: str | None = None) -> dict | None:
    """FRED CSV (DATE,VALUE) -> poslední hodnota, před měsícem a před rokem. "." = chybějící den."""
    try:
        df = pd.read_csv(io.StringIO(text))
    except Exception:
        return None
    if df.shape[1] < 2 or df.empty:
        return None
    df.columns = ["date", "value"]
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    s = df.dropna().set_index("date")["value"]
    if kind == "yoy":
        s = (s / s.shift(12) - 1).dropna() * 100
    if s.empty:
        return None
    last = s.index[-1]

    def at(days):
        p = s[s.index <= last - pd.Timedelta(days=days)]
        return None if p.empty else round(float(p.iloc[-1]), 2)
    monthly = s[s.index >= last - pd.Timedelta(days=3 * 365)].resample("MS").last().dropna()   # 3 roky po měsících
    return {"value": round(float(s.iloc[-1]), 2), "date": last.strftime("%Y-%m-%d"), "m1": at(28), "y1": at(360),
            "hist": [[d.strftime("%Y-%m"), round(float(v), 2)] for d, v in monthly.items()]}


def still_fresh(old: dict | None, now: datetime) -> dict | None:
    """Nedávno stažené číslo, které není potřeba stahovat znovu."""
    try:
        if old and now - datetime.fromisoformat(old["fetched"]) < timedelta(hours=MACRO_FRESH_H):
            return {k: v for k, v in old.items() if k != "stale"}
    except (KeyError, TypeError, ValueError):
        pass
    return None


def last_known(old: dict | None, now: datetime) -> dict | None:
    """Číslo z minulého přehledu pro případ výpadku zdroje; starší než MACRO_KEEP_DAYS už nepoužít."""
    try:
        if old and now - datetime.fromisoformat(old["fetched"]) <= timedelta(days=MACRO_KEEP_DAYS):
            return {**old, "stale": True}
    except (KeyError, TypeError, ValueError):                      # záznam ze staré verze bez času stažení
        pass
    return None


def parse_rss(xml_text: str, source: str, limit: int = 12) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        if not title:
            continue
        when = it.findtext("pubDate") or ""
        try:
            iso = pd.Timestamp(when).tz_convert("UTC").isoformat() if when else ""
        except Exception:
            iso = ""
        out.append({"title": title[:200], "source": source, "url": (it.findtext("link") or "").strip(), "time": iso})
        if len(out) >= limit:
            break
    return out


def _pct(x, d=0):
    return "?" if x is None else f"{x*100:+.{d}f} %"


def ideas(markets: list[dict], stocks: list[dict], macro: dict) -> list[dict]:
    """Body k zamyšlení z dat. kind: "trh" (celkový obraz), "příležitost", "opatrnost". Každý bod má důvod a riziko."""
    out = []
    by = {m["symbol"]: m for m in markets}
    spy = by.get("SPY")
    if spy and spy.get("above200") is not None:
        if spy["above200"]:
            out.append({"kind": "trh", "title": "Americké akcie jsou v dlouhém růstovém trendu",
                        "why": f"S&P 500 je nad 200denním průměrem (12 měsíců {_pct(spy['r12m'])}, měsíc {_pct(spy['r1m'], 1)}).",
                        "risk": "Trend se může kdykoli zlomit; nad průměrem byl trh i těsně před propady."})
        else:
            out.append({"kind": "opatrnost", "title": "Americké akcie jsou pod 200denním průměrem",
                        "why": f"S&P 500 je pod dlouhým průměrem (měsíc {_pct(spy['r1m'], 1)}). Historicky jsou pak propady hlubší.",
                        "risk": "Pod průměrem často vznikají i nejlepší nákupní příležitosti - jen s větším kolísáním."})
    sectors = [m for m in markets if m["group"] == "sektory" and m.get("momentum") is not None]
    if sectors:
        up = sum(1 for m in sectors if m.get("above200"))
        out.append({"kind": "trh", "title": f"Šíře trhu: {up} z {len(sectors)} sektorů roste v dlouhém trendu",
                    "why": "Když roste většina sektorů, růst stojí na širokých základech. Když jen pár, je křehčí.",
                    "risk": "Jen orientační ukazatel, ne signál k nákupu."})
        top = sorted(sectors, key=lambda m: m["momentum"], reverse=True)
        for m in top[:2]:
            if m["momentum"] > 0 and m.get("above200"):
                out.append({"kind": "příležitost", "title": f"Silný sektor: {m['name']} ({m['symbol']})",
                            "why": f"Mezi nejsilnějšími sektory (3/6/12 měs. průměrně {_pct(m['momentum'])}) a nad 200denním průměrem.",
                            "risk": "Silné sektory bývají už drahé; momentum se otáčí rychle."})
        worst = top[-1]
        if worst["momentum"] < 0:
            out.append({"kind": "opatrnost", "title": f"Nejslabší sektor: {worst['name']} ({worst['symbol']})",
                        "why": f"Dlouhodobě ztrácí (průměrně {_pct(worst['momentum'])}).",
                        "risk": "Dlouho padající sektor se může prudce odrazit - nákup 'na dně' je sázka."})
    lead = sorted([s for s in stocks if s.get("momentum") is not None and s.get("above200")],
                  key=lambda s: s["r6m"] if s.get("r6m") is not None else -9, reverse=True)
    if lead:
        names = ", ".join(f"{s['symbol']} {_pct(s['r6m'])}" for s in lead[:5])
        out.append({"kind": "příležitost", "title": "Nejsilnější velké firmy za 6 měsíců",
                    "why": f"{names} - všechny nad 200denním průměrem (podle tohohle vybírá i Lev).",
                    "risk": "Lev s tímhle pravidlem měl v historii propad až 33 %; jednotlivé akcie kolísají víc než index."})
    dips = [s for s in stocks if s.get("above200") and s.get("rsi2") is not None and s["rsi2"] < 10]
    if dips:
        out.append({"kind": "příležitost", "title": "Krátký pokles v rostoucím trendu",
                    "why": ", ".join(s["symbol"] for s in dips[:6]) + " - nad 200denním průměrem, ale pár dní prudce dolů "
                           "(RSI 2 pod 10; na indexech tohle hledá Sokol).",
                    "risk": "Pokles může mít důvod (výsledky, zprávy) - zkontroluj zprávy, než něco uděláš."})
    curve = (macro.get("T10Y2Y") or {}).get("value")
    if curve is not None and curve < 0:
        out.append({"kind": "opatrnost", "title": "Výnosová křivka je obrácená",
                    "why": f"Krátké dluhopisy vynáší víc než dlouhé ({curve:+.2f} b.). Před recesemi to bývalo pravidlem.",
                    "risk": "Signál přichází s velkým zpožděním (i 1-2 roky) a občas selže."})
    vix = (macro.get("VIXCLS") or {}).get("value")
    if vix is not None and vix >= 25:
        out.append({"kind": "opatrnost", "title": f"Na trhu je strach (VIX {vix:.0f})",
                    "why": "VIX nad 25 = velké kolísání. Ceny se hýbou prudce oběma směry.",
                    "risk": "Velký strach byl historicky často dobrou dobou k postupnému nákupu - ale ne vždy."})
    elif vix is not None and vix < 14:
        out.append({"kind": "trh", "title": f"Trh je klidný až bezstarostný (VIX {vix:.0f})",
                    "why": "Nízké kolísání - investoři nečekají problémy.", "risk": "Klid před bouří bývá nejlevnější pojistka."})
    infl = (macro.get("CPIAUCSL") or {})
    if infl.get("value") is not None and infl.get("y1") is not None:
        trend = "klesá" if infl["value"] < infl["y1"] else "roste"
        out.append({"kind": "trh", "title": f"Inflace v USA {infl['value']:.1f} % a {trend}",
                    "why": f"Před rokem {infl['y1']:.1f} %. " + ("Klesající inflace dává Fedu prostor snižovat úroky (dobré pro akcie i dluhopisy)."
                           if trend == "klesá" else "Rostoucí inflace může Fed přimět držet úroky výš (horší pro akcie i dluhopisy)."),
                    "risk": "Data jsou měsíc stará."})
    gold, tlt = by.get("GLD"), by.get("TLT")
    if gold and gold.get("momentum") is not None and spy and spy.get("momentum") is not None and gold["momentum"] > spy["momentum"]:
        out.append({"kind": "trh", "title": "Zlato je silnější než akcie",
                    "why": f"Zlato 3/6/12 měs. {_pct(gold['momentum'])} vs. S&P 500 {_pct(spy['momentum'])} - investoři hledají bezpečí.",
                    "risk": "Zlato nevyplácí dividendy ani úroky; po velkém růstu umí i prudce spadnout."})
    if tlt and tlt.get("above200") is False:
        out.append({"kind": "opatrnost", "title": "Dlouhé dluhopisy jsou v poklesu",
                    "why": "TLT je pod 200denním průměrem - rostoucí úroky srážejí ceny dlouhých dluhopisů.",
                    "risk": "Když úroky začnou klesat, dlouhé dluhopisy rostou nejvíc."})
    btc = by.get("BTC/USD")
    if btc and btc.get("above200") is not None:
        out.append({"kind": "opatrnost" if not btc["above200"] else "trh",
                    "title": f"Bitcoin {'pod' if not btc['above200'] else 'nad'} 200denním průměrem",
                    "why": f"Měsíc {_pct(btc['r1m'], 1)}, 12 měsíců {_pct(btc['r12m'])}, od maxima {_pct(btc['from_high'])}.",
                    "risk": "Bitcoin v historii padal až o 67 % (v našem testu 2022)."})
    return out


# ---------------------------------------------------------------------- sběr
class Research:
    def __init__(self, data=None, session=None, path: str | None = None):
        import requests
        self.data = data
        self.s = session or requests.Session()
        self.s.headers.setdefault("User-Agent", "Mozilla/5.0 (kolonie-research)")
        self.path = path or os.path.join(config.STATE_DIR, "research.json")
        self.state: dict = {}
        self._busy = False
        self._at = 0.0
        try:
            if os.path.exists(self.path):
                self.state = json.load(open(self.path))
                gen = self.state.get("generated")
                if gen:
                    self._at = datetime.fromisoformat(gen).timestamp()
        except Exception as e:
            log.warning("research.json: %s", e)

    def snapshot(self) -> dict:
        return self.state

    def maybe_refresh(self, background=True):
        """Jednou za ~2 h přepočítá přehled; ve vlákně, aby hlídání stopů nečekalo na internet."""
        if os.getenv("RESEARCH_OFF") or self._busy or time.time() - self._at < REFRESH_S:   # testy: bez internetu
            return False
        self._busy, self._at = True, time.time()
        if background:
            threading.Thread(target=self._run, daemon=True, name="research").start()
        else:
            self._run()
        return True

    def _run(self):
        try:
            self.state = self.build(datetime.now(timezone.utc))
            tmp = self.path + ".tmp"
            json.dump(self.state, open(tmp, "w"), default=str)
            os.replace(tmp, self.path)
            open(os.path.join(os.path.dirname(self.path), "research.txt"), "w").write(text(self.state))
        except Exception as e:
            log.warning("výzkum: %s", e)
        finally:
            self._busy = False

    def _bars(self, syms, now, crypto=False):
        if self.data is None:
            return {}
        return self.data.bars(syms, 1440, now - timedelta(days=400), crypto=crypto)

    def build(self, now: datetime) -> dict:
        errors, markets, stocks, macro, news = [], [], [], {}, []
        for table, crypto in ((MARKETS, False), (CRYPTO, True)):
            try:
                frames = self._bars(list(table), now, crypto=crypto)
                for sym, (group, name) in table.items():
                    d = describe(frames.get(sym), now)
                    if d:
                        markets.append({"symbol": sym, "group": group, "name": name, **d})
            except Exception as e:
                errors.append(f"ceny {'krypto' if crypto else 'akcie'}: {e}"[:160])
        try:
            frames = self._bars(STOCKS, now)
            for sym in STOCKS:
                d = describe(frames.get(sym), now)
                if d:
                    stocks.append({"symbol": sym, **d})
        except Exception as e:
            errors.append(f"firmy: {e}"[:160])
        for sid, (name, unit, kind) in FRED.items():
            fresh = still_fresh(self.state.get("macro", {}).get(sid), now)
            if fresh:
                macro[sid] = fresh
                continue
            try:
                r = self.s.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": sid}, timeout=15)
                r.raise_for_status()
                m = macro_from_csv(r.text, kind)
                if m:
                    macro[sid] = {"name": name, "unit": unit, **m, "fetched": now.isoformat(timespec="seconds")}
            except Exception as e:
                errors.append(f"FRED {sid}: {e}"[:160])
            if sid not in macro:                                   # výpadek FRED (19. 12. 2026: 403) -> poslední známé číslo
                old = last_known(self.state.get("macro", {}).get(sid), now)
                if old:
                    macro[sid] = old
        for src, url in NEWS.items():
            try:
                r = self.s.get(url, timeout=15)
                r.raise_for_status()
                news += parse_rss(r.text, src)
            except Exception as e:
                errors.append(f"zprávy {src}: {e}"[:160])
        news.sort(key=lambda n: n.get("time", ""), reverse=True)
        stocks.sort(key=lambda s: s["r6m"] if s.get("r6m") is not None else -9, reverse=True)
        return {"generated": now.isoformat(timespec="seconds"), "markets": markets, "stocks": stocks,
                "macro": macro, "news": news[:30], "ideas": ideas(markets, stocks, macro), "errors": errors,
                "note": "Fakta a signály z dat, ne investiční doporučení. Rozhodnutí je na tobě."}


def text(st: dict) -> str:
    """Textová verze pro reports/vyzkum.txt (denní kontrola ji čte)."""
    lines = [f"VÝZKUM {st.get('generated', '?')} | {st.get('note', '')}", ""]
    for i in st.get("ideas", []):
        lines.append(f"[{i['kind']}] {i['title']} - {i['why']} (riziko: {i['risk']})")
    lines.append("")
    for m in st.get("markets", []):
        lines.append(f"{m['symbol']:8} {m['name'][:30]:30} měsíc {_pct(m['r1m'], 1):>9} | 12 měs. {_pct(m['r12m']):>7} | "
                     f"{'nad' if m.get('above200') else 'pod'} 200d průměrem")
    lines.append("")
    for sid, m in st.get("macro", {}).items():
        lines.append(f"{m['name']}: {m['value']} {m['unit']} ({m['date']}, před rokem {m.get('y1')})"
                     + (f" - zdroj teď neodpovídá, staženo {m['fetched'][:10]}" if m.get("stale") else ""))
    if st.get("errors"):
        lines += ["", "CHYBY: " + " | ".join(st["errors"])]
    return "\n".join(lines) + "\n"
