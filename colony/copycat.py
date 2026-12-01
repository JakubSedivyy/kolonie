"""KOPÍRÁCI - historie portfolií velkých investorů z jejich 13F hlášení (SEC EDGAR).

Fond nad 100 mil. $ musí každé čtvrtletí zveřejnit, jaké americké akcie drží (13F-HR),
nejpozději 45 dní po konci čtvrtletí. Kopírák si v den ZVEŘEJNĚNÍ hlášení (ne dřív - to by byl
pohled do budoucnosti) přestaví portfolio na top N pozic investora.

Čtení a rozbor hlášení dělá převzatý modul trader-copycat (MIT, Jake Schincariol,
github.com/Jakeschincariol/trader-skill, složka colony/vendor/trader_copycat). Tady je jen:
stažení všech hlášení za posledních ~7 let, převod na tickery a mezipaměť (hlášení se nemění).

Omezení (píše se i do laboratoře): tickery se hledají podle dnešního seznamu SEC, takže firmy,
které mezitím zanikly nebo byly koupeny, se nenajdou a jejich váha se rozdělí mezi ostatní.
"""
from __future__ import annotations
import json
import logging
import os

from .vendor.trader_copycat import edgar13f as e13

log = logging.getLogger("colony.copycat")

HERE = os.path.dirname(os.path.abspath(e13.__file__))
DEFAULT_UA = "Kolonie research kolonie-bot@users.noreply.github.com"


def user_agent() -> str:
    return os.getenv("SEC_USER_AGENT") or DEFAULT_UA


def all_filings(fetcher, cik: str) -> list[dict]:
    """Všechna 13F-HR (i ze starších stránek submissions, Berkshire podává i tisíce jiných formulářů)."""
    sub = fetcher.get_json(e13.SUBMISSIONS % e13.cik10(cik))
    out = e13.list_filings(sub)
    for f in sub.get("filings", {}).get("files", []):
        try:
            page = fetcher.get_json("https://data.sec.gov/submissions/" + f["name"])
            out += e13.list_filings({"filings": {"recent": page}})
        except Exception as e:
            log.warning("13F %s - starší stránka %s: %s", cik, f.get("name"), e)
    return out


def snapshot(fetcher, cik: str, filing: dict, index, overrides) -> list[dict]:
    """Pozice jednoho hlášení s tickery (akcie, bez opcí), seřazené od největší."""
    base = e13.archive_url(cik, filing["accession"])
    name = e13.info_table_name(fetcher.get_json(base + "index.json"))
    rows = e13.parse_info_table(fetcher.get(base + name), e13.value_multiplier(filing["filed"]))
    pos, total = e13.aggregate(rows)
    pos = e13.resolve_tickers(pos, index=index, overrides=overrides)
    pos = e13.combine_classes(pos, total)
    return [{"ticker": p["ticker"], "pct": p["pct_of_13f"]} for p in pos if e13.is_stock(p)]


def history(cik: str, cache_dir: str, since: str = "2018-01-01", fetcher=None) -> list[dict]:
    """[{filed, period, positions:[{ticker, pct}]}] od nejstaršího. Stažená hlášení se ukládají
    do cache_dir/13f-<cik>.json a znovu se nestahují."""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"13f-{e13.cik10(cik)}.json")
    cache = {}
    try:
        cache = json.load(open(path))
    except Exception:
        pass
    fetcher = fetcher or e13.Fetcher(ua=user_agent())
    filings = [f for f in all_filings(fetcher, cik) if f["form"] == "13F-HR" and f["filed"] >= since]
    by_period: dict[str, dict] = {}
    for f in sorted(filings, key=lambda f: f["filed"]):             # jedno (první) hlášení za čtvrtletí
        by_period.setdefault(f["period"], f)
    need = [f for f in by_period.values() if f["accession"] not in cache]
    if need:
        index = e13.TickerIndex(e13.load_company_tickers(fetcher.get_json(e13.TICKERS_URL)))
        overrides = e13.load_overrides([os.path.join(HERE, "share_classes.json")])
        for f in need:
            try:
                cache[f["accession"]] = {"filed": f["filed"], "period": f["period"],
                                         "positions": snapshot(fetcher, cik, f, index, overrides)}
            except Exception as e:
                log.warning("13F %s %s: %s", cik, f["accession"], e)
        json.dump(cache, open(path + ".tmp", "w"))
        os.replace(path + ".tmp", path)
    return sorted((v for v in cache.values() if v["filed"] >= since), key=lambda v: v["filed"])


def weights(positions: list[dict], top_n: int, cap: float) -> dict[str, float]:
    """Top N akcií s tickerem, váhy podle investora (součet 1), žádná nad `cap` (přebytek dostanou ostatní)."""
    pick = [p for p in positions if p.get("ticker")][:top_n]
    tot = sum(p["pct"] for p in pick)
    if tot <= 0:
        return {}
    w = {p["ticker"].replace("-", "."): p["pct"] / tot for p in pick}
    for _ in range(10):                                            # rozdělit přebytek nad stropem
        over = {s: v for s, v in w.items() if v > cap + 1e-9}
        if not over:
            break
        extra = sum(v - cap for v in over.values())
        free = {s: v for s, v in w.items() if v < cap - 1e-9}
        if not free:
            w = {s: min(v, cap) for s, v in w.items()}             # všichni na stropu, zbytek hotovost
            break
        fs = sum(free.values())
        w = {s: cap if s in over else v + extra * v / fs for s, v in w.items()}
    return w
