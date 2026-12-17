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


def test_renditions_table(results, tmp_path):
    add_optional(results)
    text = (gen(results, tmp_path) / 'tables' / 'renditions.tex').read_text()
    assert 'synthetic: FFmpeg testsrc2' in text and 'synthetic: FFmpeg mandelbrot' in text
    # ladder: target kbit/s; dct-v1 refused below 720p, windows counted after upscaling
    assert 'synthetic: FFmpeg testsrc2 & ladder & 360 & 250 & refused & 11/20 (up) & 4/13 & 15/20' in text
    assert '720 & 800 & 13/13 & 20/20 & 13/13 & 20/20' in text
    # PeerTube: the bitrate PeerTube chose for each profile's upload
    # PeerTube: one row group per upload kind
    assert 'PeerTube, remux & 360 & 526 / 737 & refused & 4/20 (up) & 9/13 & 19/20' in text
    assert 'PeerTube, lossless-rewrap & 360 & 528 / 739 & refused & 4/20 (up) & 7/13 & 18/20' in text


def test_renditions_missing_not_measured(results, tmp_path):
    text = (gen(results, tmp_path) / 'tables' / 'renditions.tex').read_text()
    assert text.count('not measured') == 2  # ladder and PeerTube


def test_renditions_macros(results, tmp_path):
    add_optional(results)
    nums = (gen(results, tmp_path) / 'numbers.tex').read_text()
    for name, value in (
            ('RenditionsTestsrcTwoDctRendVOneFullFromThreeSixZero', '400'),
            ('RenditionsTestsrcTwoDctRendVOneFullFromSevenTwoZero', '500'),
            ('RenditionsTestsrcTwoDctVOneFullFromSevenTwoZero', '800'),
            ('RenditionsTestsrcTwoRecords', '13'),
            ('RenditionsTestsrcTwoRecordBytes', '150'),
            ('RenditionsTestsrcTwoDctVOnePayloadBytesPerWindow', '255'),
            ('RenditionsTestsrcTwoDctRendVOnePayloadBytesPerWindow', '255'),
            ('RenditionsTestsrcTwoDctVOnePsnrDb', '39.2'),
            ('RenditionsTestsrcTwoDctRendVOnePsnrDb', '34.4'),
            ('RenditionsTestsrcTwoDctVOneSsim', '0.90'),
            ('RenditionsTestsrcTwoDctRendVOneSsim', '0.78'),
            ('PeertubeRenditionsMandelbrotRecords', '13'),
            ('PeertubeRenditionsMandelbrotWindows', '20'),
            ('PeertubeRenditionsMandelbrotRemuxDctRendVOneReadThreeSixZero', '9'),
            ('PeertubeRenditionsMandelbrotLosslessRewrapDctRendVOneReadThreeSixZero', '7'),
            ('PeertubeRenditionsMandelbrotRemuxDctRendVOneWindowsThreeSixZero', '19'),
            ('PeertubeRenditionsMandelbrotLosslessRewrapDctRendVOneWindowsThreeSixZero', '18'),
            ('PeertubeRenditionsMandelbrotRemuxDctVOneReadSevenTwoZero', '5'),
            ('PeertubeRenditionsMandelbrotRemuxDctVOneKbpsThreeSixZero', '526'),
            ('PeertubeRenditionsMandelbrotRemuxDctRendVOneKbpsThreeSixZero', '737'),
            # every 720p PeerTube row compared against the writer's frames
            ('PeertubeRenditionsIdenticalFramesMax', '0'),
            ('PeertubeRenditionsComparedFrames', '480'),
            ('PeertubeRenditionsComparedRows', '4')):
        assert f'\\newcommand{{\\{name}}}{{{value}}}' in nums, name
    # dct-v1 never reads 360p (refused), so it has no full-read bitrate there
    assert 'RenditionsTestsrcTwoDctVOneFullFromThreeSixZero' not in nums
    assert 'PeertubeRenditionsMandelbrotRemuxDctVOneReadThreeSixZero' not in nums


def test_full_read_from_needs_every_higher_point():
    def pt(t, ok):
        return {'target_kbps': t, 'read': {'records': 13, 'records_correct': ok}}
    assert mf.full_read_from([pt(250, 13), pt(400, 4), pt(700, 13), pt(1000, 13)]) == 700
    assert mf.full_read_from([pt(250, 13), pt(400, 4)]) is None
    assert mf.full_read_from([pt(250, 'x')]) is None


def test_provenance_table_lists_each_experiment(results, tmp_path):
    add_optional(results)
    p = results / 'renditions' / 'renditions-testsrc2.json'
    d = json.loads(p.read_text())
    d['provenance']['git_commit'] = '1234567890' * 4
    p.write_text(json.dumps(d))
    out = gen(results, tmp_path)
    text = (out / 'tables' / 'provenance.tex').read_text()
    assert 'renditions-testsrc2 & 12345678 & 6.1.1-3ubuntu5' in text
    assert 'e1-read-scaling & abcdef01 & 6.1.1' in text
    assert 'peertube-renditions-mandelbrot & abcdef01 & 6.1.1-3ubuntu5' in text
    assert '\\ResultsCommit}' not in (out / 'numbers.tex').read_text()


def test_crop_table(results, tmp_path):
    add_optional(results)
    text = (gen(results, tmp_path) / 'tables' / 'crop.tex').read_text()
    assert 'baseline & dct-v1 & 2/2 & 0 & 40.49 & 0.934 &  \\\\' in text
    assert 'baseline & dct-sync-v1 & 2/2 & 0 & 38.89 & 0.927 & 0.1 \\\\' in text
    assert 'half-resolution & dct-v1 & 0/2 & unsupported & 41.58 & 0.974 &  \\\\' in text
    assert 'half-resolution & dct-sync-v1 & 2/2 & 1--2 & 39.66 & 0.959 & 2.4 \\\\' in text
    assert 'crop-rescale & dct-v1 & 0/2 & 1004--1005 & 39.21 & 0.939 &  \\\\' in text
    assert 'crop-rescale & dct-sync-v1 & 2/2 & 0 & 37.97 & 0.931 & 4.6 \\\\' in text
    assert 'crf18' not in text  # skipped cases are not rows


def test_crop_missing_not_measured(results, tmp_path):
    assert 'not measured' in (gen(results, tmp_path) / 'tables' / 'crop.tex').read_text()


def test_crop_macros(results, tmp_path):
    add_optional(results)
    nums = (gen(results, tmp_path) / 'numbers.tex').read_text()
    for name, value in (
            ('EThreeWindows', '2'), ('EThreeTotalBits', '2040'), ('EThreeCoverSeconds', '12'),
            ('EThreeDctVOneCropRescaleExact', '0'), ('EThreeDctSyncVOneCropRescaleExact', '2'),
            ('EThreeDctVOneHalfResolutionExact', '0'),
            ('EThreeDctVOneCropRescaleRawMin', '1004'), ('EThreeDctVOneCropRescaleRawMax', '1005'),
            ('EThreeDctSyncVOneHalfResolutionRawMax', '2'),
            ('EThreeDctVOnePsnrDb', '40.49'), ('EThreeDctSyncVOnePsnrDb', '38.89'),
            ('EThreeDctVOneSsim', '0.934'), ('EThreeDctSyncVOneSsim', '0.927'),
            ('EThreeDctSyncVOneCropRescaleSyncSeconds', '4.6'),
            ('EThreeDctSyncVOneBaselineSyncSeconds', '0.1'),
            ('EThreeDctSyncVOneSyncSecondsMin', '2.4'), ('EThreeDctSyncVOneSyncSecondsMax', '4.6'),
            # over all cases: failed windows' raw errors, and the worst raw count anywhere
            ('EThreeBaselineCrf', '18'), ('EThreeCropRescaleCrf', '23'),
            ('EThreeDctVOneFailedRawMin', '1004'), ('EThreeDctVOneFailedRawMax', '1005'),
            ('EThreeDctSyncVOneRawMax', '2')):
        assert f'\\newcommand{{\\{name}}}{{{value}}}' in nums, name


def test_crop_reports_do_not_touch_e2(results, tmp_path):
    before = gen(results, tmp_path / 'a')
    shutil.copytree(FIX / 'optional' / 'e3-crop-rescale', results / 'e3-crop-rescale')
    after = gen(results, tmp_path / 'b')
    for t in ('robustness', 'capacity'):
        assert (before / 'tables' / f'{t}.tex').read_text() == (after / 'tables' / f'{t}.tex').read_text()

    def e2(out):
        return [x for x in (out / 'numbers.tex').read_text().splitlines() if '\\ETwo' in x]
    assert e2(before) == e2(after)
    prov = (after / 'tables' / 'provenance.tex').read_text()
    assert 'e3-dct-sync-v1-report & abcdef01 & 6.1.1-3ubuntu5' in prov


def test_crop_case_missing_in_one_profile_not_measured(results, tmp_path):
    add_optional(results)
    p = results / 'e3-crop-rescale' / 'e3-dct-v1-report.json'
    d = json.loads(p.read_text())
    del d['cases']['crop-rescale']
    p.write_text(json.dumps(d))
    text = (gen(results, tmp_path) / 'tables' / 'crop.tex').read_text()
    assert 'crop-rescale & dct-v1 & not measured' in text
    assert 'crop-rescale & dct-sync-v1 & 2/2' in text


def test_crop_reports_must_agree_on_cover(results, tmp_path):
    add_optional(results)
    p = results / 'e3-crop-rescale' / 'e3-dct-v1-report.json'
    d = json.loads(p.read_text())
    d['seconds'] = 20
    p.write_text(json.dumps(d))
    with pytest.raises(ValueError, match='disagree on CoverSeconds'):
        gen(results, tmp_path)


def test_peertube_rows_without_frame_check_counted_not_hidden(results, tmp_path):
    add_optional(results)
    p = results / 'renditions' / 'peertube-renditions-mandelbrot.json'
    d = json.loads(p.read_text())
    d['profiles']['dct-v1']['uploads']['remux']['renditions'][1]['identical_frames'] = 480
    p.write_text(json.dumps(d))
    nums = (gen(results, tmp_path) / 'numbers.tex').read_text()
    assert '\\newcommand{\\PeertubeRenditionsIdenticalFramesMax}{480}' in nums
