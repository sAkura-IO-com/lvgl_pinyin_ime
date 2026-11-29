#!/usr/bin/env python3
r"""Merge third-party Rime dictionaries into this project's raw word list.

The project ships one system dictionary (data/dict/rawdict_utf16_65105_freq.txt,
65 101 lemmas). It deliberately does NOT ship third-party dictionaries: their
licences are not ours to redistribute. This script is the missing link: drop the
dictionaries you are allowed to use into data/dict/thirdparty_dic/ and run

    python tools/import_thirdparty_dict.py

and it will convert + merge them, then regenerate data/dict/dict_pinyin.dat --
which the build embeds into the firmware (LV_PINYIN_IME_EMBED_DICT, the default)
or flashes to the "dict" partition with tools/flash_dict.ps1.

Input formats accepted from data/dict/thirdparty_dic/:

  *.dict.yaml / *.yaml   Rime dictionaries (rime-ice / 雾凇拼音, 万象拼音,
                         白霜拼音, ...). The body is
                             text<TAB>code<TAB>weight      (weight optional)
                         with code = pinyin syllables, tones ("ni3") allowed.
                         YAML headers, comments, import_tables are ignored; every
                         *.dict.yaml in the directory is read, so a split set
                         (8105 + base + others) is picked up as a whole.

  *.txt                  Minimal fallback for hand-made lists:
                             text<TAB>code[<TAB>weight]     one entry per line

What it does:

  1. parses every entry and normalises the pinyin (lower case, tones stripped,
     ü -> v, the same spelling the bundled word list uses: 女 = "nv");
  2. drops what the engine cannot store, and says so: non-Hanzi words, words
     longer than 4 characters, syllable count != character count, syllables
     longer than 6 letters, entries whose pinyin is empty after normalisation;
  3. maps each surviving entry's weight onto the *bundled* frequency
     distribution of the same word length (quantile mapping), so a common
     third-party word does not outrank every built-in word just because the two
     sources use different weight scales;
  4. merges by (word, pinyin): the bundled entry wins, new words are appended;
  5. writes generated/rawdict_merged_utf16.txt (UTF-16LE + BOM, LF) and an
     extended character set generated/valid_utf16_ext.txt (bundled set plus any
     new Hanzi), then runs tools/gen_dict.py --raw ... --valid ... unless
     --no-generate is given.

New characters also need glyphs. With --fonts this script re-runs
tools/gen_charset.py (scoped to the merged word list) and tools/gen_font.py;
without it, the summary tells you the exact command to run.

Usage:
    python tools/import_thirdparty_dict.py                  # convert + merge + build dict
    python tools/import_thirdparty_dict.py --dry-run        # parse/report only
    python tools/import_thirdparty_dict.py --fonts          # also rebuild the fonts
    python tools/import_thirdparty_dict.py --dir C:\dicts\rime-ice\cn_dicts
"""

from __future__ import annotations

import argparse
import collections
import pathlib
import subprocess
import sys

HANZI_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))
SINGLE_CHAR_EXTRA = {0x3007}          # 〇
MAX_WORD_LEN = 4                      # libgooglepinyin stores at most 4 syllables
MAX_SYLLABLE_LEN = 6                  # the builder asserts on longer spellings
DEFAULT_MIN_FREQ = 60.0               # the builder drops multi-char words below this
TONE_DIGITS = str.maketrans("", "", "0123456789")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def is_hanzi(ch: str) -> bool:
    cp = ord(ch)
    if cp in SINGLE_CHAR_EXTRA:
        return True
    return any(lo <= cp <= hi for lo, hi in HANZI_RANGES)


def normalise_syllables(code: str) -> list[str]:
    """'ni3 hao3' -> ['ni', 'hao']; 'lu:4' / 'lü4' -> ['lv']."""
    code = code.replace("ü", "v").replace("Ü", "v").replace("u:", "v")
    syllables: list[str] = []
    for part in code.split():
        part = part.translate(TONE_DIGITS).strip().lower()
        if part:
            syllables.append(part)
    return syllables


def parse_rime_file(path: pathlib.Path) -> list[tuple[str, list[str], float]]:
    """Read one Rime .dict.yaml (or a tab separated .txt) into entries.

    Only lines that carry at least one tab are entries: the YAML header
    (name/version/columns/import_tables/...) and comments never do, which keeps
    this parser independent of which fields a given dictionary declares.
    """
    entries: list[tuple[str, list[str], float]] = []
    text = path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or "\t" not in line:
            continue
        fields = [f.strip() for f in line.split("\t") if f.strip()]
        if len(fields) < 2:
            continue
        word = fields[0]
        syllables = normalise_syllables(fields[1])
        weight = 1.0
        if len(fields) >= 3:
            try:
                weight = float(fields[2].rstrip("%"))
            except ValueError:
                weight = 1.0
        entries.append((word, syllables, weight))
    return entries


def collect_input_files(directory: pathlib.Path) -> list[pathlib.Path]:
    patterns = ("*.dict.yaml", "*.yaml", "*.yml", "*.txt")
    files: list[pathlib.Path] = []
    for pattern in patterns:
        files.extend(sorted(directory.glob(pattern)))
    # Deduplicate while keeping order (a .dict.yaml also matches *.yaml).
    return list(dict.fromkeys(files))


def read_raw_dictionary(path: pathlib.Path) -> list[tuple[str, float, str, list[str]]]:
    """Parse the bundled raw word list: 词条 词频 标记 音节..."""
    text = path.read_bytes().decode("utf-16-le")
    if text.startswith("\ufeff"):
        text = text[1:]
    rows: list[tuple[str, float, str, list[str]]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split(" ")
        if len(parts) < 2:
            continue
        word = parts[0]
        try:
            freq = float(parts[1])
        except ValueError:
            continue
        flag = parts[2] if len(parts) >= 3 else "0"
        syllables = [p for p in parts[3:] if p]
        rows.append((word, freq, flag, syllables))
    return rows


def read_valid_set(path: pathlib.Path) -> list[str]:
    text = path.read_bytes().decode("utf-16-le")
    if text.startswith("\ufeff"):
        text = text[1:]
    return [c for c in text if not c.isspace()]


# --------------------------------------------------------------------------- #
# Weight mapping
# --------------------------------------------------------------------------- #

def frequency_for(quantile: float, sorted_base: list[float]) -> float:
    """Pick the bundled frequency at @p quantile (0..1) of this word length."""
    idx = int(round(quantile * (len(sorted_base) - 1)))
    idx = max(0, min(len(sorted_base) - 1, idx))
    return sorted_base[idx]


def toolchain_python(root: pathlib.Path) -> str:
    """The interpreter that has fonttools / pypinyin, for gen_charset / gen_font.

    The importer itself only needs the standard library, so it is usually started
    with the system Python; the font tools are installed in tools/venv.
    """
    for candidate in (root / "tools" / "venv" / "Scripts" / "python.exe",
                      root / "tools" / "venv" / "bin" / "python"):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def main() -> int:
    # Rare characters from a third-party dictionary must not crash the summary on
    # a legacy console code page (Windows GBK, for instance): replace instead.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    root = pathlib.Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=str(root / "data" / "dict" / "thirdparty_dic"),
                    help="directory holding the third-party dictionaries")
    ap.add_argument("--base", default=str(root / "data" / "dict" / "rawdict_utf16_65105_freq.txt"),
                    help="bundled raw word list to merge into")
    ap.add_argument("--valid", default=str(root / "data" / "dict" / "valid_utf16.txt"),
                    help="bundled allowed-output character set")
    ap.add_argument("--out-raw", default=str(root / "generated" / "rawdict_merged_utf16.txt"),
                    help="merged word list (UTF-16LE + BOM)")
    ap.add_argument("--out-valid", default=str(root / "generated" / "valid_utf16_ext.txt"),
                    help="character set extended with the new words' Hanzi")
    ap.add_argument("--min-freq", type=float, default=DEFAULT_MIN_FREQ,
                    help="floor for multi-character words (the engine drops them below 60)")
    ap.add_argument("--no-generate", action="store_true",
                    help="only write the merged files; do not run tools/gen_dict.py")
    ap.add_argument("--fonts", action="store_true",
                    help="force regenerating the IME fonts (automatic when new Hanzi appear)")
    ap.add_argument("--no-fonts", action="store_true",
                    help="never regenerate the fonts, even if new Hanzi were added")
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and report, write nothing")
    args = ap.parse_args()

    src_dir = pathlib.Path(args.dir)
    if not src_dir.is_dir():
        print(f"error: not a directory: {src_dir}", file=sys.stderr)
        return 1
    print(f"third-party directory : {src_dir}")

    files = collect_input_files(src_dir)
    if not files:
        print("no dictionary found (*.dict.yaml / *.yaml / *.txt).")
        print("Put the dictionaries you may use into")
        print(f"  {src_dir}")
        print("see the README.md in that directory; nothing was changed.")
        return 0

    # ---- parse ---------------------------------------------------------- #
    entries: dict[tuple[str, str], tuple[list[str], float]] = {}
    dropped = collections.Counter()
    per_file = collections.Counter()
    for path in files:
        try:
            parsed = parse_rime_file(path)
        except OSError as exc:
            print(f"warning: cannot read {path}: {exc}", file=sys.stderr)
            continue
        if not parsed:
            print(f"note: no entries in {path.name} (header only?)")
            continue
        kept = 0
        for word, syllables, weight in parsed:
            if not all(is_hanzi(c) for c in word):
                dropped["not Hanzi (Latin/digit/symbol)"] += 1
                continue
            if len(word) > MAX_WORD_LEN:
                dropped[f"longer than {MAX_WORD_LEN} characters"] += 1
                continue
            if len(syllables) != len(word):
                dropped["syllable count != character count"] += 1
                continue
            if any(len(s) > MAX_SYLLABLE_LEN or not s.isalpha() for s in syllables):
                dropped["unusable syllable"] += 1
                continue
            key = (word, " ".join(syllables))
            previous = entries.get(key)
            if previous is None or weight > previous[1]:
                entries[key] = (syllables, weight)
            kept += 1
        per_file[path.name] = kept

    for name, count in per_file.items():
        print(f"  {name:32s} {count:8d} entries kept")
    print(f"unique (word, pinyin) pairs: {len(entries)}")

    if not entries:
        print("nothing usable in these files; no change.")
        return 0

    # ---- merge with the bundled list ------------------------------------ #
    base_rows = read_raw_dictionary(pathlib.Path(args.base))
    base_index: dict[tuple[str, str], int] = {}
    base_by_len: dict[int, list[float]] = collections.defaultdict(list)
    for row in base_rows:
        word, freq, _flag, syllables = row
        base_index[(word, " ".join(syllables))] = len(base_index)
        base_by_len[len(word)].append(freq)
    for freqs in base_by_len.values():
        freqs.sort()
    print(f"bundled lemmas       : {len(base_rows)}")

    # Quantile-map each third-party weight onto the bundled frequencies of the
    # same word length. Without this the two scales (Rime 1..100 vs bundled
    # 100..4 800 000) would put every imported word on the first page.
    by_len: dict[int, list[tuple[str, list[str], float]]] = collections.defaultdict(list)
    for (word, _code), (syllables, weight) in entries.items():
        by_len[len(word)].append((word, syllables, weight))

    merged = list(base_rows)
    new_words: list[tuple[str, float, list[str]]] = []
    for length, items in sorted(by_len.items()):
        items.sort(key=lambda it: (it[2], it[0]))      # ascending weight
        reference = base_by_len.get(length)
        if not reference:
            reference = sorted(f for freqs in base_by_len.values() for f in freqs)
        # Midpoint quantile: a lone imported word lands on the median frequency of
        # its length group instead of the very bottom (0 / (n-1) would be 0 for
        # n == 1, which made every single imported word rare).
        for position, (word, syllables, _weight) in enumerate(items):
            if (word, " ".join(syllables)) in base_index:
                continue                                # bundled entry wins
            freq = frequency_for((position + 0.5) / len(items), reference)
            if len(word) > 1:
                freq = max(freq, args.min_freq)
            new_words.append((word, freq, syllables))

    for word, freq, syllables in new_words:
        merged.append((word, freq, "0", syllables))
    print(f"new lemmas added     : {len(new_words)}")
    if dropped:
        print("entries the engine cannot store (skipped):")
        for reason, count in dropped.most_common():
            print(f"  {reason:42s} {count:8d}")

    # ---- write ---------------------------------------------------------- #
    if args.dry_run:
        print("dry run: nothing written")
        return 0

    raw_path = pathlib.Path(args.out_raw)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f"{word} {freq:.10g} {flag}" + ("" if not syllables else " " + " ".join(syllables)) + "\n"
        for word, freq, flag, syllables in merged
    )
    raw_path.write_bytes("\ufeff".encode("utf-16-le") + body.encode("utf-16-le"))
    print(f"merged word list     : {raw_path} ({raw_path.stat().st_size} bytes, "
          f"{len(merged)} lemmas)")

    valid = read_valid_set(pathlib.Path(args.valid))
    known = set(valid)
    added_chars = sorted({c for word in new_words for c in word[0] if c not in known})
    valid_path = pathlib.Path(args.out_valid)
    valid_path.parent.mkdir(parents=True, exist_ok=True)
    valid_path.write_bytes("\ufeff".encode("utf-16-le") +
                           "".join(known | set(added_chars)).encode("utf-16-le"))
    if added_chars:
        print(f"new Hanzi            : {len(added_chars)} -> {''.join(added_chars[:40])}"
              + (" ..." if len(added_chars) > 40 else ""))

    if args.no_generate:
        print("skipped dictionary generation (--no-generate); run:")
        print(f"  python tools/gen_dict.py --raw {raw_path} --valid {valid_path}")
        return 0

    # ---- regenerate the dictionary the firmware uses -------------------- #
    dict_path = root / "data" / "dict" / "dict_pinyin.dat"
    previous_size = dict_path.stat().st_size if dict_path.exists() else 0
    sys.stdout.flush()          # the builder writes straight to the terminal
    gen = subprocess.run([sys.executable, str(root / "tools" / "gen_dict.py"),
                          "--raw", str(raw_path), "--valid", str(valid_path)],
                         cwd=str(root))
    if gen.returncode != 0:
        print("error: tools/gen_dict.py failed; the dictionary was NOT replaced",
              file=sys.stderr)
        return gen.returncode

    if dict_path.exists():
        size = dict_path.stat().st_size
        delta = f", {size - previous_size:+d} bytes vs before" if previous_size else ""
        print(f"firmware dictionary  : {dict_path} ({size} bytes{delta})")
        print("build it in with:  idf.py build   (LV_PINYIN_IME_EMBED_DICT, default on)")
        print("or flash the partition:  tools\\flash_dict.ps1 -Port COM5 -Dict")

    # New Hanzi need glyphs or the candidates draw the missing-glyph box, so the
    # font rebuild is automatic in that case. --no-fonts keeps it manual (slow
    # machines / CI without Node.js), --fonts forces it even without new Hanzi.
    want_fonts = (args.fonts or bool(added_chars)) and not args.no_fonts
    if want_fonts:
        py = toolchain_python(root)
        print("regenerating the font charset + fonts (this takes a few minutes)...", flush=True)
        charset_cmd = [py, str(root / "tools" / "gen_charset.py"),
                       "--extra-scan", str(raw_path), "--valid-scan", str(valid_path)]
        if subprocess.run(charset_cmd, cwd=str(root)).returncode != 0:
            print("error: tools/gen_charset.py failed", file=sys.stderr)
            return 1
        if subprocess.run([py, str(root / "tools" / "gen_font.py")],
                          cwd=str(root)).returncode != 0:
            print("error: tools/gen_font.py failed", file=sys.stderr)
            return 1
    elif added_chars:
        py = toolchain_python(root)
        print("note: the new Hanzi have no glyph yet. Rebuild the fonts with:")
        print(f"  {py} tools/gen_charset.py --extra-scan {raw_path} --valid-scan {valid_path}")
        print(f"  {py} tools/gen_font.py")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
