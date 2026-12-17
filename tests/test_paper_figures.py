import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / 'tests' / 'fixtures' / 'paper'
spec = importlib.util.spec_from_file_location('make_figures', ROOT / 'paper' / 'make_figures.py')
mf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mf)


@pytest.fixture
def results(tmp_path):
    dst = tmp_path / 'results'
    shutil.copytree(FIX, dst, ignore=shutil.ignore_patterns('optional'))
    return dst


def add_optional(results):
    shutil.copytree(FIX / 'optional', results, dirs_exist_ok=True)


def gen(results, tmp_path):
    out = tmp_path / 'out'
    mf.generate(results, out)
    return out


def test_numbers_macros_only(results, tmp_path):
    add_optional(results)
    text = (gen(results, tmp_path) / 'numbers.tex').read_text()
    lines = [x for x in text.splitlines() if x.strip()]
    assert lines
    for line in lines:
        assert re.match(r'^\\newcommand\{\\[A-Za-z]+\}\{[^{}]*\}$', line), line
    assert '\\newcommand{\\ResultsCommit}{abcdef01}' in text
    assert '\\newcommand{\\EOneMaxRecords}{44}' in text


def test_outputs_exist(results, tmp_path):
    out = gen(results, tmp_path)
    assert (out / 'figures' / 'e1-bytes-vs-records.pdf').stat().st_size > 0
    for t in ('robustness', 'capacity', 'platform-reads'):
        assert (out / 'tables' / f'{t}.tex').exists()


def test_missing_youtube_says_not_measured(results, tmp_path):
    text = (gen(results, tmp_path) / 'tables' / 'robustness.tex').read_text()
    assert 'not measured' in text
    assert 'half-resolution' in text  # case-level failure is shown, not dropped
    assert 'synthetic' in text


def test_missing_mux_says_not_measured(results, tmp_path):
    assert 'not measured' in (gen(results, tmp_path) / 'tables' / 'platform-reads.tex').read_text()


def test_optional_present_not_flagged(results, tmp_path):
    add_optional(results)
    out = gen(results, tmp_path) / 'tables'
    assert 'not measured' not in (out / 'robustness.tex').read_text()
    assert 'not measured' not in (out / 'platform-reads.tex').read_text()
    assert 'not measured' not in (out / 'capacity.tex').read_text()


def test_dirty_provenance_refused(results, tmp_path):
    p = results / 'peertube-showcase.json'
    d = json.loads(p.read_text())
    d['provenance']['git_status'] = ' M scripts/benchmark.py'
    p.write_text(json.dumps(d))
    with pytest.raises(ValueError, match='git_status'):
        gen(results, tmp_path)


def test_missing_provenance_refused(results, tmp_path):
    p = results / 'peertube-showcase.json'
    d = json.loads(p.read_text())
    del d['provenance']
    p.write_text(json.dumps(d))
    with pytest.raises(ValueError, match='provenance'):
        gen(results, tmp_path)


def test_duplicate_experiment_refused(results, tmp_path):
    shutil.copy(results / 'e1-read-scaling.json', results / 'e1-rerun.json')
    with pytest.raises(ValueError, match='e1-read-scaling'):
        gen(results, tmp_path)


def test_differing_commits_one_macro_per_experiment(results, tmp_path):
    p = results / 'peertube-showcase.json'
    d = json.loads(p.read_text())
    d['provenance']['git_commit'] = '1234567890' * 4
    p.write_text(json.dumps(d))
    text = (gen(results, tmp_path) / 'numbers.tex').read_text()
    assert '\\ResultsCommit}' not in text
    assert '\\ResultsCommitPeertubeShowcase}{12345678}' in text
    assert '\\ResultsCommitEOneReadScaling}{abcdef01}' in text


def test_failed_points_not_plotted(results):
    data = json.loads((results / 'e1-read-scaling.json').read_text())
    series = mf.e1_series(data)
    assert ('hybrid', 'hls') not in series
    assert series[('external', 'hls')] == [(21, 55000, 60000), (44, 110000, 120000)]
