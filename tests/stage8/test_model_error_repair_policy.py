"""The standing repair permission: listed classes of any size, every other limit kept."""
from pathlib import Path
import subprocess
import tomllib

import pytest

from lanectl import integrator, landing, runner
from lanectl.adapters import AdapterResult
from lanectl.events import project_items

ROOT = Path(__file__).resolve().parents[2]
LARGE = 'def large_repair():\n    return [\n' + ''.join(f'        {n},\n' for n in range(200)) + '    ]\n'


def authority():
    return tomllib.loads((ROOT / 'governance/integrator.toml').read_text())


def test_authority_lists_three_classes_no_line_count_and_no_autonomy():
    policy = authority()
    assert policy['revision'] == 2
    assert policy['allowed_fix_classes'] == ['spec-gap', 'gate-gap', 'model-error']
    assert policy['autonomous_classes'] == []
    assert set(policy) == {'revision', 'autonomous_classes', 'allowed_fix_classes'}
    assert set(landing.load_authority(ROOT / 'governance/integrator.toml')) == set(policy)


def test_the_skill_keeps_what_a_repair_may_never_touch():
    text = ' '.join((ROOT / '.claude/skills/lane-integrator/SKILL.md').read_text().split())
    for rule in ("It stays inside the release's scope",
                 'never touches protected paths', 'or acceptance tests',
                 'never deletes tests or adds skip markers', 'is never binary or unlabelled',
                 'read the full diff of every repair commit yourself'):
        assert rule in text, rule


@pytest.fixture
def train(estate, monkeypatch):
    """A passing, unlanded train of one glue attempt, under the real authority opened for glue."""
    _, release, log = estate
    release('repair-proof', 'from calc import sub\n\ndef test_sub():\n    assert sub(5, 3) == 2\n')

    def worker(*, worktree, **kw):
        wt = Path(worktree)
        (wt / 'src' / 'calc.py').write_text(
            'def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n')
        return AdapterResult('done', 0, 'ok', None)

    assert 'candidate' in runner.execute(runner.admit('implement', log), log, adapter_fn=worker)
    monkeypatch.setattr(integrator, '_authority', lambda: dict(authority(), autonomous_classes=['glue']))
    monkeypatch.setattr(integrator, '_accepted', lambda *a: True)
    runner.build_train(log, 'target', ['repair-proof-a1'])
    built = [e['data'] for e in log.read() if e['type'] == 'train.built'][-1]
    assert built['passed'], built
    # Only this train is under test; without this the cycle would also build another.
    monkeypatch.setattr(runner, 'candidates', lambda *a, **k: [])
    return log, built


def repair(built, cls, body):
    wt = Path(built['worktree'])
    (wt / 'src' / 'repair.py').write_text(body)
    for args in (('add', 'src/repair.py'), ('commit', '-m', f'fix(repair-proof-a1): [{cls}] repair')):
        subprocess.run(['git', '-C', str(wt), *args], check=True, capture_output=True)


def state(log):
    return project_items(log.read())['repair-proof'].state


def test_large_model_error_repair_lands_once_rechecked(train):
    log, built = train
    repair(built, 'model-error', LARGE)
    assert 'PASSED' in runner.recheck_train(log, built['train_id'])
    assert any(line.startswith('landed') for line in integrator.cycle(log))
    assert state(log) == 'landed'
    fixes = [e['data']['fix_class'] for e in log.read() if e['type'] == 'integrator.fix']
    assert fixes == ['model-error']          # still counted against the model


def test_repair_without_a_recheck_does_not_land(train):
    log, built = train
    repair(built, 'model-error', LARGE)
    assert any('checked tip changed' in line for line in integrator.cycle(log))
    assert state(log) != 'landed'


def test_repair_that_fails_the_repo_check_does_not_land(train):
    log, built = train
    repair(built, 'model-error', 'pass\n')
    (Path(built['worktree']) / 'tests' / 'test_broken.py').write_text('def test_broken():\n    assert False\n')
    subprocess.run(['git', '-C', built['worktree'], 'add', 'tests/test_broken.py'], check=True)
    subprocess.run(['git', '-C', built['worktree'], 'commit', '--amend', '--no-edit'],
                   check=True, capture_output=True)
    assert 'FAILED' in runner.recheck_train(log, built['train_id'])
    integrator.cycle(log)
    assert state(log) != 'landed'


def test_unlisted_class_is_held_whatever_its_size(train):
    log, built = train
    repair(built, 'unlisted', 'pass\n')
    assert 'PASSED' in runner.recheck_train(log, built['train_id'])
    assert f"{built['train_id']}: fix class held" in integrator.cycle(log)
    assert state(log) != 'landed'
