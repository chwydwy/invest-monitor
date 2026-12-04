"""One ordered DART-005A trial over a single synthetic disclosure."""

import argparse
import json
import os
import re
from pathlib import Path

from .gemini_budget import Limits
from .gemini_contract import DECISION, FLASH, decision_call, flash_call
from .gemini_trial import LiveApproval, Trial
from .replay import test_directory


SAMPLE = '가상 기업 샘플전자는 신규 설비 투자를 이사회에서 승인했다고 공시했다.'
FLASH_ID = 'dart-005a:flash'
DECISION_ID = 'dart-005a:decision'
DB_NAME = 'dart-005a-live.sqlite3'


def smoke(trial):
    # Even a different project selection must not reuse this DB for a new trial.
    prior = [row for row in trial.ledger.history()
             if row['operation'] in (FLASH_ID, DECISION_ID)]
    if prior:
        return 'already_started', prior
    flash = trial.attempt(FLASH_ID, flash_call(
        f'다음 가상 공시를 한국어 한 문장으로 요약하세요.\n{SAMPLE}', max_output_tokens=64))
    if flash.state != 'complete':
        return f'flash_{flash.state}:{flash.reason}', trial.ledger.history()
    text = flash.value
    if (not isinstance(text, str) or not re.search('[가-힣]', text) or
            not re.fullmatch(r'[^.!?。！？\r\n]+[.!?。！？]?', text)):
        return 'flash_output_not_one_korean_sentence', trial.ledger.history()
    decision = trial.attempt(DECISION_ID, decision_call(
        SAMPLE, '가상 공시에서 이사회 승인 사실이 확인되는지 선택하세요.',
        {'approved': '이사회 승인이 명시되어 있음', 'not_confirmed': '승인이 확인되지 않음'}))
    label = 'complete' if decision.state == 'complete' else f'decision_{decision.state}:{decision.reason}'
    return label, trial.ledger.history()


def main():
    parser = argparse.ArgumentParser(description='Run the single approved DART-005A live test.')
    parser.add_argument('--project', required=True, help='Verified Google Cloud project ID')
    parser.add_argument('--flash-limits', required=True, nargs=3, type=int, metavar=('RPM', 'TPM', 'RPD'))
    parser.add_argument('--decision-limits', required=True, nargs=3, type=int, metavar=('RPM', 'TPM', 'RPD'))
    parser.add_argument('--verified-free-unlinked', action='store_true',
                        help='Confirm the key project is Free, billing not linked, and both models have trial headroom')
    options = parser.parse_args()
    if not options.verified_free_unlinked:
        parser.error('Confirm the key project, billing, model access and active limits before a live run')
    try:
        home_temp = Path.home() / 'AppData' / 'Local' / 'Temp'
        if os.name != 'nt' or test_directory().parent != home_temp.resolve():
            raise ValueError('Use the normal Windows user Temp directory for the fixed trial database')
        limits = {FLASH: Limits(*options.flash_limits), DECISION: Limits(*options.decision_limits)}
        db_path = test_directory() / DB_NAME
        approval = LiveApproval(options.project, limits, True, True, 2)
        trial = Trial(db_path, project=options.project, models=limits, live=True, approval=approval)
        status, rows = smoke(trial)
    except (OSError, ValueError) as exc:
        parser.exit(2, f'error: {type(exc).__name__}\n')
    print(json.dumps({'status': status, 'db_name': DB_NAME, 'attempts': rows}, indent=2))
    return 0 if status == 'complete' else 2


if __name__ == '__main__':
    raise SystemExit(main())
