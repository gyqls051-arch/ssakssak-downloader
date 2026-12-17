"""건너뛴 시험은 여기 이름과 이유가 있는 것만 통과한다. 그 밖의 건너뜀과 시험이 없는 묶음은 실패다.

pytest 는 conftest.py 가, unittest 와 node 는 test_maintenance.py 가 이 파일을 쓴다. 공개 전 CI 가 셋 다 돌린다.
"""
from pathlib import Path
import re
import unittest

ROOT=Path(__file__).resolve().parent
_STAGE2='test_main.py::test_damage_that_is_left_is_always_reported[{}-True]'
# pytest nodeid -> 이유. unittest 와 node 에는 허용하는 건너뜀이 없다.
ALLOWED_PYTEST={
    # 2단계(매니페스트 재시도)는 FFmpeg 가 있을 때만 받는다. FFmpeg 가 없는 조합은 실행할 경로가 없다.
    _STAGE2.format('no-fixer'):'FFmpeg 없는 2단계 조합은 없는 경로',
    _STAGE2.format('cut-no-fixer'):'FFmpeg 없는 2단계 조합은 없는 경로',
}


def fail_unlisted_unittest_skips():
    def add_skip(result,test,reason):
        error=AssertionError(f'Skip is not on the allow list: {test.id()}: {reason}')
        result.addFailure(test,(AssertionError,error,None))
    unittest.TestResult.addSkip=add_skip


def node_problems(done):
    """node --test --test-reporter=tap 의 (종료 코드, 출력)에서 통과시키면 안 되는 것."""
    code,output=done
    counts={name:int(value) for name,value in re.findall(r'^# (tests|skipped|todo) (\d+)\s*$',output,re.M)}
    problems=[] if code==0 else [f'exit {code}']
    if counts.get('skipped')!=0 or counts.get('todo')!=0:problems.append(f'skipped/todo: {counts}')
    # 시험이 없는 파일도 node 는 파일 이름 하나를 통과한 시험으로 센다.
    names=re.findall(r'^\s*# Subtest: (.*?)\s*$',output,re.M)
    if not counts.get('tests') or all(name.endswith('.cjs') for name in names):problems.append('no tests')
    return problems
