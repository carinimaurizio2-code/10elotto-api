#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scraper 10eLotto SERALE per GitHub Actions (versione corretta).

Novita' rispetto alla versione precedente:
- Gira SEMPRE (anche domenica/mercoledi mattina): cosi' il recupero del giorno dopo funziona.
- Scarica tutte le fonti e le confronta: una data nuova entra solo se confermata da
  almeno 2 fonti concordi, oppure se la da' Lottologia (stessa regola del programma).
- Corregge una data degli ultimi 15 giorni solo se >= 2 fonti concordano su numeri diversi.
- Allarme (run rosso + mail) se manca l'ultima estrazione attesa, sia la sera sia la mattina dopo.
- LAST_RUN.txt scritto almeno una volta al giorno (stato OK / IN_ATTESA / IN_RITARDO).
- Ritenta 1 volta ogni fonte; segnala chiaramente HTTP 403/429 (sito che blocca GitHub)
  e il caso "pagina scaricata ma 0 estrazioni lette" (parser da rivedere).
"""

import csv
import os
import re
import sys
import time
import signal
from datetime import datetime, timedelta, time as dtime

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# --- WATCHDOG: uccide lo script se supera i 3 minuti ---
def _watchdog(signum, frame):
    print("!!! TIMEOUT GLOBALE: lo script ha superato i 3 minuti. Uscita forzata.", flush=True)
    sys.exit(1)

try:
    signal.signal(signal.SIGALRM, _watchdog)
    signal.alarm(180)
except (AttributeError, ValueError):
    pass

# --- CONFIGURAZIONE ---
TZ = ZoneInfo("Europe/Rome")
GIORNI_ESTRAZIONE = (1, 3, 4, 5)          # weekday(): mar, gio, ven, sab
ORA_ESTRAZIONE_MIN = 20 * 60 + 5          # 20:05
ORA_ALLARME = dtime(21, 30)               # dopo questa ora l'estrazione deve esserci
FINESTRA_ALLARME_ORE = 18                 # l'allarme resta attivo fino alla mattina dopo
GIORNI_CORREZIONE = 15                    # le correzioni sono ammesse solo sulle ultime 15 giorni

CSV_PATH = "data/archivio_serale.csv"
LAST_RUN_PATH = "data/LAST_RUN.txt"
CAMPI = ["Data", "Concorso", "Numeri", "Oro", "DoppioOro"]

FESTIVITA_FISSE = {
    "01/01", "06/01", "25/04", "01/05", "02/06",
    "15/08", "01/11", "08/12", "25/12", "26/12"
}

FONTI = [
    {"nome": "Lottologia",         "url": "https://www.lottologia.com/10elotto/estrazioni/",                        "parser": "lottologia"},
    {"nome": "EstrazioneDelLotto", "url": "https://www.estrazionedellotto.it/10elotto/ultime-estrazioni-10elotto",  "parser": "edl"},
    {"nome": "10elotto5",          "url": "https://www.10elotto5.it/10elotto-serale/",                              "parser": "dieci5"},
]

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"),
    "Accept-Language": "it-IT,it;q=0.9",
}

MESI_FULL = {"gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5,
             "giugno": 6, "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10,
             "novembre": 11, "dicembre": 12}
MESI_ABBR = {"gen": 1, "feb": 2, "mar": 3, "apr": 4, "mag": 5, "giu": 6,
             "lug": 7, "ago": 8, "set": 9, "ott": 10, "nov": 11, "dic": 12}


def log(msg):
    print(f"[{datetime.now(TZ):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def pulisci_html(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.extract()
    return re.sub(r"\s+", " ", soup.get_text(separator=" ")).strip()


def split_doppio(raw, oro, numeri):
    raw = raw.strip()
    if len(raw) == 4:
        d = int(raw[2:4])
        return d if d in numeri else None
    if len(raw) == 3:
        c1, c2 = int(raw[:1]), int(raw[1:])
        c3, c4 = int(raw[:2]), int(raw[2:])
        if c1 == oro and c2 in numeri: return c2
        if c3 == oro and c4 in numeri: return c4
        return None
    if len(raw) == 2:
        d = int(raw)
        return d if d in numeri else None
    return None


def valida(numeri, oro, doppio):
    if len(numeri) != 20 or len(set(numeri)) != 20: return False
    if any(n < 1 or n > 90 for n in numeri): return False
    if not (1 <= oro <= 90 and oro in numeri): return False
    if not (1 <= doppio <= 90 and doppio in numeri): return False
    s = sorted(numeri)
    run = best = 1
    for i in range(1, 20):
        run = run + 1 if s[i] == s[i - 1] + 1 else 1
        best = max(best, run)
    if best >= 10: return False
    if not (500 <= sum(s) <= 1350): return False
    return True


# ---------------------------------------------------------------------------
# PARSERS (invariati)
# ---------------------------------------------------------------------------
def parse_lottologia(html):
    testo = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    testo = re.sub(r"<style[\s\S]*?</style>", " ", testo, flags=re.I)
    testo = re.sub(r"<[^>]+>", " ", testo).replace("&nbsp;", " ")
    testo = re.sub(r"\s+", " ", testo)
    rx = re.compile(r"\b(\d{1,2})\s+(Gen|Feb|Mar|Apr|Mag|Giu|Lug|Ago|Set|Ott|Nov|Dic)\.?\s+(\d{4})\b", re.I)
    ms = list(rx.finditer(testo))
    out, visti = [], set()
    for i, m in enumerate(ms):
        try:
            g = int(m.group(1)); me = MESI_ABBR[m.group(2).lower()[:3]]; a = int(m.group(3))
            fine = ms[i + 1].start() if i + 1 < len(ms) else len(testo)
            blocco = testo[m.end():fine]
            low = blocco.lower()
            i_num = low.find("numeri"); i_dop = low.find("doppio oro")
            if i_num < 0 or i_dop < 0: continue
            i_oro = low.find("oro", i_num)
            if i_oro < 0 or i_oro >= i_dop: continue
            i_ext = low.find("extra", i_dop)
            fine_dop = i_ext if i_ext >= 0 else len(blocco)
            c_num = "".join(c for c in blocco[i_num + 6:i_oro] if c.isdigit())[:40]
            c_oro = "".join(c for c in blocco[i_oro + 3:i_dop] if c.isdigit())
            c_dop = "".join(c for c in blocco[i_dop + 10:fine_dop] if c.isdigit())
            if len(c_num) < 40: continue
            numeri = [int(c_num[p:p + 2]) for p in range(0, 40, 2)]
            oro = int(c_oro[:2]) if len(c_oro) >= 2 else numeri[0]
            doppio = split_doppio(c_dop, oro, numeri) if c_dop else numeri[1]
            if doppio is None: continue
            if not valida(numeri, oro, doppio): continue
            k = f"{g:02d}/{me:02d}/{a}"
            if k in visti: continue
            visti.add(k)
            out.append((datetime(a, me, g, 20, 0), numeri, oro, doppio))
        except Exception: continue
    return out


def parse_edl(html):
    testo = pulisci_html(html)
    rx = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
    ms = list(rx.finditer(testo))
    out, visti = [], set()
    for i, m in enumerate(ms):
        try:
            g, me, a = map(int, m.groups())
            if a < 2009: continue
            blocco = testo[m.end(): ms[i + 1].start() if i + 1 < len(ms) else len(testo)]
            ix = blocco.lower().find("extra")
            if ix >= 0: blocco = blocco[:ix]
            mo = re.search(r"numero\s+oro\s+(\d{1,2})", blocco, re.I)
            md = re.search(r"doppio\s+oro\s+(\d{2,4})", blocco, re.I)
            nums = [int(x) for x in re.findall(r"\b([1-9]|[1-8]\d|90)\b", blocco)]
            unici = list(dict.fromkeys(nums))
            if len(unici) < 20: continue
            n20 = unici[:20]
            oro = int(mo.group(1)) if mo else n20[0]
            doppio = split_doppio(md.group(1), oro, n20) if md else n20[1]
            if doppio is None or not valida(n20, oro, doppio): continue
            k = f"{g:02d}/{me:02d}/{a}"
            if k in visti: continue
            visti.add(k)
            out.append((datetime(a, me, g, 20, 0), n20, oro, doppio))
        except Exception: continue
    return out


def parse_dieci5(html):
    testo = pulisci_html(html)
    rx = re.compile(r"Estrazione\s+10eLotto\s+Serale\s+del\s+(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", re.I)
    ms = list(rx.finditer(testo))
    out, visti = [], set()
    for i, m in enumerate(ms):
        try:
            g = int(m.group(1)); me = MESI_FULL.get(m.group(2).lower()); a = int(m.group(3))
            if not me: continue
            blocco = testo[m.end(): ms[i + 1].start() if i + 1 < len(ms) else len(testo)]
            ix = blocco.upper().find("EXTRA")
            if ix >= 0: blocco = blocco[:ix]
            nums = [int(x) for x in re.findall(r"\b([1-9]|[1-8]\d|90)\b", blocco)]
            if len(nums) < 22: continue
            n20, oro, doppio = nums[:20], nums[20], nums[21]
            if not valida(n20, oro, doppio): continue
            k = f"{g:02d}/{me:02d}/{a}"
            if k in visti: continue
            visti.add(k)
            out.append((datetime(a, me, g, 20, 0), n20, oro, doppio))
        except Exception: continue
    return out


PARSERS = {"lottologia": parse_lottologia, "edl": parse_edl, "dieci5": parse_dieci5}


# ---------------------------------------------------------------------------
# GESTIONE CSV
# ---------------------------------------------------------------------------
def carica_archivio():
    archivio = {}
    if os.path.exists(CSV_PATH):
        try:
            with open(CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f, delimiter=";"):
                    if row.get("Data"):
                        archivio[row["Data"].split()[0]] = row
        except Exception as e:
            log(f"Errore lettura archivio esistente: {e}")
    return archivio


def salva_archivio(archivio):
    os.makedirs(os.path.dirname(CSV_PATH), exist_ok=True)
    tmp = CSV_PATH + ".tmp"

    def chiave_ordine(r):
        try: return datetime.strptime(r["Data"], "%d/%m/%Y %H:%M")
        except ValueError: return datetime.strptime(r["Data"].split()[0], "%d/%m/%Y")

    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPI, delimiter=";")
        w.writeheader()
        w.writerows(sorted(archivio.values(), key=chiave_ordine))
    os.replace(tmp, CSV_PATH)
    log(f"Archivio salvato in {CSV_PATH}")


def chiave_numeri_riga(row):
    try:
        return tuple(sorted(int(x) for x in row["Numeri"].split()))
    except Exception:
        return None


def _data_riga(chiave):
    try:
        return datetime.strptime(chiave, "%d/%m/%Y")
    except ValueError:
        return None


def concorso_progressivo(archivio, d):
    """Numero di concorso = progressivo nell'anno (1 = prima estrazione dell'anno).
    Si parte dal concorso dell'estrazione precedente dello stesso anno + 1: cosi' resta
    corretto anche se nell'archivio manca qualche data."""
    precedenti = []
    for k, r in archivio.items():
        dr = _data_riga(k)
        if dr is not None and dr.year == d.year and dr.date() < d.date():
            precedenti.append((dr, r))
    if not precedenti:
        return 1
    ultimo = max(precedenti, key=lambda x: x[0])[1]
    try:
        return int(ultimo["Concorso"]) + 1
    except (ValueError, KeyError, TypeError):
        return len(precedenti) + 1


def correggi_concorsi(archivio):
    """Le righe create dalla vecchia versione avevano Concorso = giorno dell'anno
    (es. 332 per il 28/11). Un concorso reale e' sempre < giorno dell'anno, quindi
    l'uguaglianza identifica con certezza le righe sbagliate: le rinumera in ordine di data.
    Ritorna quante righe sono state corrette."""
    righe = []
    for k, r in archivio.items():
        dr = _data_riga(k)
        if dr is not None:
            righe.append((dr, k, r))
    righe.sort(key=lambda x: x[0])
    corrette = 0
    ultimo_per_anno = {}
    for dr, k, r in righe:
        anno = dr.year
        try:
            attuale = int(r.get("Concorso", ""))
        except ValueError:
            attuale = None
        if attuale is not None and attuale == dr.timetuple().tm_yday:
            nuovo = ultimo_per_anno[anno] + 1 if anno in ultimo_per_anno else 1
            r["Concorso"] = str(nuovo)
            corrette += 1
            attuale = nuovo
        if attuale is not None:
            ultimo_per_anno[anno] = attuale
    return corrette


# ---------------------------------------------------------------------------
# LOGICA DATE
# ---------------------------------------------------------------------------
def ultima_attesa(ora):
    """Data dell'ultima estrazione serale gia' dovuta (dopo le 20:05), saltando giorni senza estrazione."""
    d = ora.date()
    if ora.hour * 60 + ora.minute < ORA_ESTRAZIONE_MIN:
        d -= timedelta(days=1)
    for _ in range(8):
        if d.weekday() in GIORNI_ESTRAZIONE and d.strftime("%d/%m") not in FESTIVITA_FISSE:
            return d
        d -= timedelta(days=1)
    return d


def scarica(fonte):
    """Scarica una pagina con 1 nuovo tentativo. Restituisce il testo oppure None."""
    for tentativo in (1, 2):
        try:
            resp = requests.get(fonte["url"], headers=HEADERS, timeout=10)
            if resp.status_code == 200:
                return resp.text
            extra = " (il sito blocca l'accesso da GitHub)" if resp.status_code in (403, 429) else ""
            log(f"   Errore HTTP {resp.status_code}{extra}")
            if resp.status_code in (403, 404):
                return None
        except requests.exceptions.RequestException as e:
            log(f"   Errore rete (tentativo {tentativo}): {e}")
        if tentativo == 1:
            time.sleep(3)
    return None


def raccogli(ora):
    """Scarica tutte le fonti. Ritorna {data 'dd/mm/YYYY': {nome_fonte: (d, numeri, oro, doppio)}}."""
    per_data = {}
    minuti = ora.hour * 60 + ora.minute
    limite_recente = (ora - timedelta(days=GIORNI_CORREZIONE)).date()
    fonti_ok = 0
    for fonte in FONTI:
        nome = fonte["nome"]
        log(f"-> Download da {nome}...")
        html = scarica(fonte)
        if html is None:
            log(f"   {nome}: NON raggiungibile.")
            continue
        try:
            dati = PARSERS[fonte["parser"]](html)
        except Exception as e:
            log(f"   {nome}: errore parsing: {e}")
            dati = []
        if not dati:
            log(f"   ATTENZIONE {nome}: pagina scaricata ma 0 estrazioni lette: il parser potrebbe non funzionare piu'.")
            continue
        fonti_ok += 1
        ultima = max(d for d, _, _, _ in dati)
        log(f"   {nome}: {len(dati)} estrazioni valide, ultima {ultima:%d/%m/%Y}.")
        for d, numeri, oro, doppio in dati:
            if d.date() > ora.date():
                continue
            if d.date() == ora.date() and minuti < ORA_ESTRAZIONE_MIN:
                continue
            # i siti "secondari" mostrano solo lo storico recente: si usano solo le ultime settimane
            if fonte["parser"] != "lottologia" and d.date() < limite_recente:
                continue
            per_data.setdefault(d.strftime("%d/%m/%Y"), {})[nome] = (d, numeri, oro, doppio)
    log(f"Fonti utilizzabili: {fonti_ok}/{len(FONTI)}")
    return per_data


def decidi(per_fonte):
    """Raggruppa le fonti per numeri uguali. Ritorna (record, nomi_concordi, discordanza)."""
    gruppi = {}
    for nome, rec in per_fonte.items():
        gruppi.setdefault(tuple(sorted(rec[1])), []).append(nome)
    ordinati = sorted(gruppi.items(), key=lambda kv: (len(kv[1]), "Lottologia" in kv[1]), reverse=True)
    _, nomi = ordinati[0]
    ordine = [f["nome"] for f in FONTI]
    nomi_ord = sorted(nomi, key=lambda n: ordine.index(n))
    return per_fonte[nomi_ord[0]], nomi_ord, len(ordinati) > 1


# ---------------------------------------------------------------------------
# LAST_RUN
# ---------------------------------------------------------------------------
def leggi_last_run():
    dati = {}
    try:
        with open(LAST_RUN_PATH, "r", encoding="utf-8") as f:
            for riga in f:
                if "=" in riga:
                    k, v = riga.strip().split("=", 1)
                    dati[k] = v
    except Exception:
        pass
    return dati


def scrivi_last_run(ora, archivio, nuove, corrette, atteso, stato):
    try:
        ultima = max(archivio.keys(), key=lambda k: datetime.strptime(k, "%d/%m/%Y"))
    except ValueError:
        ultima = "-"
    os.makedirs(os.path.dirname(LAST_RUN_PATH), exist_ok=True)
    with open(LAST_RUN_PATH, "w", encoding="utf-8") as f:
        f.write(f"ora_italia={ora:%Y-%m-%d %H:%M:%S}\n")
        f.write(f"controllo={ora:%Y-%m-%d}\n")
        f.write(f"righe={len(archivio)}\n")
        f.write(f"nuove={nuove}\n")
        f.write(f"corrette={corrette}\n")
        f.write(f"ultima={ultima}\n")
        f.write(f"atteso={atteso:%d/%m/%Y}\n")
        f.write(f"stato={stato}\n")
    log(f"LAST_RUN.txt aggiornato (stato {stato}).")


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------
def main():
    ora = datetime.now(TZ)
    atteso = ultima_attesa(ora)
    atteso_str = atteso.strftime("%d/%m/%Y")
    limite_corr = (ora - timedelta(days=GIORNI_CORREZIONE)).date()

    log(f"Avvio: oggi {ora:%d/%m/%Y %H:%M} | ultima estrazione attesa: {atteso_str}")

    archivio = carica_archivio()
    log(f"Archivio caricato: {len(archivio)} righe.")
    if not archivio:
        log("!!! ARCHIVIO VUOTO O ILLEGGIBILE: mi fermo per non sovrascrivere i dati.")
        sys.exit(1)

    rinumerate = correggi_concorsi(archivio)
    if rinumerate:
        log(f"Corretti {rinumerate} numeri di concorso (erano il giorno dell'anno).")

    per_data = raccogli(ora)

    nuove = corrette = 0
    for k in sorted(per_data, key=lambda s: datetime.strptime(s, "%d/%m/%Y")):
        rec, nomi, discordanza = decidi(per_data[k])
        d, numeri, oro, doppio = rec
        confermata = len(nomi) >= 2 or "Lottologia" in nomi

        if discordanza:
            log(f"   DISCREPANZA {k}: le fonti non concordano; prevale {'+'.join(nomi)}.")

        if k not in archivio:
            if not confermata:
                log(f"   {k}: vista solo da {nomi[0]} (non confermata): NON aggiunta.")
                continue
            archivio[k] = {
                "Data": d.strftime("%d/%m/%Y %H:%M"),
                "Concorso": str(concorso_progressivo(archivio, d)),
                "Numeri": " ".join(f"{n:02d}" for n in numeri),
                "Oro": str(oro),
                "DoppioOro": str(doppio),
            }
            nuove += 1
            log(f"   [+] Aggiunta estrazione del {k} (fonti: {'+'.join(nomi)})")
        else:
            esistente = chiave_numeri_riga(archivio[k])
            if esistente is not None and esistente != tuple(sorted(numeri)):
                if len(nomi) >= 2 and d.date() >= limite_corr:
                    archivio[k]["Numeri"] = " ".join(f"{n:02d}" for n in numeri)
                    archivio[k]["Oro"] = str(oro)
                    archivio[k]["DoppioOro"] = str(doppio)
                    corrette += 1
                    log(f"   [~] CORRETTA estrazione del {k}: confermata da {'+'.join(nomi)}")
                else:
                    log(f"   {k}: numeri diversi da quelli in archivio ma non confermati da 2 fonti: archivio NON modificato.")

    if nuove or corrette or rinumerate:
        salva_archivio(archivio)
        log(f"Aggiornamento completato: +{nuove} nuove, {corrette} corrette.")
    else:
        log("Nessuna novita'.")

    # --- stato e allarme ---
    limite_allarme = datetime.combine(atteso, ORA_ALLARME, tzinfo=TZ)
    presente = atteso_str in archivio
    if presente:
        stato = "OK"
    elif ora < limite_allarme:
        stato = "IN_ATTESA"
    else:
        stato = "IN_RITARDO"

    prec = leggi_last_run()
    if nuove or corrette or prec.get("controllo") != f"{ora:%Y-%m-%d}" or prec.get("stato") != stato:
        try:
            scrivi_last_run(ora, archivio, nuove, corrette, atteso, stato)
        except Exception as e:
            log(f"LAST_RUN non scritto: {e}")

    if not presente and limite_allarme <= ora < limite_allarme + timedelta(hours=FINESTRA_ALLARME_ORE):
        log(f"!!! ALLARME: manca l'estrazione del {atteso_str} (ora {ora:%H:%M}).")
        log("!!! Le fonti potrebbero essere down, bloccate o cambiate. Controllare i log sopra.")
        sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()
