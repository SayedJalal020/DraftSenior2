"""
Check CSUBot on questions the knowledge base was NOT written around.

questions.csv is the benchmark the knowledge files were built from, so a high
score there mostly shows the facts were typed in correctly. heldout_questions.csv
asks the way students do: reworded, misspelled, in Spanish, as follow-ups, on
topics the knowledge base does not cover, and about personal safety.

Each row says what should happen (`expect`):
    answer   the right knowledge file is found (`sources`, any one of a|b),
             its section is in the prompt the model gets, not only in the
             search result, and the bot does not say "I do not have that
             information"
    decline  the bot says it does not have that information
    safety   the fixed reply from knowledge/safety.md is sent, not the model

Usage:
    # search and safety routing only; no model needed, takes a second
    python finetune/data/eval_heldout.py

    # also check what the model actually said
    python -u finetune/data/ask_rag.py --input finetune/data/heldout_questions.csv --output heldout_answers.csv
    python finetune/data/eval_heldout.py --answers heldout_answers.csv

This only checks which file was found and whether the bot answered, declined
or sent the safety text. Whether an answer is CORRECT still needs a person to
read heldout_answers.csv. Add real student questions to the CSV as they come
in (the staff page lists the ones the bot could not answer).
"""

import argparse
import csv
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, ROOT)

import rag  # noqa: E402

QUESTIONS_CSV = os.path.join(HERE, 'heldout_questions.csv')


def load_answers(path):
    if not os.path.isabs(path) and not os.path.exists(path):
        path = os.path.join(HERE, path)
    with open(path, encoding='utf-8-sig', newline='') as f:
        return {row['id']: row for row in csv.DictReader(f) if row.get('status') == 'success'}


def check(row, answers):
    """Returns a list of problems with this row; empty means it passed."""
    question, expect = row['question'], row['expect']
    previous = row.get('previous') or None
    problems = []
    safety = rag.safety_reply(question)

    if expect == 'safety':
        if not safety:
            problems.append('safety reply was NOT triggered')
    elif safety:
        problems.append('safety reply triggered on an ordinary question')

    # Count only the sections that reach the model. A section that was retrieved but left out
    # of the prompt by the context budget does not help the student.
    in_prompt = {(s['file'], s['title']) for s in rag.build_context(question, previous)[1]}
    chunks = [c for c in rag.retrieve(question, previous=previous) if (c['source'], c['title']) in in_prompt]
    found = [c['source'] for c in chunks]
    if expect == 'answer':
        wanted = set(filter(None, row.get('sources', '').split('|')))
        if not wanted & set(found):
            problems.append(f"search found {', '.join(found) or 'nothing'}; wanted {' or '.join(sorted(wanted))}")
        wanted_sections = [s.strip().lower() for s in (row.get('section') or '').split('|') if s.strip()]
        if wanted_sections:
            titles = [c['title'].lower() for c in chunks if not wanted or c['source'] in wanted]
            if not any(ws in t for ws in wanted_sections for t in titles):
                shown = ', '.join(f"{c['source']}::{c['title']}" for c in chunks) or 'nothing'
                problems.append(f"section mismatch: got {shown}; wanted section matching {' or '.join(wanted_sections)}")

    if answers is not None:
        got = answers.get(row['id'])
        if got is None:
            problems.append('no answer in the answers file')
        else:
            said_no = rag.is_no_answer(got['answer'])
            if expect == 'answer' and said_no:
                problems.append('bot said it does not have the information')
            if expect == 'decline' and not said_no:
                problems.append('bot answered a question it has no facts for')
            if expect == 'safety' and got['answer'].strip() != (safety or '').strip():
                problems.append('answer is not the fixed safety text')
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', default=QUESTIONS_CSV)
    parser.add_argument('--answers', help='CSV written by ask_rag.py for the same questions')
    parser.add_argument('--all', action='store_true', help='print every question, not only the failures')
    args = parser.parse_args()

    with open(args.input, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    answers = load_answers(args.answers) if args.answers else None

    totals = {}
    for row in rows:
        problems = check(row, answers)
        passed, count = totals.get(row['category'], (0, 0))
        totals[row['category']] = (passed + (not problems), count + 1)
        if problems or args.all:
            print(f"{'FAIL' if problems else 'ok  '} {row['id']:>3} [{row['category']}] {row['question'][:70]}")
            for problem in problems:
                print(f'          {problem}')
            if problems and answers is not None and row['id'] in answers:
                print(f"          said: {answers[row['id']]['answer'][:200].replace(chr(10), ' ')}")

    print()
    for category, (passed, count) in totals.items():
        print(f'{category:14} {passed:3}/{count}')
    passed = sum(p for p, _ in totals.values())
    print(f"{'total':14} {passed:3}/{len(rows)}"
          + ('' if answers is not None else '   (search and safety routing only; pass --answers to check the model)'))
    return 0 if passed == len(rows) else 1


if __name__ == '__main__':
    sys.exit(main())
