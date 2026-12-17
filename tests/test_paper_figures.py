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


def corpus_path(results):
    return results / 'e2-robustness-corpus' / 'report.json'


def edit_corpus(results, fn):
    p = corpus_path(results)
    d = json.loads(p.read_text())
    fn(d)
    p.write_text(json.dumps(d))


def test_corpus_clip_provenance_used(results, tmp_path):
    add_optional(results)
    text = (gen(results, tmp_path) / 'numbers.tex').read_text()
    assert '\\newcommand{\\ResultsCommit}{abcdef01}' in text


def test_corpus_dirty_clip_refused(results, tmp_path):
    add_optional(results)
    edit_corpus(results, lambda d: d['clips']['clipb']['provenance'].update(git_status='M x'))
    with pytest.raises(ValueError, match='git_status'):
        gen(results, tmp_path)


def test_corpus_clip_without_provenance_refused(results, tmp_path):
    add_optional(results)
    edit_corpus(results, lambda d: d['clips']['clipb'].pop('provenance'))
    with pytest.raises(ValueError, match='provenance'):
        gen(results, tmp_path)


def test_corpus_clip_commits_must_agree(results, tmp_path):
    add_optional(results)
    edit_corpus(results, lambda d: d['clips']['clipb']['provenance'].update(git_commit='9' * 40))
    with pytest.raises(ValueError, match='commit'):
        gen(results, tmp_path)


def test_corpus_failed_clip_shown_as_failure(results, tmp_path):
    add_optional(results)
    out = gen(results, tmp_path)
    rob = (out / 'tables' / 'robustness.tex').read_text()
    assert 'clipc' in rob and 'clipb/crf23' in rob
    assert '3/5 cases passed' in rob
    assert '\\newcommand{\\ETwoCorpusCasesTotal}{5}' in (out / 'numbers.tex').read_text()


def test_corpus_capacity_per_clip(results, tmp_path):
    add_optional(results)
    out = gen(results, tmp_path)
    cap = (out / 'tables' / 'capacity.tex').read_text()
    assert 'clipa' in cap and '450.0' in cap and '477.3' in cap
    assert 'clipc' in cap and 'not measured' in cap
    nums = (out / 'numbers.tex').read_text()
    assert '\\newcommand{\\ETwoCorpusMeasuredBitsPerSecondMin}{450.0}' in nums
    assert '\\newcommand{\\ETwoCorpusMeasuredBitsPerSecondMax}{477.3}' in nums


def test_e1_ratio_request_and_range_macros(results, tmp_path):
    nums = (gen(results, tmp_path) / 'numbers.tex').read_text()
    # top point: external hls median 110000 B of 2000000 B media, 3 requests; 2 lookups/point
    assert '\\newcommand{\\EOneExternalHlsMedianPercent}{5.50}' in nums
    assert '\\newcommand{\\EOneExternalHlsMedianRequests}{3}' in nums
    assert '\\EOneHybridHls' not in nums  # failed point: no macro
    assert '\\newcommand{\\EOneMinRecords}{21}' in nums
    assert '\\newcommand{\\EOneMinSlots}{30}' in nums
    assert '\\newcommand{\\EOneLookupsPerPoint}{2}' in nums


def test_e1_points_passed_macros(results, tmp_path):
    nums = (gen(results, tmp_path) / 'numbers.tex').read_text()
    assert '\\newcommand{\\EOnePointsTotal}{9}' in nums
    assert '\\newcommand{\\EOnePointsPassed}{8}' in nums


def test_crf_values_macro(results, tmp_path):
    assert '\\newcommand{\\ETwoSyntheticCrfValues}{23}' in (
        gen(results, tmp_path) / 'numbers.tex').read_text()
    assert mf.numbers({'e2-robustness-synthetic': {
        'provenance': {'git_commit': 'a' * 40}, 'cases': {
            'crf28': {}, 'crf18': {}, 'crf23x2': {}, 'crf23': {}}}})[
        'ETwoSyntheticCrfValues'] == '18, 23 and 28'
