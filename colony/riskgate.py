"""KONTROLA RIZIKA pro celou kolonii (podle /trader-risk a /trader-budget z balíku trader-skill).

Každý nákup kteréhokoli bota (i simulovaný short Stína a DEX nákupy Degena) projde těmito pravidly,
než se pošle. Pravidla se nedají obejít - když objednávka nesedí, ZMENŠÍ se, a když by vyšla
pod minimum, ZABLOKUJE se a v událostech je důvod.

  1. Žádná páka ani sázky "obráceně přes páku": pákové a inverzní ETF jsou zakázané.
  2. Jeden coin / jedna akcie max 25 % peněženky bota (po nákupu).
  3. Jeden coin / jedna akcie max 25 % celé kolonie (všichni boti dohromady - sdílí jeden účet).
  4. V peněžence zůstane aspoň 5 % hotovosti (rezerva na skluz a poplatky).
Výjimka z bodů 2-4: široké fondy a "hotovost" (ETF na celý trh, dluhopisy, zlato) - ty jsou samy
rozložené do stovek firem, portfolio je drží záměrně ve velkém.

Zapíná ji živá kolonie (ACTIVE = RiskGate(...)). V testech a v dlouhodobém testu je vypnutá (None),
aby se výsledky starých testů nezměnily.
"""
from __future__ import annotations

from . import config

POS_CAP = 0.25           # max podíl jednoho symbolu v peněžence bota
COLONY_CAP = 0.25        # max podíl jednoho symbolu v celé kolonii
CASH_BUFFER = 0.05       # kolik hotovosti v peněžence musí zůstat

# široké fondy a hotovost - rozložené samy o sobě (Portfolio, Kompas, Sokol, Spořič)
FUNDS = {"ITOT", "VTI", "VOO", "SPY", "IVV", "QQQ", "QQQM", "DIA", "IWM", "VEA", "VWO", "IEFA", "IEMG", "VGT", "XLK",
         "XLRE", "VNQ", "DBC", "PDBC", "GLD", "IAU", "TLT", "IEF", "VGLT", "VGIT", "SHV", "BIL", "SGOV", "IBIT"}
# páka a inverzní ETF (denně se přenastavují, dlouhodobě ztrácí; "bez páky" podle trader-skill)
BLOCKED = {"TQQQ", "SQQQ", "SPXL", "SPXS", "UPRO", "SPXU", "SOXL", "SOXS", "TNA", "TZA", "UDOW", "SDOW",
           "LABU", "LABD", "FAS", "FAZ", "TECL", "TECS", "UVXY", "SVXY", "SH", "PSQ", "DOG", "BITX", "SBIT"}

ACTIVE = None            # živá kolonie sem dá RiskGate; None = kontrola vypnutá


def lot_value(w, symbol) -> float:
    lot = w.lots.get(symbol)
    if not lot:
        return 0.0
    return lot.qty * (w.last_prices.get(symbol) or lot.entry)


class RiskGate:
    def __init__(self, wallets_fn, notify=None):
        self.wallets_fn = wallets_fn            # -> seznam živých peněženek (kvůli limitu na celou kolonii)
        self.notify = notify or (lambda msg: None)
        self._told: set = set()

    def allow(self, w, symbol: str, usd: float) -> tuple[float, str]:
        """Vrátí (kolik smí koupit v $, důvod zmenšení/zablokování nebo "")."""
        base = symbol.split("·")[0].upper()
        if base in BLOCKED:
            return 0.0, f"kontrola rizika: {symbol} je pákové/inverzní ETF (páka zakázaná)"
        if base in FUNDS:
            return usd, ""
        notes = []
        eq = max(w.equity(), 1e-9)

        def cap(room, note):
            nonlocal usd
            if usd > room:
                usd = max(room, 0.0)
                notes.append(note)

        cap(POS_CAP * eq - lot_value(w, symbol), f"max {POS_CAP:.0%} peněženky v jednom symbolu")
        others = [x for x in (self.wallets_fn() or []) if x.status != "DEAD"]
        if others:
            col_eq = sum(x.equity() for x in others)
            cap(COLONY_CAP * col_eq - sum(lot_value(x, symbol) for x in others),
                f"max {COLONY_CAP:.0%} kolonie v jednom symbolu")
        fee = 1 + w.costs["fee"] + w.costs["slip"]
        cap((w.cash - CASH_BUFFER * eq) / fee, f"rezerva {CASH_BUFFER:.0%} hotovosti")
        why = ("kontrola rizika: " + ", ".join(notes)) if notes else ""
        if usd < config.MIN_ORDER_USD:
            return 0.0, why or "kontrola rizika: příliš malá objednávka"
        return usd, why

    def check(self, w, symbol: str, usd: float) -> float:
        """allow() + oznámení (jednou denně na bota a symbol), vrátí povolenou částku."""
        ok, why = self.allow(w, symbol, usd)
        if why:
            key = (w.name, symbol, why, w.day)
            if key not in self._told:
                self._told.add(key)
                act = "zablokovala" if ok <= 0 else f"zmenšila z ${usd:.0f} na ${ok:.0f}"
                self.notify(f"🛡️ {w.name}: {why.split(': ', 1)[-1]} - nákup {symbol} {act}")
        return ok


def gate(w, symbol: str, usd: float) -> float:
    """Pro boty a exekutor: povolená částka. Kontroluje jen peněženky živé kolonie
    (testy a dlouhodobý test mají vlastní peněženky -> beze změny)."""
    if ACTIVE and any(x is w for x in (ACTIVE.wallets_fn() or [])):
        return ACTIVE.check(w, symbol, usd)
    return usd
