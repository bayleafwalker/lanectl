"""A repair that leaves the work's paths is refused at landing, whatever it is titled."""
from pathlib import Path
import shutil
import subprocess

import pytest

from lanectl import integrator, runner
from lanectl.adapters import AdapterResult
from lanectl.events import project_items
from lanectl.gates import diffpolicy

ACCEPTANCE = 'tests/test_acc_repair_proof.py'
ROOT = Path(__file__).resolve().parents[2]


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Train:
    def __init__(self, repo, log, built):
        self.repo, self.log, self.id = repo, log, built['train_id']
        self.wt = Path(built['worktree'])
        self.main = git(repo, 'rev-parse', 'main')

    def commit(self, message='fix(repair-proof-a1): [model-error] repair', *extra):
        git(self.wt, 'add', '-A')
        git(self.wt, 'commit', '-qm', message, *extra)

    def write(self, path, text):
        (self.wt / path).parent.mkdir(parents=True, exist_ok=True)
        (self.wt / path).write_text(text)

    def land(self):
        assert 'PASSED' in runner.recheck_train(self.log, self.id)
        return runner.land(self.log, self.id)

    def assert_refused(self, *reasons):
        result = self.land()
        assert 'repair refused, nothing landed' in result, result
        for reason in reasons:
            assert reason in result, result
        assert git(self.repo, 'rev-parse', 'main') == self.main
        assert not [e for e in self.log.read() if e['type'] in ('item.landed', 'integrator.fix')]
        assert project_items(self.log.read())['repair-proof'].state != 'landed'


@pytest.fixture
def train(estate, request):
    """A passing, unlanded train of one attempt scoped to src/** and tests/**."""
    repo, release, log = estate
    (repo / '.git' / 'info' / 'exclude').write_text('__pycache__/\n')   # git add -A, without test litter
    import os
    shutil.copy(ROOT / 'governance' / 'integrator.toml', Path(os.environ['LANECTL_HOME']) / 'governance')
    release('repair-proof', 'from calc import sub\n\ndef test_sub():\n    assert sub(5, 3) == 2\n')

    def worker(*, worktree, **kw):
        if getattr(request, 'param', None) == 'worker-commit':    # titled like a repair
            (Path(worktree) / 'src' / 'own.py').write_text('X = 1\n')
            git(worktree, 'add', 'src/own.py')
            git(worktree, 'commit', '-qm', 'fix(calc): [bug] own work')
        (Path(worktree) / 'src' / 'calc.py').write_text(
            'def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n')
        return AdapterResult('done', 0, 'ok', None)

    assert 'candidate' in runner.execute(runner.admit('implement', log), log, adapter_fn=worker)
    if getattr(request, 'param', None) is True:     # a commit on the lane branch after its gates
        wt = repo.parent / 'after-gates'
        git(repo, 'worktree', 'add', '-qf', str(wt), 'lane/repair-proof-a1')
        (wt / 'notes.txt').write_text('x\n')
        git(wt, 'add', 'notes.txt')
        git(wt, 'commit', '-qm', 'late')
    runner.build_train(log, 'target', ['repair-proof-a1'])
    built = [e['data'] for e in log.read() if e['type'] == 'train.built'][-1]
    assert built['passed'], built
    return Train(repo, log, built)


def test_large_repair_inside_the_scope_lands(train):
    train.write('src/repair.py', 'X = [\n' + '    1,\n' * 200 + ']\n')
    train.commit()
    assert train.land().startswith('landed')


def test_file_outside_the_scope(train):
    train.write('notes.txt', 'x\n')
    train.commit()
    train.assert_refused('out-of-scope: notes.txt')


def test_new_protected_file_even_inside_the_scope(train):
    train.write('src/conftest.py', 'X = 1\n')
    train.commit()
    train.assert_refused('protected-path: src/conftest.py')


def test_protected_file_renamed_away(train):
    git(train.wt, 'mv', 'tests/conftest.py', 'tests/helpers.py')
    train.write('src/conftest.py', 'import sys, pathlib\n'
                "sys.path.insert(0, str(pathlib.Path(__file__).parent))\n")
    (train.wt / 'tests' / 'test_path.py').write_text('')
    train.write('tests/__init__.py', '')
    git(train.wt, 'mv', 'tests/helpers.py', 'src/helpers.py')
    train.write('pytest.ini', '[pytest]\npythonpath = src\n')
    train.commit()
    train.assert_refused('protected-path: tests/conftest.py')


def test_mode_change_on_a_protected_file(train):
    git(train.wt, 'update-index', '--chmod=+x', 'tests/conftest.py')
    (train.wt / 'tests' / 'conftest.py').chmod(0o755)
    train.commit()
    train.assert_refused('protected-path: tests/conftest.py')


@pytest.mark.parametrize('text', ['def test_nothing():\n    pass\n', None])
def test_acceptance_test_edited_or_deleted(train, text):
    if text is None:
        (train.wt / ACCEPTANCE).unlink()
    else:
        train.write(ACCEPTANCE, text)
    train.commit()
    train.assert_refused(f'acceptance-test: {ACCEPTANCE}')


def test_existing_test_deleted(train):
    (train.wt / 'tests' / 'test_calc.py').unlink()
    train.commit()
    train.assert_refused('existing-test-modified: tests/test_calc.py')


def test_skip_marker(train):
    train.write('tests/test_more.py', 'import pytest\npytest.skip("x", allow_module_level=True)\n')
    train.commit()
    train.assert_refused('forbidden-pattern: tests/test_more.py')


def test_symlink(train):
    (train.wt / 'src' / 'link').symlink_to('../tests/conftest.py')
    train.commit()
    train.assert_refused('symlink-or-submodule: src/link')


def test_binary(train):
    (train.wt / 'src' / 'blob').write_bytes(b'\0\1\2')
    train.commit()
    train.assert_refused('binary: src/blob')


def test_unlabelled_commit_is_judged_the_same(train):
    train.write('notes.txt', 'x\n')
    train.commit('tidy up')
    train.assert_refused('out-of-scope: notes.txt')


def test_amended_merge_is_judged_the_same(train):
    train.write('notes.txt', 'x\n')
    git(train.wt, 'add', '-A')
    git(train.wt, 'commit', '-q', '--amend', '--no-edit')
    train.assert_refused('out-of-scope: notes.txt')


@pytest.mark.parametrize('train', [True], indirect=True)
def test_commit_added_to_the_lane_branch_after_its_gates(train):
    train.assert_refused('out-of-scope: notes.txt')


def test_labelled_commit_is_refused_even_when_a_later_one_reverts_it(train):
    train.write('notes.txt', 'x\n')
    train.commit()
    (train.wt / 'notes.txt').unlink()
    train.commit()
    train.assert_refused('out-of-scope: notes.txt')


def test_release_that_declares_no_scope_allows_no_repair(train, monkeypatch):
    import os
    path = Path(os.environ['LANECTL_HOME']) / 'backlog' / 'repair-proof' / 'release.toml'
    path.write_text(path.read_text().replace('paths = ["src/**", "tests/**"]', 'paths = []'))
    train.write('src/repair.py', 'X = 1\n')
    train.commit()
    train.assert_refused('out-of-scope: src/repair.py')


def test_a_train_with_no_recorded_work_cannot_change_main(train):
    events = [e for e in train.log.read() if e['type'] != 'attempt.finished']
    built = [e['data'] for e in events if e['type'] == 'train.built'][-1]
    repo = runner.load_repos()['target']
    tip = git(train.repo, 'rev-parse', f'train/{train.id}')
    assert runner.repair.check(repo, events, built, tip) == [
        'unknown-work: no gated head recorded for repair-proof-a1']
    assert runner.repair.check(repo, events, built, built['base_sha']) == []


def test_headless_cycle_refuses_before_landing(train, monkeypatch):
    authority = dict(integrator._authority(), autonomous_classes=['glue'],
                     allowed_fix_classes=['model-error'], unlimited_fix_classes=['model-error'])
    monkeypatch.setattr(integrator, '_authority', lambda: authority)
    monkeypatch.setattr(integrator, '_accepted', lambda *a: True)
    monkeypatch.setattr(runner, 'candidates', lambda *a, **k: [])
    train.write('notes.txt', 'x\n')
    train.commit()
    assert 'PASSED' in runner.recheck_train(train.log, train.id)
    lines = integrator.cycle(train.log)
    assert any('repair refused' in line for line in lines), lines
    assert git(train.repo, 'rev-parse', 'main') == train.main


def test_spec_gap_cap_applies_by_hand(train):
    train.write('src/repair.py', 'X = [\n' + '    1,\n' * 200 + ']\n')
    train.commit('fix(repair-proof-a1): [spec-gap] big')
    train.assert_refused('exceeds allowed class or size')


def test_unlisted_class_is_refused_by_hand(train):
    train.write('src/repair.py', 'X = 1\n')
    train.commit('fix(repair-proof-a1): [other] small')
    train.assert_refused('exceeds allowed class or size')


def test_small_spec_gap_lands_by_hand(train):
    train.write('src/repair.py', 'X = 1\n')
    train.commit('fix(repair-proof-a1): [spec-gap] small')
    assert train.land().startswith('landed')


def test_unlabelled_commit_inside_the_scope(train):
    train.write('src/repair.py', 'X = 1\n')
    train.commit('tidy up')
    train.assert_refused('unlabelled repair commit')


def test_hand_changed_merge_inside_the_scope(train):
    train.write('src/repair.py', 'X = 1\n')
    git(train.wt, 'add', '-A')
    git(train.wt, 'commit', '-q', '--amend', '--no-edit')
    train.assert_refused('unlabelled repair in merge commit')


@pytest.mark.parametrize('added', ['\n\ndef test_add():\n    pass\n', '\nX = 1\n'])
def test_lines_appended_to_an_existing_test(train, added):
    path = train.wt / 'tests' / 'test_calc.py'
    path.write_text(path.read_text() + added)
    train.commit()
    train.assert_refused('existing-test-modified: tests/test_calc.py')


def test_redefined_test_is_refused_even_when_edits_are_allowed(train):
    release = Path(__import__('os').environ['LANECTL_HOME']) / 'backlog' / 'repair-proof' / 'release.toml'
    release.write_text(release.read_text().replace('data_class = "public"\n', 'data_class = "public"\nallow_test_edits = true\n'))
    path = train.wt / 'tests' / 'test_calc.py'
    path.write_text(path.read_text() + '\n\ndef test_add():\n    pass\n')
    train.commit()
    train.assert_refused('test-redefined: tests/test_calc.py')


def test_new_test_file_may_be_built_up_over_two_repairs(train):
    train.write('tests/test_new.py', 'def test_one():\n    pass\n')
    train.commit()
    train.write('tests/test_new.py', 'def test_one():\n    pass\n\n\ndef test_two():\n    pass\n')
    train.commit()
    assert train.land().startswith('landed')


@pytest.mark.parametrize('hidden', ['noprefix', 'replace', 'submodule'])
def test_local_git_settings_cannot_hide_a_repair(train, hidden):
    if hidden == 'noprefix':
        git(train.repo, 'config', 'diff.noprefix', 'true')
        train.write('tests/test_more.py', 'import pytest\npytest.skip("x", allow_module_level=True)\n')
        train.commit()
        train.assert_refused('forbidden-pattern: tests/test_more.py')
    elif hidden == 'replace':
        clean = git(train.wt, 'rev-parse', 'HEAD')
        train.write('notes.txt', 'x\n')
        train.commit()
        # every reader that honours replace refs now sees the clean commit's content
        git(train.repo, 'replace', git(train.wt, 'rev-parse', 'HEAD'), clean)
        git(train.wt, 'reset', '-q', '--hard', '--no-recurse-submodules')
        assert 'out-of-scope: notes.txt' in runner.repair.check(
            runner.load_repos()['target'], train.log.read(),
            [e['data'] for e in train.log.read() if e['type'] == 'train.built'][-1],
            git(train.repo, 'rev-parse', f'train/{train.id}'))
    else:
        git(train.repo, 'config', 'diff.ignoreSubmodules', 'all')
        head = git(train.wt, 'rev-parse', 'HEAD')
        git(train.wt, 'update-index', '--add', '--cacheinfo', f'160000,{head},src/sub')
        git(train.wt, 'commit', '-qm', 'fix(repair-proof-a1): [model-error] sub')
        (train.wt / 'src' / 'sub').mkdir()
        train.assert_refused('symlink-or-submodule: src/sub')


@pytest.mark.parametrize('content', ['++ x\npytest.skip("x")\n', 'x = 1\n\fpytest.skip("x")\n',
                                     'x = 1\rpytest.skip("x")\n'])
def test_skip_marker_cannot_hide_from_the_worker_gate_either(tmp_path, content):
    git(tmp_path, 'init', '-qb', 'main')
    git(tmp_path, 'commit', '-qm', 'base', '--allow-empty')
    (tmp_path / 'test a.py').write_bytes(content.encode())
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'work')
    change, = diffpolicy.collect(tmp_path, 'HEAD^', 'HEAD')
    assert any('pytest.skip(' in line for line in change.added_lines)


@pytest.mark.parametrize('train', ['worker-commit'], indirect=True)
def test_a_workers_own_commit_is_not_counted_as_a_repair(train):
    assert train.land().startswith('landed')
    assert not [e for e in train.log.read() if e['type'] == 'integrator.fix']


def test_redefinition_behind_a_carriage_return_is_refused(train):
    release = Path(__import__('os').environ['LANECTL_HOME']) / 'backlog' / 'repair-proof' / 'release.toml'
    release.write_text(release.read_text().replace('data_class = "public"\n', 'data_class = "public"\nallow_test_edits = true\n'))
    path = train.wt / 'tests' / 'test_calc.py'
    path.write_bytes(path.read_bytes() + b'\rdef test_add():\r    pass\r')
    train.commit()
    train.assert_refused('test-redefined: tests/test_calc.py')
