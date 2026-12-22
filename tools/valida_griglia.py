#!/usr/bin/env python3
"""Confronta sul brano intero la griglia (wledbridge.grid) con il motore in tempo reale
(dsp.Analyzer) e con librosa, su brani veri della libreria. Sola lettura.

Uso (serve un Python con numpy e librosa, per esempio un venv in /tmp: nel bridge librosa
non entra mai):
  python3 tools/valida_griglia.py                 analizza i brani in tools/brani_validazione.txt
  python3 tools/valida_griglia.py --brani 5       solo i primi 5 (per provare)
  python3 tools/valida_griglia.py --json out.json salva anche i risultati grezzi

La lista (19/12/2026, 24 brani) e' stata scelta dal catalogo della libreria (amule MCP,
librarySearch): brani noti che coprono balli regolari, rock, pop italiano e ballate lente.
I percorsi sono relativi a /mnt/musica. --seleziona rifà una scelta a caso scorrendo tutta
la libreria su NFS: lenta, da usare solo se si vuole cambiare lista.
  python3 tools/valida_griglia.py                 li analizza tutti e stampa la tavola
  python3 tools/valida_griglia.py --brani 5       solo i primi 5 (per provare)
  python3 tools/valida_griglia.py --json out.json salva anche i risultati grezzi

Per ogni brano, in una finestra da 10 s fino a 130 s (o alla fine meno 5):
  - tempo: griglia, motore in tempo reale (il valore piu' frequente), librosa
  - battiti: F-measure contro quelli di librosa (toleranza 70 ms) per la griglia e per il
    motore in tempo reale (che parte dal secondo 0, cosi' ha il tempo di riconoscere il tempo)
  - quanti battiti stanno su un colpo rilevato da librosa (onset_detect, 70 ms): la misura
    indipendente da entrambi, perche' i battiti di librosa possono essere decentrati dai colpi
  - rhythm medio del motore in tempo reale e rhythm della griglia
librosa non e' la verita': e' un parere esterno, costruito con la stessa famiglia di algoritmi
(autocorrelazione con preferenza per i 120 BPM, inseguimento dei battiti), ma con spettro
mel e un filtro a particelle al posto della programmazione dinamica.
"""
import argparse
import array
import json
import os
import random
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wledbridge import dsp, grid          # noqa: E402

LIB = "/mnt/musica"
EXCLUDE = ("CARTONI", "VIDEO", "incoming")
EST = (".mp3", ".flac", ".m4a", ".ogg", ".wav", ".wma")
LISTA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brani_validazione.txt")
SEED, N_BRANI = 20261219, 24
DURATA_MIN, DURATA_MAX = 60.0, 420.0
DAL_SECONDO, AL_SECONDO, CODA = 10.0, 130.0, 5.0
SR, HOP_L = 22050, 512
TOLL_MS = 70.0


def brani():
    out = []
    for base, dirs, files in os.walk(LIB):
        dirs[:] = sorted(d for d in dirs if not (base == LIB and d in EXCLUDE))
        for f in files:
            if f.lower().endswith(EST):
                out.append(os.path.relpath(os.path.join(base, f), LIB))
    out.sort()
    return out


def decodi(path):
    """(campioni float32 mono 22050 Hz, durata in secondi)."""
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", os.path.join(LIB, path),
                          "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
    if raw.returncode != 0 or len(raw.stdout) < 8:
        raise RuntimeError("ffmpeg: %s" % raw.stderr.decode("utf-8", "replace").strip()[:200])
    import numpy as np
    y = np.frombuffer(raw.stdout, dtype=np.float32)
    return y, len(y) / float(SR)


def seleziona():
    cands = brani()
    random.Random(SEED).shuffle(cands)
    scelti = []
    for p in cands:
        try:
            _, dur = decodi(p)
        except Exception as e:                              # noqa: BLE001
            print("saltato %s: %s" % (p, e))
            continue
        if DURATA_MIN <= dur <= DURATA_MAX:
            scelti.append(p)
            print("%2d  %6.0f s  %s" % (len(scelti), dur, p))
        if len(scelti) >= N_BRANI:
            break
    with open(LISTA, "w", encoding="utf-8") as f:
        f.write("\n".join(scelti) + "\n")
    print("scritti %d brani in %s" % (len(scelti), LISTA))


def fmeasure(a, b, tol):
    """F-measure dei battiti a contro b (secondi): ogni battito vale se nell'altro elenco
    ne esiste uno entro tol."""
    if not len(a) or not len(b):
        return 0.0
    import numpy as np
    a, b = np.asarray(a), np.asarray(b)
    ok_a = np.abs(a[:, None] - b[None, :]).min(axis=1) <= tol
    ok_b = np.abs(b[:, None] - a[None, :]).min(axis=1) <= tol
    p, r = ok_a.mean(), ok_b.mean()
    return 2.0 * p * r / (p + r) if p + r else 0.0


def stesso_tempo(a, b, toll=0.04):
    """'uguale', 'ottava' (doppio o meta') oppure 'no'."""
    if not a or not b:
        return "no"
    for k in (0, 1, -1, 2, -2):
        if abs(a * 2.0 ** k / b - 1.0) <= toll:
            return "uguale" if k == 0 else "ottava"
    return "no"


def motore_tempo_reale(y, fino):
    """Il motore attuale dal secondo 0: (battiti in secondi, bpm piu' frequente, rhythm medio
    nella finestra)."""
    import numpy as np
    an = dsp.Analyzer(hop=dsp.SR // 25, fps=25)
    hop = dsp.SR // 25
    pcm = (np.clip(y, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    beats, bpms, rhythms = [], [], []
    for i in range(0, int(fino * dsp.SR) * 2 - hop * 2, hop * 2):
        an.process(array.array("h", pcm[i:i + hop * 2]))
        if an.fx.t >= DAL_SECONDO:
            if an.fx.beat:
                beats.append(an.fx.t - hop / float(dsp.SR))   # inizio del fotogramma
            bpms.append(round(an.fx.bpm, 1))
            rhythms.append(an.fx.rhythm)
    freq = {}
    for b in bpms:
        freq[b] = freq.get(b, 0) + 1
    bpm = max(freq, key=freq.get) if freq else 0.0
    return beats, bpm, (sum(rhythms) / len(rhythms) if rhythms else 0.0)


def analizza(path):
    import numpy as np
    import librosa
    y, dur = decodi(path)
    fino = min(AL_SECONDO, dur - CODA)
    t0 = time.time()
    g = grid.analyze(y)
    t_grid = time.time() - t0
    oenv = librosa.onset.onset_strength(y=y, sr=SR, hop_length=HOP_L)
    tempo_l, beats_l = librosa.beat.beat_track(onset_envelope=oenv, sr=SR, hop_length=HOP_L,
                                               start_bpm=120.0, tightness=100.0)
    lib_t = librosa.frames_to_time(np.asarray(beats_l).ravel(), sr=SR, hop_length=HOP_L)
    beats_c, bpm_c, rhythm_c = motore_tempo_reale(y, fino)
    colpi = librosa.onset.onset_detect(onset_envelope=oenv, sr=SR, hop_length=HOP_L, units="time")
    def sul_colpo(ts):                                     # frazione di battiti entro 70 ms da un colpo
        return (sum(1 for b in ts if len(colpi) and float(np.min(np.abs(colpi - b))) <= TOLL_MS / 1000.0)
                / float(len(ts))) if ts else 0.0
    win = lambda ts: [float(t) for t in ts if DAL_SECONDO <= t <= fino]   # noqa: E731
    g_t, l_t, c_t = win(g.beats), win(lib_t), win(beats_c)
    bpm_l = float(np.atleast_1d(tempo_l).ravel()[0])
    on_g, on_c, on_l = sul_colpo(g_t), sul_colpo(c_t), sul_colpo(l_t)
    attesi = (fino - DAL_SECONDO) / g.period if g.period else 0.0
    return {
        "brano": path, "durata": dur, "t_grid": t_grid,
        "bpm_grid": g.bpm, "bpm_librosa": bpm_l, "bpm_motore": bpm_c,
        "tempo_grid": stesso_tempo(g.bpm, bpm_l), "tempo_motore": stesso_tempo(bpm_c, bpm_l),
        "f_grid": fmeasure(g_t, l_t, TOLL_MS / 1000.0), "f_motore": fmeasure(c_t, l_t, TOLL_MS / 1000.0),
        "battiti_grid": len(g_t), "battiti_librosa": len(l_t), "battiti_motore": len(c_t),
        "attesi": attesi,
        "rhythm_grid": g.rhythm, "rhythm_motore": rhythm_c,
        "clarity": g.clarity, "on_rate": g.on_rate,
        "on_grid": on_g, "on_motore": on_c, "on_librosa": on_l,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--seleziona", action="store_true")
    ap.add_argument("--brani", type=int, default=0, help="solo i primi N")
    ap.add_argument("--json", default="")
    a = ap.parse_args(argv)
    if a.seleziona:
        seleziona()
        return 0
    with open(LISTA, encoding="utf-8") as f:
        lista = [l.strip() for l in f if l.strip()]
    if a.brani:
        lista = lista[:a.brani]
    righe = []
    print("%-3s %-6s %-6s %-6s %-7s %-7s %-5s %-5s %-5s %-5s %-5s %s"
          % ("#", "bpmG", "bpmL", "bpmM", "tG", "tM", "onG", "onM", "onL", "FG", "rhG", "brano"))
    for i, p in enumerate(lista, 1):
        try:
            r = analizza(p)
        except Exception as e:                              # noqa: BLE001
            print("%2d  errore su %s: %s" % (i, p, e))
            continue
        righe.append(r)
        print("%2d %6.1f %6.1f %6.1f %-7s %-7s %5.2f %5.2f %5.2f %5.2f %5.2f %s"
              % (i, r["bpm_grid"], r["bpm_librosa"], r["bpm_motore"], r["tempo_grid"],
                 r["tempo_motore"], r["on_grid"], r["on_motore"], r["on_librosa"], r["f_grid"],
                 r["rhythm_grid"], p[-40:]))
        sys.stdout.flush()
    n = float(len(righe)) or 1.0
    def cnt(key, val):
        return sum(1 for r in righe if r[key] == val)
    mean = lambda key: sum(r[key] for r in righe) / n       # noqa: E731
    print("\n%d brani. Tempo come librosa: griglia %d (ottava %d, no %d); motore %d (ottava %d, no %d)"
          % (len(righe), cnt("tempo_grid", "uguale"), cnt("tempo_grid", "ottava"), cnt("tempo_grid", "no"),
             cnt("tempo_motore", "uguale"), cnt("tempo_motore", "ottava"), cnt("tempo_motore", "no")))
    print("Battiti su quelli di librosa (F >= 0.75): griglia %d, motore %d; F medio: griglia %.2f, motore %.2f"
          % (sum(1 for r in righe if r["f_grid"] >= 0.75), sum(1 for r in righe if r["f_motore"] >= 0.75),
             mean("f_grid"), mean("f_motore")))
    print("Battiti su un colpo rilevato da librosa (misura indipendente): griglia %.2f, motore %.2f, librosa stesso %.2f"
          % (mean("on_grid"), mean("on_motore"), mean("on_librosa")))
    print("rhythm medio: griglia %.2f, motore %.2f; analisi griglia: %.2f s al minuto di brano"
          % (mean("rhythm_grid"), mean("rhythm_motore"),
             sum(r["t_grid"] for r in righe) / max(1e-9, sum(r["durata"] for r in righe)) * 60.0))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(righe, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
