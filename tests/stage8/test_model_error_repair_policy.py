"""The standing repair permission: model-error joins the classes, and alone has no line cap."""
from pathlib import Path
import subprocess
import tomllib
from types import SimpleNamespace

from lanectl import integrator, landing
from lanectl.config import RepoSpec

ROOT = Path(__file__).resolve().parents[2]
AUTHORITY = ROOT / 'governance/integrator.toml'


def authority():
    return tomllib.loads(AUTHORITY.read_text())


def fix(cls):
    return {'type': 'integrator.fix', 'data': {'attempt_id': 'aa-a1', 'commit': 'f' * 40, 'fix_class': cls}}


def test_authority_lifts_the_cap_for_model_error_only_and_opens_no_autonomy():
    policy = authority()
    assert policy['revision'] == 2
    assert policy['allowed_fix_classes'] == ['spec-gap', 'gate-gap', 'model-error']
    assert policy['unlimited_fix_classes'] == ['model-error']
    assert policy['fix_budget_lines'] == 30
    assert policy['autonomous_classes'] == []
    assert landing.load_authority(AUTHORITY)['unlimited_fix_classes'] == ['model-error']


def test_recorded_fixes_are_capped_except_model_error():
    for cls in ('spec-gap', 'gate-gap'):
        assert landing.fix_budget([fix(cls)], authority(), {'f' * 40: 30}) == []
        assert landing.fix_budget([fix(cls)], authority(), {'f' * 40: 31})
    assert landing.fix_budget([fix('model-error')], authority(), {'f' * 40: 5000}) == []
    assert landing.fix_budget([fix('unlisted')], authority(), {'f' * 40: 1})


def test_an_unlimited_class_that_is_not_allowed_is_still_refused():
    policy = dict(authority(), allowed_fix_classes=['spec-gap'])
    assert landing.fix_budget([fix('model-error')], policy, {'f' * 40: 1})


def warnings(tmp_path, *fixes):
    """Headless warnings for a train branch holding these (class, lines) repair commits."""
    root = tmp_path / 'repo'
    root.mkdir()

    def git(*args):
        return subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    git('init', '-qb', 'main')
    git('commit', '-qm', 'base', '--allow-empty')
    base = git('rev-parse', 'HEAD')
    git('checkout', '-qb', 'train/tt')
    for index, (cls, lines) in enumerate(fixes):
        (root / f'fix{index}').write_text('line\n' * lines)
        git('add', f'fix{index}')
        git('commit', '-qm', f'fix(aa-a1): [{cls}] {index}')
    repo = SimpleNamespace(path=root)
    return integrator._fix_warnings(repo, {'train_id': 'tt', 'base_sha': base}, [], authority())


def test_large_model_error_repair_neither_trips_nor_spends_the_cap(tmp_path):
    assert warnings(tmp_path, ('model-error', 500), ('spec-gap', 30)) == []


def test_spec_and_gate_gap_still_share_the_cap_around_a_model_error_repair(tmp_path):
    assert warnings(tmp_path, ('spec-gap', 16), ('model-error', 500), ('gate-gap', 15))
