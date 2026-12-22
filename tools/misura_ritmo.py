#!/usr/bin/env python3
"""Misura come rende il ritmo della testa (profilo Party) su brani veri. Sola lettura.

Uso, da qualsiasi cartella:
  python3 tools/misura_ritmo.py              dieci brani presi dalla libreria (/mnt/musica): quadro d'insieme
  python3 tools/misura_ritmo.py 53436 73114  un brano o più, per id di Lyrion: cosa fa il motore colpo per colpo

Servono ffmpeg e, per il quadro d'insieme, la libreria montata in /mnt/musica; per un brano per id
serve Lyrion raggiungibile. Il brano passa in dsp.Analyzer (40 s dal secondo 20) e i fotogrammi
vanno a Head col profilo Party. Per ogni brano stampa: battiti e bpm, cassa, rullante e colpi
forti al minuto, e poi se il bridge ha seguito la griglia (e dopo quanti secondi), lampi di strobo
al minuto, quanti stanno su un colpo forte e quanti colpi forti hanno un accento. Con un brano per
id stampa anche una finestra di dieci secondi colpo per colpo.

Attenzione: l'analizzatore riusa lo stesso oggetto Features, quindi di ogni fotogramma si salva
una copia."""
import array
import os
import subprocess
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wledbridge import dsp, head                       # noqa: E402

SR, HOP, FPS = 22050, 882, 25
DAL_SECONDO, SECONDI = 20, 40          # quadro d'insieme: dal secondo 20 per 40 s
LYRION = os.environ.get("LYRION_URL", "http://your-lyrion-host:9000")    # set LYRION_URL


def analizza(path, dal=30, per=60):
    """Fotogrammi di Features (copie) di un file o di un indirizzo, letti con ffmpeg."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(dal), "-i", path, "-t", str(per),
                          "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"], capture_output=True).stdout
    an = dsp.Analyzer()
    out = []
    for i in range(0, len(raw) - 2 * HOP + 1, 2 * HOP):
        campioni = array.array("h")
        campioni.frombytes(raw[i:i + 2 * HOP])
        f = an.process(campioni)
        out.append(types.SimpleNamespace(**{k: list(f.spec) if k == "spec" else getattr(f, k)
                                            for k in f.__slots__}))
    return out


def tracce(quante=10):
    """Quel numero di brani sparsi nella libreria (solo mp3 e flac, fino a quattro livelli)."""
    trovate = []
    base = "/mnt/musica"
    for cartella in sorted(os.listdir(base)):
        p = os.path.join(base, cartella)
        if not os.path.isdir(p):
            continue
        for root, dirs, files in os.walk(p):
            if root.count(os.sep) - base.count(os.sep) >= 4:
                dirs[:] = []
            for fn in files:
                if fn.lower().endswith((".mp3", ".flac")):
                    trovate.append(os.path.join(root, fn))
            if len(trovate) >= 600:
                break
        if len(trovate) >= 600:
            break
    passo = max(1, len(trovate) // quante)
    return trovate[::passo][:quante]


def misura(feats):
    """Cosa fa il profilo Party su questi fotogrammi (i primi 6 secondi scaldano l'analizzatore)."""
    f0 = 150
    h = head.Head()
    h.profile = "Party"
    white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
    for f in feats[:f0]:
        h.render(f, 0.04)

    def colpo(i):
        return feats[i].onset >= 0.5 or feats[i].kick >= 0.5 or feats[i].snare >= 0.5

    colpi = [i for i in range(f0, len(feats)) if colpo(i) and not colpo(i - 1)]
    lampi, accenti, primo_grid = [], [], None
    prev_w = prev_g = False
    for i in range(f0, len(feats)):
        visti = h.accents
        c = h.render(feats[i], 0.04)
        if h.accents > visti:
            accenti.append(i)
        if h.on_grid and primo_grid is None:
            primo_grid = feats[i].t - feats[f0].t
        w, g = c[white] > 0, c[gold] > 0
        if (w and not prev_w) or (g and not prev_g):
            lampi.append(i)
        prev_w, prev_g = w, g
    minuti = (len(feats) - f0) / float(FPS) / 60.0
    return {
        "griglia": h.on_grid,
        "primo": primo_grid,
        "lampi": len(lampi) / minuti,
        "sul_colpo": sum(1 for i in lampi if any(abs(i - k) <= 1 for k in colpi)) / float(max(1, len(lampi))),
        "colpi": len(colpi) / minuti,
        "con_accento": sum(1 for k in colpi if any(abs(i - k) <= 1 for i in accenti)) / float(max(1, len(colpi))),
        "max_al_secondo": max((sum(1 for i in lampi if s <= i < s + FPS) for s in range(f0, len(feats), 5)), default=0),
    }


def colpi_forti(feats, f0=150):
    """Gli istanti (fotogrammi) in cui cassa, rullante o colpo superano metà forza."""
    forte = lambda i: feats[i].onset >= 0.5 or feats[i].kick >= 0.5 or feats[i].snare >= 0.5   # noqa: E731
    return [i for i in range(f0, len(feats)) if forte(i) and not forte(i - 1)]


def dettaglio(feats, titolo=""):
    """Cosa fa il motore su questo brano, colpo per colpo (i primi 6 secondi scaldano l'analizzatore)."""
    f0 = 150
    minuti = (len(feats) - f0) / float(FPS) / 60.0
    bpm = sorted(f.bpm for f in feats[f0:] if f.bpm > 0)
    print("=== %s: battuti/min %.1f, bpm %.1f, fiducia %.2f" % (
        titolo, sum(1 for f in feats[f0:] if f.beat) / minuti, bpm[len(bpm) // 2] if bpm else 0.0,
        sorted(f.rhythm for f in feats[f0:])[len(feats[f0:]) // 2]))
    for nome, attr in (("cassa", "kick"), ("rullante", "snare"), ("colpo", "onset")):
        n = sum(1 for i in range(f0, len(feats)) if getattr(feats[i], attr) >= 0.5 and getattr(feats[i - 1], attr) < 0.5)
        print("  %-8s %5.1f al minuto" % (nome, n / minuti))
    h = head.Head()
    h.profile = "Party"
    for f in feats[:f0]:
        h.render(f, 0.04)
    white, gold = head.SAT1_STROBE - 1, head.GOLD - 1
    lampi, accenti, primo_grid, fotogrammi = [], [], None, {}
    acceso = False
    for i in range(f0, len(feats)):
        visti = h.accents
        c = h.render(feats[i], 0.04)
        fotogrammi[i] = c
        if h.accents > visti:
            accenti.append(i)
        if h.on_grid and primo_grid is None:
            primo_grid = feats[i].t - feats[f0].t
        if c[white] and not acceso:
            lampi.append(i)
        acceso = bool(c[white])
    forti = colpi_forti(feats, f0)
    sul_colpo = sum(1 for i in lampi if any(abs(i - k) <= 1 for k in forti))
    con_accento = sum(1 for k in forti if any(abs(i - k) <= 1 for i in accenti))
    massimi = max((sum(1 for i in lampi if s <= i < s + FPS) for s in range(f0, len(feats) - FPS, 5)), default=0)
    print("  MOTORE Party: griglia seguita %s (dopo %.1f s) | strobi/min %.1f, su un colpo forte il %.0f%% | "
          "massimo in un secondo %d | accenti/min %.1f | colpi forti con accento %.0f%%" % (
              h.on_grid, primo_grid if primo_grid is not None else -1.0, len(lampi) / minuti,
              100.0 * sul_colpo / max(1, len(lampi)), massimi, len(accenti) / minuti,
              100.0 * con_accento / max(1, len(forti))))
    inizio = f0 + 250
    print("  finestra di 10 s:  t   battito  cassa rullante colpo | strobo")
    for i in range(inizio, min(inizio + 250, len(feats))):
        f = feats[i]
        inizio_strobo = fotogrammi[i][white] and not fotogrammi[i - 1][white]
        if f.onset >= 0.5 or f.kick >= 0.5 or f.snare >= 0.5 or inizio_strobo or fotogrammi[i][gold]:
            print("   %6.2f    %s%d     %.2f   %.2f    %.2f  | %s%s" % (
                f.t, "B" if f.beat else " ", f.beat_pos, f.kick, f.snare, f.onset,
                "BIANCO " if fotogrammi[i][white] else "", "oro" if fotogrammi[i][gold] else ""))


def main(argv=None):
    ids = sys.argv[1:] if argv is None else argv
    if ids:
        for tid in ids:
            try:
                dettaglio(analizza("%s/music/%s/download" % (LYRION, tid), dal=30, per=60), "brano %s" % tid)
            except Exception as e:                       # un brano illeggibile non ferma il resto
                print("ERRORE brano %s: %r" % (tid, e))
        return
    fmt = "%-26s griglia %-5s (dopo %5.1f s) | lampi/min %5.1f, sul colpo %3.0f%%, max in 1 s %d | colpi forti/min %5.1f, con accento %3.0f%%"
    for path in tracce():
        nome = os.path.basename(path)[:26]
        try:
            m = misura(analizza(path, dal=DAL_SECONDO, per=SECONDI))
        except Exception as e:                       # un brano illeggibile non ferma il resto
            print("ERRORE %s: %r" % (nome, e))
            continue
        print(fmt % (nome, m["griglia"], m["primo"] if m["primo"] is not None else -1.0, m["lampi"],
                     100 * m["sul_colpo"], m["max_al_secondo"], m["colpi"], 100 * m["con_accento"]))


if __name__ == "__main__":
    main()
