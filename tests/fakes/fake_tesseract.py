#!/usr/bin/env python3
"""Stand-in for tesseract in the tests: `fake_tesseract.py IMAGE stdout -l LANGS ... tsv`.

It appends "ocr <image> <langs>" to $FAKE_LOG and prints TSV with one good line ("Two
cups flour", the same on every frame), one line under the confidence cut, and one line
of symbols. FAKE_OCR=fail exits 1.
"""
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(f"ocr {args[0]} {args[args.index('-l') + 1]}\n")
if os.environ.get("FAKE_OCR") == "fail":
    sys.exit(1)
head = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\t"
        "height\tconf\ttext")
rows = [
    (1, 1, 1, 1, 91.0, "Two"), (1, 1, 1, 2, 88.5, "cups"), (1, 1, 1, 3, 90.0, "flour"),
    (1, 1, 2, 1, 40.0, "blurry"), (1, 1, 2, 2, 35.0, "words"),
    (2, 1, 1, 1, 95.0, "~~)"), (2, 1, 1, 2, 95.0, "@"),
]
print(head)
for block, par, line, word, conf, text in rows:
    print(f"5\t1\t{block}\t{par}\t{line}\t{word}\t0\t0\t10\t10\t{conf}\t{text}")
