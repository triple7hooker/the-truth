#!/usr/bin/env python3
"""Build data/thetruth.db (SQLite) from the three source JSON files.

The original app.py loaded kjv.json (14 MB), rv1909.json (13 MB) and
strongs.json (3.3 MB) fully into RAM and built large in-memory indexes at
startup, which blew past Render Free's 512 MB limit. This script moves all
of that data into a single SQLite database that the app queries per
request instead:

  books        (lang, bi, name, n_chapters)          -- 66 rows per language
  verses       (lang, bi, ch, vs, text, segments)    -- one row per verse;
                 `segments` is the verse's [[word, strong], ...] list as
                 compact JSON, exactly as in the source files
  tokens       (lang, token, bi, ch, vs)             -- inverted index for
                 keyword search / guide retrieval: one row per distinct
                 word_key() token in a verse
  strong_refs  (strong, bi, ch, vs)                  -- KJV verses containing
                 a Strong's number (de-duplicated, canonical order)
  word_strongs (lang, word, strong, cnt, seq)        -- per-language counts
                 of word -> Strong's number; `seq` records first-occurrence
                 order so ORDER BY cnt DESC, seq ASC reproduces
                 Counter.most_common() tie-breaking exactly
  strongs      (num, entry)                          -- Strong's dictionary;
                 `entry` is the original JSON object for that number

The indexing logic here mirrors the original app's startup index build
step for step (same scan order, same word_key(), same norm_strong()) so
query results are identical to the in-memory version.

Run:  ./venv/bin/python build_db.py     (stdlib only; safe to re-run)
"""
import json
import re
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
DB_PATH = DATA / "thetruth.db"

# --- copied verbatim from app.py so tokenisation matches exactly ---------
WORD_STRIP = re.compile(r"[^\wáéíóúüñà-ÿ'-]", re.UNICODE)


def word_key(w):
    return WORD_STRIP.sub("", w.lower()).strip("'-")


def norm_strong(s):
    if not s:
        return None
    return s[0] + str(int(s[1:]))


def verse_text(segments):
    return " ".join(w for w, _ in segments)


# Spanish book names: the app hard-codes these (the RV1909 file's own names
# are abbreviations like "GEN"), so the database stores the same list.
BOOKS_ES = [
    "Génesis", "Éxodo", "Levítico", "Números", "Deuteronomio", "Josué",
    "Jueces", "Rut", "1 Samuel", "2 Samuel", "1 Reyes", "2 Reyes",
    "1 Crónicas", "2 Crónicas", "Esdras", "Nehemías", "Ester", "Job",
    "Salmos", "Proverbios", "Eclesiastés", "Cantares", "Isaías", "Jeremías",
    "Lamentaciones", "Ezequiel", "Daniel", "Oseas", "Joel", "Amós", "Abdías",
    "Jonás", "Miqueas", "Nahúm", "Habacuc", "Sofonías", "Hageo", "Zacarías",
    "Malaquías", "Mateo", "Marcos", "Lucas", "Juan", "Hechos", "Romanos",
    "1 Corintios", "2 Corintios", "Gálatas", "Efesios", "Filipenses",
    "Colosenses", "1 Tesalonicenses", "2 Tesalonicenses", "1 Timoteo",
    "2 Timoteo", "Tito", "Filemón", "Hebreos", "Santiago", "1 Pedro",
    "2 Pedro", "1 Juan", "2 Juan", "3 Juan", "Judas", "Apocalipsis",
]

SCHEMA = """
DROP TABLE IF EXISTS books;
DROP TABLE IF EXISTS verses;
DROP TABLE IF EXISTS tokens;
DROP TABLE IF EXISTS strong_refs;
DROP TABLE IF EXISTS word_strongs;
DROP TABLE IF EXISTS strongs;
CREATE TABLE books (
    lang TEXT NOT NULL, bi INTEGER NOT NULL, name TEXT NOT NULL,
    n_chapters INTEGER NOT NULL,
    PRIMARY KEY (lang, bi)
) WITHOUT ROWID;
CREATE TABLE verses (
    lang TEXT NOT NULL, bi INTEGER NOT NULL, ch INTEGER NOT NULL,
    vs INTEGER NOT NULL, text TEXT NOT NULL, segments TEXT NOT NULL,
    PRIMARY KEY (lang, bi, ch, vs)
) WITHOUT ROWID;
CREATE TABLE tokens (
    lang TEXT NOT NULL, token TEXT NOT NULL, bi INTEGER NOT NULL,
    ch INTEGER NOT NULL, vs INTEGER NOT NULL,
    PRIMARY KEY (lang, token, bi, ch, vs)
) WITHOUT ROWID;
CREATE TABLE strong_refs (
    strong TEXT NOT NULL, bi INTEGER NOT NULL, ch INTEGER NOT NULL,
    vs INTEGER NOT NULL,
    PRIMARY KEY (strong, bi, ch, vs)
) WITHOUT ROWID;
CREATE TABLE word_strongs (
    lang TEXT NOT NULL, word TEXT NOT NULL, strong TEXT NOT NULL,
    cnt INTEGER NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY (lang, word, strong)
) WITHOUT ROWID;
CREATE TABLE strongs (
    num TEXT PRIMARY KEY, entry TEXT NOT NULL
) WITHOUT ROWID;
"""


def main():
    kjv = json.loads((DATA / "kjv.json").read_text(encoding="utf-8"))
    rv = json.loads((DATA / "rv1909.json").read_text(encoding="utf-8"))
    strongs = json.loads((DATA / "strongs.json").read_text(encoding="utf-8"))
    bibles = {"en": kjv, "es": rv}
    names = {"en": [b["name"] for b in kjv], "es": BOOKS_ES}

    if DB_PATH.exists():
        DB_PATH.unlink()
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.executescript(SCHEMA)

    cur.executemany(
        "INSERT INTO strongs (num, entry) VALUES (?, ?)",
        [(num, json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
         for num, entry in strongs.items()],
    )

    for lang, bible in bibles.items():
        # word -> {strong: [count, first_seq]} in original scan order
        word_strongs = {}
        seq = 0
        strong_refs = set()
        for bi, book in enumerate(bible, start=1):
            cur.execute(
                "INSERT INTO books (lang, bi, name, n_chapters) VALUES (?, ?, ?, ?)",
                (lang, bi, names[lang][bi - 1], len(book["chapters"])),
            )
            for ci, chapter in enumerate(book["chapters"], start=1):
                for vi, segments in enumerate(chapter, start=1):
                    text = verse_text(segments)
                    cur.execute(
                        "INSERT INTO verses (lang, bi, ch, vs, text, segments)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (lang, bi, ci, vi, text,
                         json.dumps(segments, ensure_ascii=False,
                                    separators=(",", ":"))),
                    )
                    toks = set()
                    for w, s in segments:
                        k = word_key(w)
                        if k:
                            toks.add(k)
                            if s:
                                ns = norm_strong(s)
                                pair = word_strongs.setdefault(k, {})
                                if ns in pair:
                                    pair[ns][0] += 1
                                else:
                                    pair[ns] = [1, seq]
                                    seq += 1
                        if lang == "en" and s:
                            strong_refs.add((norm_strong(s), bi, ci, vi))
                    cur.executemany(
                        "INSERT INTO tokens (lang, token, bi, ch, vs)"
                        " VALUES (?, ?, ?, ?, ?)",
                        [(lang, tok, bi, ci, vi) for tok in toks],
                    )
        cur.executemany(
            "INSERT INTO word_strongs (lang, word, strong, cnt, seq)"
            " VALUES (?, ?, ?, ?, ?)",
            [(lang, word, strong, cnt, first_seq)
             for word, per in word_strongs.items()
             for strong, (cnt, first_seq) in per.items()],
        )
        if strong_refs:
            cur.executemany(
                "INSERT INTO strong_refs (strong, bi, ch, vs) VALUES (?, ?, ?, ?)",
                sorted(strong_refs),
            )

    con.commit()
    cur.execute("VACUUM")
    con.commit()
    for table in ("books", "verses", "tokens", "strong_refs",
                  "word_strongs", "strongs"):
        n = cur.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"{table}: {n} rows")
    con.close()
    print(f"wrote {DB_PATH} ({DB_PATH.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
