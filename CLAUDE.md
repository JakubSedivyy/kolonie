# Kolonie obchodních botů – pokyny pro Clauda

Majitel: Jakub (píše česky, neformálně). Odpovídej česky, srozumitelně, bez žargonu.

## Jak to běží
- Server Hetzner 2.29.158.122 spouští kolonii (`run.py`, služba `colony`) 24/7 na **papírovém** účtu Alpaca.
- Server každých 15 min stáhne větev `main` (`deploy/sync.sh`). Nasadí ji jen když projdou testy
  `python tests/test_colony.py`, jinak zůstane na staré verzi.
- Jednou za hodinu server nahraje do větve `reports` složku `reports/`:
  `stav.txt` (živé výsledky botů), `obchody.json` (obchody, křivky, události), `lab.txt`/`lab.json`
  (laboratoř), `chyby.txt` (chyby z logu), `sync.log` (nasazování).
  Čti: `git fetch origin reports && git show origin/reports:reports/stav.txt`.
- Laboratoř `lab.py` běží na serveru každých 6 h (walk-forward 60/30 dní).
  Jednou denně přidá do `lab.txt` i DLOUHODOBÝ TEST (`colony/longtest.py`): Kompas, Lev, Sokol, Spořič na ~6 letech
  denní historie vs. držení S&P 500. Dlouhodobé boty hodnoť hlavně podle něj (živě obchodují málo).
- VÍCELETÝ TEST (`colony/multiyear.py`, od 21. 11. 2026 na přání Jakuba): Orbit, Trendy, Vlna, Medvěd na ~5 letech
  po čtvrtletích, poctivý walk-forward (nastavení jen z minulosti). Běží po kouscích uvnitř laboratoře (max 2 h/běh,
  postup v `state/multiyear.json`), přepočet 1× týdně. Prošel -> lab.json dostane nejodolnější nastavení; neprošel -> varování.
  Výsledek na konci `lab.txt`. Od 22. 11. v něm je i Stín (`lab.MULTIYEAR_ONLY`, přehrání `colony/shadowtest.py`).
- V dlouhodobém testu jsou od 22. 11. i dva kandidáti, kteří ŽIVĚ NEOBCHODUJÍ: Lev-50 (Lev na 50 největších firmách
  ke konci 2021 - bez zkreslení dnešními hvězdami) a Želva (týdenní trend BTC/ETH). Do kolonie jen když projdou (pravidlo 7).
- KOPÍRÁCI (od 1. 12. 2026 na přání Jakuba, nápad z balíku trader-skill): Kopírák (Buffett/Berkshire), Kopírák-Ackman,
  Kopírák-Akre kopírují top 10 akcií z čtvrtletních hlášení 13F (SEC) v den jejich zveřejnění. `colony/copycat.py`,
  převzatý rozbor 13F v `colony/vendor/trader_copycat` (MIT). JEN v dlouhodobém testu (pravidlo 7), živě neobchodují.
  Hlášení se ukládají do `state/13f-*.json`; SEC chce User-Agent s e-mailem (`SEC_USER_AGENT` v .env, jinak obecný).
- KONTROLA RIZIKA CELÉ KOLONIE (od 1. 12. 2026 na přání Jakuba, podle /trader-risk + /trader-budget): `colony/riskgate.py`.
  Každý nákup (Executor.enter/add, Stín a klony, Degen II) projde: páka/inverzní ETF zakázané, max 25 % peněženky
  i max 25 % celé kolonie v jednom symbolu, 5 % hotovosti v peněžence. Široké fondy/hotovost (`riskgate.FUNDS`) výjimkou.
  Objednávku zmenší, pod minimem zablokuje, důvod jde do událostí (🛡️). Jen živá kolonie (testy/dlouhodobý test beze změny).
- KLONY STÍNA (od 29. 11. 2026 na přání Jakuba, výjimka z pravidla 7 - jen simulace): Stín Opatrný (menší riziko,
  max 2 pozice), Stín Rychlý (těsnější stop, drží max 24 h), Stín Velký (jen BTC/ETH/SOL... bez meme coinů).
  `colony/agents/shadow.py` (`SHADOW_CLONES`), jdou i do víceletého testu (`lab.MULTIYEAR_ONLY`). Jakub byl upozorněn,
  že Stín v pětiletém testu prodělal 99,9 % a vydělává jen při pádu krypta. Ostatní boti zůstávají.
- SPOLEČNÉ PORTFOLIO (od 29. 11. 2026 na přání Jakuba, `PortfolioAgent` ve `strategies.py`): jádro 50 % ITOT (jen v trendu,
  jinak SHV), rotace 30 % (3 nejsilnější ETF jako Kompas, jiné značky), pojistka 20 % IAU+VGIT, brzda při velkém kolísání,
  dorovnání při odchylce > 4 body (částečné prodeje `Executor.reduce` / `trim`). Je v dlouhodobém testu; do živé kolonie
  se zapojí SAMO, až projde pravidlem 7 (`Colony.check_portfolio`, `longtest.rule7`), peněženka vznikne až v den zapojení.
  Lhůta na zisk 90 dní jako ostatní dlouhodobí. Symboly se nesmí krýt s ostatními boty (společný účet).
  Od 30. 11. 2026 (Jakub): kapitál $50 000 (`PortfolioAgent.capital`, starou peněženku dorovnal vklad `Colony.fund_portfolio`)
  a 35 % VÝBĚR VELKÝCH FIREM podle průzkumu Clauda (`research_picks`: MSFT, GOOG, NVDA, META, AMZN, V, JPM, XOM, JNJ,
  stejným dílem); zbytek pravidla ve stejném poměru. Výběr nejde poctivě testovat zpětně -> v dlouhodobém testu je vypnutý.
  Portfolio smí koupit akcii, kterou drží jiný bot (`may_share`, jen nákupy). Plán se počítá hned (`plan_portfolio`).
  Od 1. 12. 2026 večer (Jakub: "ať je to jak ETF, fakt akcie těch největších firem na světě"): živě režim GIGANTI -
  15 největších firem světa obchodovatelných v USA (`PortfolioAgent.giants`, tržní hodnota k 1. 12.), váhy podle tržní
  hodnoty posunuté o pohyb ceny (jako indexový fond), bez trendu, brzdy a stop-lossu; staré ETF a výběr firem prodá.
  Dlouhodobý test dál testuje původní pravidla (`pf.giants = {}`) - dnešní giganti zpětně = pohled do budoucnosti.
  Seznam gigantů a tržní hodnoty aktualizuj zhruba čtvrtletně (kdo vypadl z top 15).
  Od 7. 12. 2026 (Jakub): k gigantům BITCOIN pevně 10 % přes ETF IBIT (`PortfolioAgent.btc/w_btc`), giganti dostanou zbytek.
  IBIT drží i Spořič (sdílení přes `may_share`). 5% rezerva hotovosti z kontroly rizika zůstává (Jakub 7. 12.), jen se na
  dashboardu neukazuje. Řádky tabulky na stránce Portfolio jdou rozkliknout -> graf ceny (`/api/candles?bot=Portfolio`).
  Hranice smrti zůstává $800 (absolutně) - u $50 000 prakticky nedosažitelná; změna jen se souhlasem Jakuba.
- DASHBOARD (od 29. 11. nový vzhled "terminál", IBM Plex, vlastní SVG grafy + Lightweight Charts; barvy botů pevné sloty `BOT_SLOT`,
  ověřené validátorem) má 4 stránky: Stíny / Ostatní boti / Portfolio / Výzkum (klávesy 1-4). VÝZKUM (`colony/research.py`, každé ~2 h ve vlákně):
  trhy, sektory, zlato/dluhopisy, krypto (Alpaca), velké firmy, ekonomika z FRED, zprávy z RSS a "body k zamyšlení"
  (pravidla, ne doporučení; žádný bot podle nich neobchoduje). Textová verze v `reports/vyzkum.txt`.
- `stav.txt` končí řádkem SROVNÁNÍ S TRHEM (kolonie vs. jen držet S&P 500 a bitcoin od startu).
- Vyřazení boti: `config.RETIRED` (Memec, Lovec od 16. 11. 2026; Šeptač, Kapitán, Věštec od 21. 11. 2026; Orbit, Trendy, Vlna, Medvěd
  od 22. 11. 2026 po pětiletém testu - vše na přání Jakuba). Laboratoř vyřazené boty neladí (`lab.active_variants()`).

## Pravidla (nikdy neporušit)
1. **Nikdy nepřepínej na reálné peníze** (`TRADING_MODE=live`, `I_UNDERSTAND_REAL_MONEY`), ani to nenavrhuj
   bez výslovné žádosti Jakuba v chatu.
2. Nikdy necommituj klíče, hesla ani `.env`. Server je má jen lokálně.
3. Před každým pushem do `main` spusť `python tests/test_colony.py` – všechny testy musí projít.
   Nová logika = nový test.
4. Změny dělej malé a vysvětlitelné. Do commit zprávy napiš česky co a proč.
5. Nepřeceňuj výsledky: pár dní papíru je statisticky málo. Při hodnocení uváděj počet obchodů.
6. Pravidla přežití (smrt pod $800, 30 dní bez zisku; dlouhodobí Kompas/Lev/Sokol/Spořič 90 dní - Jakub schválil
   16. 11. 2026, `config.PROFIT_DEADLINE_BY_BOT`) neměň bez souhlasu Jakuba. Mrtvé boty nevzkřišuj
   bez jeho souhlasu (16. 10. sám požádal o vzkříšení Degena -> Degen II, původní je na hřbitově).

7. **Žádný nový bot bez víceletého testu** (Jakub souhlasil 22. 11. 2026): nový bot smí obchodovat (i na papíře)
   až když v dlouhodobém nebo víceletém testu na ~5 letech vydělá a nemá horší propad než držení S&P 500
   (u krypta než držení bitcoinu). Krátké výsledky z papíru nestačí.

## Denní kontrola (naplánovaná úloha)
1. Přečti `reports/stav.txt`, `chyby.txt`, `sync.log`, `lab.txt`, `vyzkum.txt` (chyby zdrojů na konci), `kronika.txt` (stínové obchody: jak by dopadly
   nekoupené signály - ukazuje, které filtry pomáhají a které škodí) a `pamet.json` (co se boti naučili -
   `colony/memory.py`; když paměť něco zakazuje opakovaně, zvaž úpravu strategie přímo v kódu).
2. Oprav chyby z logu (výpadky zdrojů, výjimky).
3. U botů s dostatkem obchodů (≥ 10) hledej, proč prodělávají; uprav parametry/logiku, ověř backtestem
   (`python backtest.py --days 60` potřebuje Alpaca klíče – v cloudu nejsou, takže spoléhej na testy
   a na laboratoř na serveru).
4. Pushni do `main`, napiš Jakubovi krátké shrnutí (co boti dělali, co se změnilo).
