"""LABORATOŘ - hledá nejlepší nastavení botů poctivě (walk-forward).

  1. Stáhne 90 dní historie z Alpaky.
  2. Každou variantu bota pustí na prvních 60 dnech ("trénink") a vybere nejlepší.
  3. Vítěze ověří na posledních 30 dnech, které při výběru neviděl ("test").
  4. Když vydělává i v testu, kolonie ho nasadí. Když ne, bot ODPOČÍVÁ (nové obchody nedělá),
     aby zbytečně neprodělával.

  5. VÍCELETÝ TEST (colony/multiyear.py): stejné varianty na ~5 letech po čtvrtletích. Má přednost -
     bot, který v něm prošel, dostane nejodolnější nastavení; kdo neprošel, dostane varování.

Spouští se samo jednou týdně (systemd timer) nebo ručně:  python lab.py
Výsledek: state/lab.json (kolonie si ho načte sama) a state/lab.txt (čitelné shrnutí).
"""
import argparse
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from colony import config, multiyear, shadowtest
from colony.agents.shadow import ShadowAgent, SHADOW_CLONES
from colony.agents.base import Executor
from colony.agents.strategies import OrbitAgent, TrendAgent, WaveAgent, BearAgent
from colony.broker import SimBroker
from colony.engine import replay

logging.basicConfig(level=logging.WARNING)

VARIANTS = {
    "Orbit": (OrbitAgent, [
        {"or_bars": 3, "vol_mult": 1.5, "last_entry": "11:30"},
        {"or_bars": 3, "vol_mult": 1.2, "last_entry": "14:00"},
        {"or_bars": 6, "vol_mult": 1.2, "last_entry": "14:00"},
        {"or_bars": 6, "vol_mult": 1.5, "last_entry": "12:30"},
    ]),
    "Trendy": (TrendAgent, [
        {"minutes": 60, "mode": "donchian", "donchian_n": 48, "top_n": 3},
        {"minutes": 60, "mode": "donchian", "donchian_n": 24, "top_n": 3},
        {"minutes": 60, "mode": "donchian", "donchian_n": 48, "top_n": 6},
        {"minutes": 60, "mode": "cross", "top_n": 3},
        {"minutes": 15, "mode": "donchian", "donchian_n": 96, "top_n": 3},
    ]),
    "Vlna": (WaveAgent, [
        {"atr_mult": 3.0},
        {"atr_mult": 2.5},
        {"atr_mult": 3.5},
    ]),
    "Medvěd": (BearAgent, [
        {"atr_mult": 1.5},
        {"atr_mult": 2.0},
        {"atr_mult": 3.0},
    ]),
}
MIN_TRADES = 8


# Boti, kteří jdou jen do víceletého testu (90denní laboratoř je neladí): Stín - jediný krátkodobý
# bot v plusu (listopad 2026) - je to štěstí v propadu, nebo to funguje i jindy?
MULTIYEAR_ONLY = {
    "Stín": (ShadowAgent, [{"atr_mult": 2.5}, {"atr_mult": 2.0}, {"atr_mult": 3.0, "max_hold_h": 48}]),
    **{c.name: (c, [{}]) for c in SHADOW_CLONES},          # klony Stína (29. 11. 2026) - každý se svým nastavením
}


def active_variants() -> dict:
    """Vyřazené boty (config.RETIRED) laboratoř neladí - šetří server."""
    return {n: v for n, v in VARIANTS.items() if n not in config.RETIRED}


def score(w):
    s = w.stats()
    return {"return": round(s["return"], 4), "trades": s["trades"], "win_rate": round(s["win_rate"], 3),
            "pf": None if s["profit_factor"] == float("inf") else round(s["profit_factor"], 2),
            "max_dd": round(s["max_drawdown"], 4)}


def run(cls, params, data, start, end, symbols=None):
    a = cls().apply(params)
    a.wallet.born = start.isoformat()
    sl = {s: df[df.index < end] for s, df in data.items() if symbols is None or s in symbols}
    replay(a, sl, Executor(SimBroker()), survival=False)
    return a.wallet


def universe_for(agent_cls, params, majors, memes):
    a = agent_cls().apply(params)
    ctx = {"crypto_majors": majors, "crypto_memes": memes}
    if isinstance(a, OrbitAgent):
        return OrbitAgent.core + OrbitAgent.default_watch
    return a.universe(ctx)


def lab_verdict(train_ret: float, test_ret: float):
    """Bot se nasadí, jen když vydělal v tréninku i v testu. Text říká, kde přesně neprošel
    (13. 11.: Medvěd měl test +8.9 %, ale hlášení psalo "v testu neprošel" - neprošel v tréninku)."""
    if train_ret > 0 and test_ret > 0:
        return True, "NASAZEN ✅"
    if train_ret <= 0 and test_ret <= 0:
        return False, "ODPOČÍVÁ 💤 (prodělal v tréninku i v testu)"
    if train_ret <= 0:
        return False, "ODPOČÍVÁ 💤 (v tréninku neprošel, test vyšel - sledovat)"
    return False, "ODPOČÍVÁ 💤 (v testu neprošel)"


def copycats(notes: list) -> list:
    """Kopíráci (13F investorů) pro dlouhodobý test. Hlášení se stahují ze SEC a ukládají
    do state/13f-*.json; když SEC neodpoví, kopírák se dnes vynechá."""
    from colony.copycat import history
    from colony.agents.strategies import CopycatAgent, CopycatAckmanAgent, CopycatAkreAgent
    out = []
    for cls in (CopycatAgent, CopycatAckmanAgent, CopycatAkreAgent):
        try:
            h = history(cls.cik, config.STATE_DIR)
            if len(h) >= 8:
                out.append(cls(hist=h))
                notes.append(f"{cls.name}: {len(h)} hlášení 13F ({h[0]['filed']}..{h[-1]['filed']}); pozor - firmy, "
                             f"které zanikly, se nenajdou (dnešní seznam tickerů), nakupuje v den zveřejnění hlášení")
            else:
                notes.append(f"{cls.name}: málo hlášení 13F ({len(h)}), vynechán")
        except Exception as e:
            notes.append(f"{cls.name}: SEC nedostupné ({e}) - vynechán, zkusí se zítra")
    return out


def long_test(data_api) -> list[str]:
    """Dlouhodobí boti na ~6 letech denní historie - jednou denně (laboratoř běží každých 6 h)."""
    from colony.longtest import run as long_run
    from colony.agents.strategies import (RotationAgent, LeaderAgent, DipAgent, SaverAgent,
                                          LeaderBroadAgent, TortoiseAgent, PortfolioAgent)
    txt = os.path.join(config.STATE_DIR, "longtest.txt")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pf = PortfolioAgent()
    pf.research_picks = {}
    pf.giants = {}                 # 15 dnešních gigantů zpětně = pohled do budoucnosti -> v testu původní pravidla         # výběr firem z 30. 11. 2026 nejde poctivě testovat zpětně -> v testu místo něj celý trh
    agents = [RotationAgent(), LeaderAgent(), LeaderBroadAgent(), DipAgent(), SaverAgent(), TortoiseAgent(), pf]
    notes = []
    agents += copycats(notes)
    if os.path.exists(txt) and datetime.fromtimestamp(os.path.getmtime(txt), timezone.utc).strftime("%Y-%m-%d") == today:
        cached = open(txt).read()
        if all(a.name in cached for a in agents):      # nový bot v testu -> přepočítat hned, ne až zítra
            return cached.splitlines()
    try:
        lines, out = long_run(data_api, agents)
        lines += notes
        json.dump(out, open(os.path.join(config.STATE_DIR, "longtest.json"), "w"), indent=1, default=str)
    except Exception as e:
        lines = [f"DLOUHODOBÝ TEST selhal: {e}"]
    open(txt, "w").write("\n".join(lines) + "\n")
    print("\n".join(lines), flush=True)
    return lines


def multi_year(data_api, majors, memes, budget_s):
    """Víceletý test (colony/multiyear.py): data po čtvrtletích, postup se ukládá, pokračuje příště."""
    def fetch(cls, params, s, e, cache):
        if issubclass(cls, ShadowAgent):                # Stín a klony: hodinové krypto + S&P 500 na náladu trhu
            if "shadow" not in cache:
                syms = list(dict.fromkeys(list(majors) + list(memes)))
                frames = data_api.bars(syms, 60, s - timedelta(days=20), e, crypto=True)
                if not any(len(df[df.index >= s]) for df in frames.values() if df is not None):
                    raise ValueError("žádná data")
                spy = data_api.bars(["SPY"], 1440, s - timedelta(days=45), e).get("SPY")
                cache["shadow"] = {"frames": frames, "spy": spy, "universe": syms}
            return cache["shadow"]
        proto = cls().apply(params)
        syms = universe_for(cls, params, majors, memes)
        key = (proto.minutes, proto.crypto, tuple(sorted(syms)))
        if key not in cache:
            warm = timedelta(minutes=proto.minutes * (proto.lookback_bars + 10))
            cache[key] = data_api.bars(syms, proto.minutes, s - warm, e, crypto=proto.crypto)
        if not any(len(df[df.index >= s]) for df in cache[key].values() if df is not None):
            raise ValueError("žádná data")              # čtvrtletí bez dat se nepočítá (ne jako nula)
        return cache[key]

    def run_one(cls, params, data, s, e):
        if issubclass(cls, ShadowAgent):
            ag = cls(None)
            for k, v in params.items():
                setattr(ag, k, v)
            r = score(shadowtest.simulate(ag, data["frames"], data["spy"], s, e, data["universe"]))
            return {"return": float(r["return"]), "trades": int(r["trades"])}
        r = score(run(cls, params, data, s, e))
        return {"return": float(r["return"]), "trades": int(r["trades"])}   # numpy čísla JSON neumí

    variants = {**active_variants(), **MULTIYEAR_ONLY}
    if not variants:                                   # všichni vyřazeni -> jen poslední výsledek, nic nepočítat
        return multiyear._load(os.path.join(config.STATE_DIR, "multiyear.json"))
    try:
        return multiyear.step(variants, fetch, run_one, config.STATE_DIR, budget_s=budget_s)
    except Exception as e:
        print(f"VÍCELETÝ TEST selhal: {e}", flush=True)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--test-days", type=int, default=30)
    ap.add_argument("--only", default="")
    ap.add_argument("--multiyear-budget", type=float, default=2 * 3600,
                    help="kolik sekund smí běžet víceletý test (pokračuje při dalším běhu)")
    a = ap.parse_args()

    from colony.market import AlpacaData, AlpacaAssets
    from alpaca.trading.client import TradingClient
    data_api = AlpacaData()
    try:
        assets = AlpacaAssets(TradingClient(config.ALPACA_KEY, config.ALPACA_SECRET, paper=True))
        majors, memes = assets.majors(), assets.memes()
    except Exception:
        majors = TrendAgent.preferred
        memes = ["DOGE/USD", "SHIB/USD", "PEPE/USD"]

    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    start = end - timedelta(days=a.days)
    split = end - timedelta(days=a.test_days)
    out = {"updated": end.isoformat(timespec="minutes"), "train": [start.isoformat()[:10], split.isoformat()[:10]],
           "test": [split.isoformat()[:10], end.isoformat()[:10]], "bots": {}}
    cache = {}
    lines = [f"LABORATOŘ {end:%Y-%m-%d}: trénink {out['train'][0]}..{out['train'][1]}, test {out['test'][0]}..{out['test'][1]}"]

    for name, (cls, variants) in active_variants().items():
        if a.only and name != a.only:
            continue
        rows = []
        for params in variants:
            proto = cls().apply(params)
            syms = universe_for(cls, params, majors, memes)
            key = (proto.minutes, proto.crypto, tuple(sorted(syms)))
            if key not in cache:
                warm = timedelta(minutes=proto.minutes * (proto.lookback_bars + 10))
                print(f"{name}: stahuji {len(syms)} symbolů ({proto.minutes} min)…", flush=True)
                cache[key] = data_api.bars(syms, proto.minutes, start - warm, end, crypto=proto.crypto)
            data = cache[key]
            tr = score(run(cls, params, data, start, split))
            rows.append({"params": params, "train": tr})
            print(f"  {params} -> trénink {tr['return']*100:+.1f} % ({tr['trades']} obch.)", flush=True)
        eligible = [r for r in rows if r["train"]["trades"] >= MIN_TRADES] or rows
        best = max(eligible, key=lambda r: r["train"]["return"])
        proto = cls().apply(best["params"])
        key = (proto.minutes, proto.crypto, tuple(sorted(universe_for(cls, best["params"], majors, memes))))
        te = score(run(cls, best["params"], cache[key], split, end))
        good, verdict = lab_verdict(best["train"]["return"], te["return"])
        out["bots"][name] = {"chosen": best["params"], "train": best["train"], "test": te,
                             "benched": not good, "variants": rows}
        lines.append(f"{name}: {verdict} | nejlepší {best['params']} | trénink {best['train']['return']*100:+.1f} % "
                     f"| test {te['return']*100:+.1f} % ({te['trades']} obch., PF {te['pf']})")

    os.makedirs(config.STATE_DIR, exist_ok=True)
    if not a.only:
        lines += [""] + long_test(data_api)
        my = multi_year(data_api, majors, memes, a.multiyear_budget)
        multiyear.apply_to_lab(out["bots"], my)
        lines += [""] + multiyear.report_lines(my)
    path = os.path.join(config.STATE_DIR, "lab.json")
    old = {}
    if a.only and os.path.exists(path):
        old = json.load(open(path)).get("bots", {})
    out["bots"] = {**old, **out["bots"]}
    json.dump(out, open(path, "w"), indent=1)
    open(os.path.join(config.STATE_DIR, "lab.txt"), "w").write("\n".join(lines) + "\n")
    print("\n" + "\n".join(lines))


if __name__ == "__main__":
    if config.is_stopped():
        raise SystemExit("Kolonie je vypnutá (soubor VYPNUTO) - laboratoř neběží.")
    main()
