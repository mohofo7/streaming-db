import json
import math
import subprocess

import numpy as np
import pytest

from scripts import benchmark as bench
from streaming_db.packet import Packet, encode_packet


def test_packet_diagnostics_compare_observation_before_ecc():
    packet = Packet(4, bytes(16), b'known payload')
    word = bytearray(encode_packet(packet.kind, packet.snapshot, packet.payload))
    word[42] ^= 3
    result = bench.packet_diagnostic(bytes(word), packet)
    assert result['raw_bit_errors'] == 2
    assert result['raw_symbol_errors'] == 1
    assert result['exact'] is True
    assert result['post_ecc_bit_errors'] == 0


def test_uncorrectable_ecc_is_not_reported_as_zero_errors():
    packet = Packet(4, bytes(16), b'known payload')
    word = bytearray(encode_packet(packet.kind, packet.snapshot, packet.payload))
    for i in range(40):
        word[i] ^= 255
    result = bench.packet_diagnostic(bytes(word), packet)
    assert result['raw_symbol_errors'] == 40
    assert result['status'] == 'failed'
    assert result['post_ecc_bit_errors'] is None
    assert result['recovered'] is None


def test_valid_but_wrong_packet_fails_exact_identity():
    expected = Packet(4, bytes(16), b'expected')
    wrong = encode_packet(4, bytes(16), b'wrong')
    result = bench.packet_diagnostic(wrong, expected)
    assert result['status'] == 'failed'
    assert result['ecc_decoded'] is True
    assert result['post_ecc_bit_errors'] > 0


def test_quality_pools_linear_error_not_logarithmic_psnr():
    result = bench.aggregate_quality([
        {'ssim': .9, 'mse': 1., 'samples': 100},
        {'ssim': .7, 'mse': 9., 'samples': 300},
    ])
    assert result['mse'] == 7
    assert result['ssim'] == pytest.approx(.75)
    assert result['psnr_db'] == pytest.approx(10 * math.log10(255 ** 2 / 7))
    assert bench.aggregate_quality([{'ssim': 1., 'mse': 0., 'samples': 1}])['psnr_db'] == 'inf'
    with pytest.raises(ValueError):
        bench.aggregate_quality([])


def test_snapshot_is_deterministic_without_changing_production_uuid():
    first = bench.benchmark_layout('a' * 64, 12)
    second = bench.benchmark_layout('a' * 64, 12)
    assert first.directory.to_bytes() == second.directory.to_bytes()
    assert sorted(first.packets) == [0, 1, 2, 3, 4, 5, 7, 8, 9, 11]
    assert first.directory.snapshot != bench.benchmark_layout('b' * 64, 12).directory.snapshot


def test_missing_key_counts_actual_http_bodies_and_bounded_identity_read(cover, tmp_path):
    layout = bench.benchmark_layout('c' * 64, 18)
    folder = tmp_path / 'marked'
    folder.mkdir()
    from streaming_db.media import encode_media
    encode_media(cover, folder, layout.packets, 4, 18)
    (folder / 'index.json').write_bytes(layout.directory.to_bytes())
    with bench.measured_server(tmp_path) as (base, ledger):
        result = bench.measure_operation(base + '/marked/video.m3u8', 'external',
                                         'missing_key', ledger, layout.packets)
        outside = bench.measure_operation(base + '/marked/video.m3u8', 'external',
                                          'missing_key', ledger, set(layout.packets) - {5})
    assert result['status'] == 'passed'
    assert result['missing_key_confirmed'] is True
    assert result['server']['body_bytes'] == result['client']['bytes_received'] > 0
    assert result['server']['requests'] == len(result['client']['requests']) == 3
    assert result['client']['segment_slots'] == [5]
    assert result['client']['frames_decoded'] == 4
    assert outside['status'] == 'failed'
    assert 'outside occupied' in outside['scan_error']


def test_unsupported_playlist_keeps_partial_body_accounting(tmp_path):
    (tmp_path / 'bad.m3u8').write_text('invalid playlist')
    with bench.measured_server(tmp_path) as (base, ledger):
        result = bench.measure_operation(base + '/bad.m3u8', 'embedded', 'cold_last', ledger,
                                         {0})
    assert result['status'] == 'unsupported'
    assert result['server']['body_bytes'] == len('invalid playlist')
    assert result['server']['requests'] == 1


def test_timeout_retains_partial_report_and_unrun_primary_is_not_success(tmp_path):
    def failing_case(case, result):
        result['partial'] = 'retained'
        raise subprocess.TimeoutExpired(['ffmpeg'], 1)
    report = bench.execute_cases(['baseline', 'crf18'], tmp_path / 'report.json', failing_case)
    saved = json.loads((tmp_path / 'report.json').read_text())
    assert saved == report
    assert saved['cases']['baseline']['status'] == 'timed_out'
    assert saved['cases']['baseline']['partial'] == 'retained'
    assert saved['cases']['crf23']['status'] == 'skipped'
    assert saved['target_met'] is False


def test_reject_hash_mismatch_and_path_escape_before_output(tmp_path):
    manifest = {'schema_version': 1, 'status': 'prepared', 'clips': [
        {'id': 'bad', 'path': '../outside.mp4', 'prepared_sha256': 'a' * 64}]}
    path = tmp_path / 'manifest.json'
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='path'):
        bench.load_corpus(path)
    manifest['clips'][0]['path'] = 'cover.mp4'
    (tmp_path / 'cover.mp4').write_bytes(b'wrong')
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='hash'):
        bench.load_corpus(path)


def test_sampling_matches_reader_temporal_selection():
    frames = np.zeros((24, 720, 1280), dtype=np.uint8)
    # Temporal scores only: all selected frames vote positive except the first.
    class Codec:
        def scores(self, frame):
            return np.full(2040, 1 if frame[0, 0] else -1)
    frames[:, 0, 0] = np.arange(24)
    observed, count = bench.sample_codeword(frames, Codec())
    assert observed == b'\xff' * 255
    assert count == 8


def test_selective_synthetic_run_exports_aligned_pairs_without_claiming_full_target(cover, tmp_path):
    report = bench.run(cover, tmp_path / 'run', cases=['baseline'], timeout=60)
    assert report['cases']['baseline']['status'] == 'passed'
    assert report['cases']['crf23']['status'] == 'skipped'
    assert report['target_met'] is False
    pairs = json.loads((tmp_path / 'run' / 'pairs.json').read_text())
    assert pairs['schema_version'] == 1
    assert pairs['pairs']
    for pair in pairs['pairs']:
        assert pair['duration_seconds'] == 1
        assert (tmp_path / 'run' / pair['clean']).is_file()
        assert (tmp_path / 'run' / pair['marked']).is_file()
        assert pair['transport'] == 'hls'


def test_half_resolution_is_measured_not_upscaled_into_native_support(cover, tmp_path):
    report = bench.run(cover, tmp_path / 'run', cases=['half-resolution'], timeout=60)
    case = report['cases']['half-resolution']
    assert case['status'] != 'passed'
    assert case['quality']['status'] == 'passed'
    assert case['quality']['alignment']['width'] == 640
    assert all(p['status'] == 'unsupported' for p in case['packets'].values())
    assert all(op['status'] != 'passed' for mode in case['reads'].values() for op in mode.values())
    assert report['target_met'] is False
    assert json.loads((tmp_path / 'run' / 'pairs.json').read_text())['pairs'] == []
    assert case['case_reason'] == 'outside native 1280x720 profile'


def test_offline_vp9_never_claims_native_transport(cover, tmp_path):
    report = bench.run(cover, tmp_path / 'run', cases=['vp9'], timeout=60)
    case = report['cases']['vp9']
    assert case['transport_status'] == 'unsupported'
    assert case['reads'] is None
    assert case['media']['marked'].endswith('.mkv')
    assert case['quality']['status'] == 'passed'
    assert len(case['packets']) == 10
    pairs = json.loads((tmp_path / 'run' / 'pairs.json').read_text())['pairs']
    assert pairs and {pair['transport'] for pair in pairs} == {'offline_matroska'}


def test_http_404_counts_error_response_body(tmp_path):
    with bench.measured_server(tmp_path) as (base, ledger):
        result = bench.measure_operation(base + '/absent.m3u8', 'external', 'cold_last', ledger,
                                         {0})
    assert result['status'] == 'failed'
    assert result['server']['body_bytes'] > 0
    assert result['server']['responses'][0]['status'] == 404
    assert result['client'] is None


def test_partial_primary_target_cannot_pass_even_when_selected_cases_pass(tmp_path):
    report = bench.execute_cases(['baseline', 'crf18'], tmp_path / 'report.json',
                                 lambda case, result: result.update(status='passed'))
    assert report['target_status'] == 'not_evaluated'
    assert report['target_met'] is False


def test_missing_tool_is_unsupported_but_other_missing_files_fail(tmp_path):
    def missing_tool(case, result):
        bench.command(['definitely-missing-benchmark-tool'], tmp_path / 'logs', case, 5)

    def missing_file(case, result):
        (tmp_path / 'absent.yuv').stat()
    tool = bench.execute_cases(['baseline'], tmp_path / 'tool.json', missing_tool)
    other = bench.execute_cases(['baseline'], tmp_path / 'file.json', missing_file)
    assert tool['cases']['baseline']['status'] == 'unsupported'
    assert other['cases']['baseline']['status'] == 'failed'


def test_diagnostics_reads_segment_paths_from_playlist(cover, tmp_path):
    from streaming_db.media import encode_media
    layout = bench.benchmark_layout('d' * 64, 18)
    folder = tmp_path / 'marked'
    folder.mkdir()
    encode_media(cover, folder, layout.packets, 4, 18)
    playlist = (folder / 'video.m3u8').read_text()
    for segment in sorted(folder.glob('seg-*.ts')):
        segment.rename(folder / segment.name.replace('seg-', 'part-'))
    (folder / 'video.m3u8').write_text(playlist.replace('seg-', 'part-'))
    results = bench.diagnostics(folder / 'video.m3u8', layout, tmp_path / 'logs', 60,
                                lambda value: None)
    assert {r['status'] for r in results.values()} == {'passed'}


def test_non_one_second_hls_muxing_fails_case_instead_of_reader_unsupported(
        cover, tmp_path, monkeypatch):
    original = bench.encoder_settings

    def five_fps(case, fps):
        settings = original(case, fps)
        if case == 'crf28':
            settings['filters'] = ['fps=5']
        return settings
    monkeypatch.setattr(bench, 'encoder_settings', five_fps)
    report = bench.run(cover, tmp_path / 'run', cases=['crf28'], timeout=60)
    case = report['cases']['crf28']
    assert case['status'] == 'failed'
    assert case['reason'] == 'benchmark HLS muxing produced non-1 s segments'
    assert case['hls_windows']['extinf'] != ['1.000000'] * 18
    assert 'reads' not in case
    assert json.loads((tmp_path / 'run' / 'pairs.json').read_text())['pairs'] == []


@pytest.mark.skipif(b'libx265' not in subprocess.run(
    ['ffmpeg', '-hide_banner', '-encoders'], capture_output=True).stdout,
    reason='libx265 absent')
def test_hevc_uses_closed_gop_one_second_hls_windows(cover, tmp_path):
    report = bench.run(cover, tmp_path / 'run', cases=['hevc'], timeout=60)
    case = report['cases']['hevc']
    assert 'open-gop=0' in ' '.join(case['settings']['extra'])
    playlist = (tmp_path / 'run' / case['media']['marked']).read_text()
    assert playlist.count('#EXTINF:1.000000,') == playlist.count('#EXTINF') == 18
    assert case['status'] == 'passed'


@pytest.mark.parametrize('clips, expected', [
    ({'a': 'passed', 'b': 'passed'}, 'passed'),
    ({'a': 'passed', 'b': 'not_evaluated'}, 'not_evaluated'),
    ({'a': 'failed', 'b': 'not_evaluated'}, 'failed'),
    ({'a': 'passed', 'b': None}, 'failed'),
])
def test_corpus_target_status_keeps_failed_and_not_evaluated_distinct(
        tmp_path, monkeypatch, clips, expected):
    manifest = {'sources': {'s': {'attribution': 'test'}},
                'clips': [{'id': clip, 'path': f'{clip}.mp4', 'source_id': 's'} for clip in clips]}
    monkeypatch.setattr(bench, 'load_corpus', lambda path: manifest)

    def fake_run(cover, output, cases, timeout, clip_id, attribution, codec=None):
        if clips[clip_id] is None:
            raise RuntimeError('clip crashed')
        return {'target_met': clips[clip_id] == 'passed', 'target_status': clips[clip_id]}
    monkeypatch.setattr(bench, 'run', fake_run)
    (tmp_path / 'manifest.json').write_text('{}')
    report = bench.run_corpus(tmp_path / 'manifest.json', tmp_path / 'out')
    assert report['target_status'] == expected
    assert report['target_met'] is (expected == 'passed')
