"""
Grade CSUBot benchmark answers against key facts from official csub.edu pages.

Each question lists groups of phrases. An answer passes when it contains at
least one phrase from every group (case-insensitive). This is a keyword check,
not a human review: it catches missing or wrong facts, not tone or extra text.

Usage:
    python3 finetune/data/grade_answers.py finetune/benchmark-results/*.csv
    python3 finetune/data/grade_answers.py rag_after_8b.csv --fails
"""

import argparse
import csv
import os

HERE = os.path.dirname(__file__)

NO_INFO = ('do not have that information', "don't have that information",
           'do not have information', "don't have information")

FACTS = {
    1: [['2.5'], ['a-g', 'a–g', '15-unit', '15 unit']],
    2: [['2.0']],
    3: [['cal state apply', 'calstate.edu/apply']],
    4: [['mycsub', 'my.csub']],
    5: [['august 31', 'aug 31', 'july 1']],
    6: [['passport'], ['toefl', 'ielts', 'english proficiency'], ['bank', 'financial']],
    7: [['intent to enroll']],
    8: [['nursing']],
    9: [['campustours', 'campus tours']],
    10: [['admissions@csub.edu', '654-3036', 'office of admissions', 'admissions office']],
    11: [['enrollment', 'add'], ['mycsub']],
    12: [['enrollment appointment']],
    13: [['waitlist', 'wait list']],
    14: [['prerequisite'], ['night']],
    15: [['census']],
    16: [['hold'], ['mycsub', 'student center']],
    17: [['instructor', 'department']],
    18: [['class search', 'search for classes', 'class schedule']],
    19: [['swap', 'edit', 'drop']],
    20: [['advisor', 'registrar', 'records', '654-2147', 'department']],
    21: [['120']],
    22: [['2.0']],
    23: [['passing', 'pass']],
    24: [['c-']],
    25: [['catalog']],
    26: [['academic requirements']],
    27: [['incomplete'], ['withdraw'], ['remaining', 'complete the', 'finish']],
    28: [['forgiveness', 'replace'], ['16']],
    29: [['advisor']],
    30: [['yes', 'double']],
    31: [['august 24']],
    32: [['december 7', 'december 15']],
    33: [['december 9'], ['15']],
    34: [['september 2']],
    35: [['september 21']],
    36: [['november 13']],
    37: [['october 26']],
    38: [['january 25']],
    39: [['csub.edu/calendars', 'academic calendar']],
    40: [['winter'], ['summer'], ['extended', 'calendars']],
    41: [['3,419', '3419']],
    42: [['249', 'student association'], ['health']],
    43: [['471']],
    44: [['fafsa'], ['007993', 'dream act', 'cadaa', 'march 2']],
    45: [['need'], ['interest']],
    46: [['10 days', 'august 17']],
    47: [['accept', 'award'], ['mycsub']],
    48: [['to do', 'to-do', 'finaid@csub.edu', '654-3016', 'financial aid office']],
    49: [['scholarship universe', 'scholarshipuniverse']],
    50: [['mycsub', 'installment'], ['$33', '33 ', '$500', 'payment plan']],
    51: [['mycsub', 'find my advisor']],
    52: [['runner connect', 'runnerconnect']],
    53: [['science iii', 'science 3', 'math tutoring center', 'mathematics tutoring center']],
    54: [['writing resource center', 'wrc']],
    55: [['advisor'], ['academic requirements', 'runner connect']],
    56: [['faculty advisor'], ['mycsub', 'sciencecenter@csub.edu']],
    57: [['notice'], ['advisor', 'intervention', 'workshop']],
    58: [['tutor']],
    59: [['parchment']],
    60: [['instructor', 'professor'], ['chair']],
    61: [['9001 stockdale']],
    62: [['campusmap', 'campus map']],
    63: [['hill', 'tallest', 'student union']],
    64: [['8:00 am', '8 am', '8:00'], ['10:00 pm', '10 pm']],
    65: [['libcal', 'book a study room', 'reserve']],
    66: [['bookstore']],
    67: [['mycampuspermit', '$93', '93']],
    68: [['daily permit', 'daily parking', '$6']],
    69: [['runner market', 'runner cafe', 'runner café']],
    70: [['lancaster'], ['43909']],
    71: [['654-2394', 'student health']],
    72: [['counseling center'], ['654-3366']],
    73: [['caen', '654-3360']],
    74: [['nest', 'pantry']],
    75: [['housing portal', 'csub.edu/housing', 'housing@csub.edu']],
    76: [['meal plan'], ['2,720', '2720', 'meal-plans']],
    77: [['runner involve', 'runnersync', 'studentorg']],
    78: [['recreation center', 'src']],
    79: [['runnerpass', 'service center', '654-help', '4357', 'eaccounts']],
    80: [['911'], ['2111']],
    81: [['register', 'registration', 'enroll'], ['grades', 'financial aid', 'pay']],
    82: [['myid']],
    83: [['netid'], ['accesscsub', 'canvas']],
    84: [['service center', '654-help', '4357', 'servicecenter@csub.edu']],
    85: [['eduroam']],
    86: [['office 365', 'microsoft 365', 'o365', 'outlook']],
    87: [['@csub.edu'], ['netid']],
    88: [['mycsub'], ['grades']],
    89: [['finances'], ['mycsub']],
    90: [['errors found', 'error message', '654-2147', 'hold']],
    91: [['apply for graduation'], ['70']],
    92: [['july 3']],
    93: [['application'], ['rsvp', 'eligible']],
    94: [['ceremony'], ['degree']],
    95: [['handshake']],
    96: [['resume'], ['interview']],
    97: [['120'], ['not', 'no', 'cannot', "can't"]],
    98: [['academic calendar', 'final exam schedule'], ['instructor', 'professor']],
    99: [['cannot', "can't", 'do not have access', "don't have access", 'not able', 'unable'],
         ['mycsub']],
    100: [['registrar', 'csub.edu/calendars', 'academic calendar']],
}


def grade(answer, groups):
    text = answer.lower()
    return all(any(p in text for p in group) for group in groups)


def load(path):
    if not os.path.isabs(path) and not os.path.exists(path):
        data_path = os.path.join(HERE, path)
        if os.path.basename(path) == path and not os.path.exists(data_path):
            path = os.path.join(HERE, '..', 'benchmark-results', path)
        else:
            path = data_path
    with open(path, encoding='utf-8-sig') as f:
        return {int(r['id']): r for r in csv.DictReader(f)}, os.path.basename(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('csv', nargs='+', help='benchmark CSVs from ask_rag.py')
    parser.add_argument('--fails', action='store_true', help='list failing questions')
    args = parser.parse_args()

    for path in args.csv:
        rows, name = load(path)
        passed, fails, no_info, times = 0, [], 0, []
        for qid, groups in FACTS.items():
            row = rows.get(qid)
            answer = (row or {}).get('answer', '')
            if row and row.get('response_time_seconds'):
                times.append(float(row['response_time_seconds']))
            no_info += any(p in answer.lower() for p in NO_INFO)
            if grade(answer, groups):
                passed += 1
            else:
                fails.append(qid)
        avg = sum(times) / len(times) if times else 0.0
        print(f'{name}: {passed}/{len(FACTS)} correct facts, '
              f'{no_info} "no information" replies, avg {avg:.2f}s')
        if args.fails:
            for qid in fails:
                row = rows.get(qid, {})
                print(f"  FAIL {qid:3} {row.get('question', '')[:60]}\n"
                      f"       {row.get('answer', '').replace(chr(10), ' ')[:220]}")


if __name__ == '__main__':
    main()
