"""
Check rag.retrieve() against the 100 benchmark questions without calling Ollama.

A question counts as a hit when any retrieved chunk comes from one of the
expected knowledge files.

Usage:
    python3 finetune/data/eval_retrieval.py          # summary + misses
    python3 finetune/data/eval_retrieval.py --all    # every question
"""

import argparse
import csv
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
sys.path.insert(0, ROOT)

import rag  # noqa: E402

QUESTIONS_CSV = os.path.join(os.path.dirname(__file__), 'questions.csv')

ADM, REG, GRD, CAL = 'admissions.md', 'registration.md', 'grades.md', 'calendar.md'
FIN, ADV, CMP, LIB = 'financial-aid.md', 'advising.md', 'campus.md', 'library.md'
ABT, SVC, TEC, GRC = 'about.md', 'student-services.md', 'technology.md', 'graduation-careers.md'

EXPECTED = {
    **{i: {ADM} for i in range(1, 11)},
    **{i: {REG} for i in range(11, 20)},
    20: {REG, TEC},
    **{i: {GRD} for i in range(21, 26)},
    26: {GRD, ADV, TEC},
    **{i: {GRD} for i in range(27, 31)},
    31: {CAL}, 32: {CAL}, 33: {CAL},
    34: {CAL, REG}, 35: {CAL, REG}, 36: {CAL, REG},
    37: {CAL, REG}, 38: {CAL}, 39: {CAL}, 40: {CAL, REG},
    **{i: {FIN} for i in range(41, 51)},
    **{i: {ADV} for i in range(51, 61)},
    55: {ADV, GRD, GRC},
    61: {ABT}, 62: {CMP}, 63: {LIB, CMP}, 64: {LIB}, 65: {LIB, CMP},
    66: {CMP}, 67: {CMP}, 68: {CMP}, 69: {CMP}, 70: {ABT},
    **{i: {SVC} for i in range(71, 81)},
    76: {SVC, 'dining.md'},
    **{i: {TEC} for i in range(81, 91)},
    89: {TEC, FIN}, 90: {TEC, REG},
    **{i: {GRC} for i in range(91, 97)},
    92: {GRC, CAL},
    97: {GRC, GRD},
    98: {CAL},
    99: {ABT},
    100: {CAL},
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--all', action='store_true', help='print every question')
    args = parser.parse_args()

    with open(QUESTIONS_CSV, encoding='utf-8-sig') as f:
        questions = list(csv.DictReader(f))

    top1 = hits = empty = 0
    for row in questions:
        qid = int(row['id'])
        chunks = rag.retrieve(row['question'])
        sources = [c['source'] for c in chunks]
        expected = EXPECTED.get(qid, set())
        hit = bool(expected & set(sources))
        hits += hit
        top1 += bool(sources) and sources[0] in expected
        empty += not chunks
        if args.all or not hit:
            mark = 'ok  ' if hit else 'MISS'
            titles = ' | '.join(f"{c['source']}: {c['title'][:40]}" for c in chunks) or '(none)'
            print(f"{mark} {qid:3} {row['question'][:70]}\n          -> {titles}")

    n = len(questions)
    print(f'\nhit@{rag.MAX_CHUNKS}: {hits}/{n}   top-1: {top1}/{n}   no context: {empty}/{n}')


if __name__ == '__main__':
    main()
