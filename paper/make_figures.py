"""Turn committed result files into the only numbers the paper uses.

    python paper/make_figures.py --results paper/results --out paper/generated

Writes numbers.tex (\\newcommand macros), tables/*.tex and figures/*.pdf. Refuses result files
without clean provenance and two files for one experiment. Missing optional results render as
"not measured".
"""

import argparse
import json
import re
import statistics
from pathlib import Path

import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

NM = 'not measured'
DIGITS = ['Zero', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine']
MODES = ('embedded', 'external', 'hybrid')


def camel(text):
    """'e1-read-scaling' -> 'EOneReadScaling' (LaTeX macro names cannot hold digits)."""
    words = re.findall(r'[A-Za-z]+|\d', text)
    return ''.join(DIGITS[int(w)] if w.isdigit() else w.capitalize() for w in words)


def tex(text):
    return re.sub(r'([_%&#$])', r'\\\1', str(text))


def check_provenance(prov, where):
    if not isinstance(prov, dict) or not prov.get('git_commit'):
        raise ValueError(f'{where}: missing provenance (git_commit)')
    if prov.get('git_status') != '':
        raise ValueError(f'{where}: provenance git_status is not empty (dirty tree)')


def clip_provenance(report, path):
    """Corpus reports carry provenance per clip. Clips with results need it; failed ones may not."""
    provs = []
    for clip, r in report['clips'].items():
        if 'cases' in r:
            check_provenance(r.get('provenance'), f'{path} clip {clip}')
            provs.append(r['provenance'])
    if not provs:
        raise ValueError(f'{path}: missing provenance (no clip has results)')
    if len({p['git_commit'] for p in provs}) > 1:
        raise ValueError(f'{path}: clips were run at different git commit values')
    return provs[0]


def sidecar_provenance(path):
    """Entry of a directory-level provenance.json for a result file written without provenance.

    Written by hand from the run notes (owner runs that predate the provenance block). The git
    status was not recorded, so it is None ("not recorded"), never "" (clean).
    """
    side = path.parent / 'provenance.json'
    entry = json.loads(side.read_text())['files'].get(path.name) if side.exists() else None
    if entry is None:
        raise ValueError(f'{path}: missing provenance (git_commit)')
    if 'excluded' in entry:
        return entry
    if not entry.get('git_commit'):
        raise ValueError(f'{side}: missing git_commit for {path.name}')
    common = {k: v for k, v in json.loads(side.read_text()).items() if k != 'files'}
    return {**common, **entry, 'git_status': None}


def load_results(results):
    """{experiment id: parsed report}; ValueError on dirty/missing provenance or duplicate id."""
    found = {}
    for path in sorted(Path(results).rglob('*.json')):
        if path.name == 'provenance.json':
            continue
        data = json.loads(path.read_text())
        name = data.get('experiment') or (path.parent.name if path.name == 'report.json'
                                          else path.stem)
        if 'provenance' not in data and 'clips' in data:
            data['provenance'] = clip_provenance(data, path)
        if 'provenance' in data:
            check_provenance(data['provenance'], path)
        else:
            side = sidecar_provenance(path)
            if 'excluded' in side:
                continue
            name, data['provenance'] = side.get('experiment', name), side
        if name in found:
            raise ValueError(f'two result files for experiment {name!r}: {path}')
        found[name] = data
    return found


def e1_ok(lookup):
    return lookup.get('status') == 'passed' and lookup.get('exact') is True


def e1_series(e1):
    """{(mode, transport): [(records, median bytes, max bytes)]}, passed points/lookups only."""
    series = {}
    for p in sorted(e1['points'], key=lambda p: p['records']):
        sizes = [x['bytes'] for x in p['lookups'] if e1_ok(x)]
        if p.get('status') != 'passed' or not sizes or len(sizes) != len(p['lookups']):
            continue
        series.setdefault((p['mode'], p['transport']), []).append(
            (p['records'], statistics.median(sizes), max(sizes)))
    return series


def e1_media(e1):
    """{transport: [(records, median full media bytes)]} over the passed points."""
    by = {}
    for p in e1['points']:
        if p.get('status') == 'passed':
            by.setdefault(p['transport'], {}).setdefault(p['records'], []).append(p['media_bytes'])
    return {t: sorted((r, statistics.median(v)) for r, v in d.items()) for t, d in by.items()}


def e1_figure(e1, path):
    series, media = e1_series(e1), e1_media(e1)
    transports = sorted(media)
    fig, axes = plt.subplots(1, len(transports), figsize=(7, 3.2), sharey=True, squeeze=False)
    for ax, tr in zip(axes[0], transports):
        for i, mode in enumerate(MODES):
            rows = series.get((mode, tr))
            if rows:
                xs = [r for r, *_ in rows]
                ax.plot(xs, [m for _, m, _ in rows], f'C{i}-o', ms=3, label=f'{mode} median')
                ax.plot(xs, [x for _, _, x in rows], f'C{i}--s', ms=3, label=f'{mode} max')
        ax.plot(*zip(*media[tr]), 'k:', label='full media')
        ax.set(yscale='log', xlabel='records', title=tr)
    axes[0][0].set_ylabel('cold lookup bytes')
        # outside the axes, so the legend never covers a line
    axes[0][-1].legend(fontsize=6, loc='center left', bbox_to_anchor=(1.02, 0.5))
    fig.tight_layout()
    fig.savefig(path, bbox_inches='tight',
                metadata={'CreationDate': None, 'Creator': None, 'Producer': None})
    plt.close(fig)


def kb(n):
    return f'{n / 1e3:.1f}'


def mb(n):
    return f'{n / 1e6:.2f}'


def case_rows(report):
    """Case dicts of an E2 report (single cover, or per-clip for the corpus manifest shape)."""
    if 'cases' in report:
        return dict(report['cases'])
    rows = {}
    for clip, r in report.get('clips', {}).items():
        if 'cases' not in r:  # a failed clip is one failure, never dropped
            rows[f'{clip} (clip failed)'] = {'status': 'failed'}
        rows.update({f'{clip}/{name}': c for name, c in r.get('cases', {}).items()})
    return rows


def provider_stats(show):
    """{mode: (exact, total, median bytes, median requests, median seconds)}."""
    out = {}
    for mode, reads in show['reads'].items():
        out[mode] = (sum(r['exact'] is True for r in reads), len(reads),
                     statistics.median(r['bytes'] for r in reads),
                     statistics.median(r['requests'] for r in reads),
                     statistics.median(r['seconds'] for r in reads))
    return out


def table(cols, rows):
    head = ' & '.join(cols) + r' \\'
    body = '\n'.join(' & '.join(tex(c) for c in r) + r' \\' for r in rows)
    return (f'\\begin{{tabular}}{{{"l" * len(cols)}}}\n\\hline\n{head}\n\\hline\n{body}\n'
            '\\hline\n\\end{tabular}\n')


def robustness_table(res):
    rows = []
    for exp, label in (('e2-robustness-synthetic', 'E2 transforms, synthetic cover'),
                       ('e2-robustness-corpus', 'E2 transforms, natural corpus')):
        if exp not in res:
            rows.append([label, NM, ''])
            continue
        cases = case_rows(res[exp])
        bad = sorted(n for n, c in cases.items() if c.get('status') != 'passed')
        rows.append([label, f'{len(cases) - len(bad)}/{len(cases)} cases passed',
                     'failed: ' + ', '.join(bad) if bad else ''])
    if 'peertube-showcase' in res:
        st = provider_stats(res['peertube-showcase'])
        rows.append(['PeerTube re-encode, synthetic cover',
                     ', '.join(f'{m} {e}/{t}' for m, (e, t, *_) in sorted(st.items())) +
                     ' records exact', ''])
    else:
        rows.append(['PeerTube re-encode', NM, ''])
    if 'youtube-survival' in res:
        vids = res['youtube-survival']['videos']
        bad = sorted(n for n, v in vids.items() if v.get('status') != 'passed')
        rows.append(['YouTube transcode', f'{len(vids) - len(bad)}/{len(vids)} videos passed',
                     'not passed: ' + ', '.join(bad) if bad else ''])
    else:
        rows.append(['YouTube transcode', NM, ''])
    return table(['Source', 'Result', 'Notes'], rows)


def capacities(res):
    """[(label, capacity dict or None)]: synthetic cover, then each corpus clip."""
    rows = [('synthetic cover', res.get('e2-robustness-synthetic', {}).get('capacity'))]
    corpus = res.get('e2-robustness-corpus')
    if corpus is None:
        return rows + [('natural corpus', None)]
    return rows + [(f'corpus clip {c}', r.get('capacity')) for c, r in corpus['clips'].items()]


def capacity_table(res):
    rows = [[label, str(c['payload_bytes']), str(c['nominal_data_bits_per_second']),
             f"{c['measured_payload_bits_per_second']:.1f}", str(c['sidecar_bytes'])]
            if c else [label, NM, '', '', ''] for label, c in capacities(res)]
    return table(['Cover', 'Payload B', 'Nominal bit/s', 'Measured bit/s', 'Sidecar B'], rows)


def platform_table(res):
    rows = []
    for exp, label in (('peertube-showcase', 'PeerTube'), ('mux-showcase', 'Mux')):
        if exp not in res:
            rows.append([f'{label}', NM, '', '', '', ''])
            continue
        for mode, (e, t, b, q, s) in sorted(provider_stats(res[exp]).items()):
            rows.append([f'{label} (synthetic cover)', mode, f'{e}/{t}', kb(b), f'{q:g}', f'{s:.2f}'])
    return table(['Platform', 'Index mode', 'Exact', 'Median kB', 'Median requests',
                  'Median s'], rows)


PROFILES = ('dct-v1', 'dct-rend-v1')


def rendition_cells(point):
    """(records read, windows decoded) of one rendition point, or 'not measured'."""
    if point is None:
        return [NM, '']
    rd, raw = point['read'], point['raw']
    read = (f"{rd['records_correct']}/{rd['records']}" if isinstance(rd, dict)
            else 'refused' if 'refuses' in rd else rd)
    up = ' (up)' if raw.get('v1_read_by_upscaling') else ''
    return [read, f"{raw['windows_decoded']}/{raw['windows']}{up}"]


def rendition_exps(res, prefix):
    return sorted(k for k in res if k.startswith(prefix))


def rendition_groups(r, source):
    """[(source label, {profile: points})]: one group for the ladder, one per PeerTube upload."""
    if source == 'ladder':
        return [(source, {n: r['profiles'].get(n, {}).get('renditions', []) for n in PROFILES})]
    kinds = list(dict.fromkeys(k for n in PROFILES for k in r['profiles'].get(n, {}).get('uploads', {})))
    return [(f'{source}, {kind}', {n: r['profiles'].get(n, {}).get('uploads', {}).get(kind, {})
                                   .get('renditions', []) for n in PROFILES}) for kind in kinds]


def renditions_table(res):
    """Ladder rows per (height, target kbit/s); PeerTube rows per upload kind and height."""
    rows = []
    for prefix, source in (('renditions-', 'ladder'), ('peertube-renditions-', 'PeerTube')):
        exps = rendition_exps(res, prefix)
        if not exps:
            rows.append(['', source, NM] + [''] * 5)
        key = ((lambda p: (p['height'], p['target_kbps'])) if source == 'ladder'
               else (lambda p: (p['height'],)))
        for exp in exps:
            cover = res[exp]['cover']['label'].split(',')[0]
            for label, groups in rendition_groups(res[exp], source):
                pts = {name: {key(p): p for p in groups[name]} for name in PROFILES}
                for k in sorted(set().union(*pts.values())):
                    got = [pts[name].get(k) for name in PROFILES]
                    kbps = (str(k[1]) if source == 'ladder' else
                            ' / '.join(f"{p['platform_kbps']:.0f}" if p else NM for p in got))
                    rows.append([cover, label, str(k[0]), kbps] +
                                [c for p in got for c in rendition_cells(p)])
    return table(['Cover', 'Source', 'Height', 'kbit/s', 'dct-v1 records', 'dct-v1 windows',
                  'dct-rend-v1 records', 'dct-rend-v1 windows'], rows)


def full_read_from(points):
    """Lowest target kbit/s from which this and every higher point read every record."""
    best = None
    for p in sorted(points, key=lambda p: -p['target_kbps']):
        rd = p['read']
        if not (isinstance(rd, dict) and rd['records_correct'] == rd['records']):
            break
        best = p['target_kbps']
    return best


def rendition_numbers(res):
    n, identical, frames, compared = {}, [], set(), 0
    for exp in rendition_exps(res, 'renditions-'):
        r, e = res[exp], camel(exp)
        n[f'{e}Records'] = str(r['records']['count'])
        n[f'{e}RecordBytes'] = str(r['records']['bytes_each'])
        for name, prof in r['profiles'].items():
            p, pts = f'{e}{camel(name)}', prof['renditions']
            if 'payload_bytes_per_window' in prof:
                n[f'{p}PayloadBytesPerWindow'] = str(prof['payload_bytes_per_window'])
            n[f'{p}PsnrDb'] = f"{prof['marked_quality']['psnr_db']:.1f}"
            n[f'{p}Ssim'] = f"{prof['marked_quality']['ssim']:.2f}"
            for h in sorted({x['height'] for x in pts}):
                full = full_read_from([x for x in pts if x['height'] == h])
                if full is not None:
                    n[f'{p}FullFrom{camel(str(h))}'] = str(full)
    for exp in rendition_exps(res, 'peertube-renditions-'):
        r, e = res[exp], camel(exp)
        n[f'{e}Records'] = str(r['records']['count'])
        n[f'{e}RecordBytes'] = str(r['records']['bytes_each'])
        for name, prof in r['profiles'].items():
            n[f'{e}{camel(name)}PsnrDb'] = f"{prof['marked_quality']['psnr_db']:.1f}"
            n[f'{e}{camel(name)}Ssim'] = f"{prof['marked_quality']['ssim']:.2f}"
            for kind, upload in prof['uploads'].items():
                p = f'{e}{camel(kind)}{camel(name)}'
                for x in upload['renditions']:  # PeerTube serves one rendition per height
                    h = camel(str(x['height']))
                    n[f'{e}Windows'] = str(x['raw']['windows'])
                    n[f'{p}Windows{h}'] = str(x['raw']['windows_decoded'])
                    n[f'{p}Kbps{h}'] = f"{x['platform_kbps']:.0f}"
                    if isinstance(x['read'], dict):
                        n[f'{p}Read{h}'] = str(x['read']['records_correct'])
                    if 'identical_frames' in x:
                        identical.append(x['identical_frames'])
                        frames.add(x['frames'])
                        compared += 1
    if identical:
        if len(frames) > 1:
            raise ValueError(f'PeerTube rows compared different frame counts: {sorted(frames)}')
        n['PeertubeRenditionsIdenticalFramesMax'] = str(max(identical))
        n['PeertubeRenditionsComparedFrames'] = str(frames.pop())
        n['PeertubeRenditionsComparedRows'] = str(compared)
    return n


def provenance_table(res):
    """Commit and FFmpeg version of each experiment (result files come from several commits)."""
    rows = []
    for exp, r in sorted(res.items()):
        m = re.match(r'ffmpeg(?: version)? (\S+)', r['provenance'].get('ffmpeg') or '')
        status = 'clean' if r['provenance']['git_status'] == '' else 'not recorded'
        rows.append([exp, r['provenance']['git_commit'][:8], m[1] if m else 'not recorded', status])
    return table(['Experiment', 'Commit', 'FFmpeg', 'Git status'], rows)


def crop_reports(res):
    """E3 crop/rescale reports (one benchmark report per codec profile), dct-v1 first."""
    return sorted((r for k, r in res.items() if k.startswith('e3-')),
                  key=lambda r: (r['profile'] != 'dct-v1', r['profile']))


def crop_case(case):
    """(exact, total, raw bit errors text, raw min, raw max, pilot max s or None) of one case."""
    pk = list(case.get('packets', {}).values())
    raw = [p['raw_bit_errors'] for p in pk if p.get('raw_bit_errors') is not None]
    if raw:
        text = str(min(raw)) if min(raw) == max(raw) else f'{min(raw)}--{max(raw)}'
    else:
        text = 'unsupported' if any(p.get('status') == 'unsupported' for p in pk) else NM
    cpu = [p['geometry']['cpu_seconds'] for p in pk if p.get('geometry')]
    return (sum(p.get('exact') is True for p in pk), len(pk), text,
            min(raw, default=None), max(raw, default=None), max(cpu, default=None))


def crop_rows(report):
    return [(name, c) for name, c in report['cases'].items() if c.get('status') != 'skipped']


def crop_table(res):
    reports = crop_reports(res)
    rows = [] if reports else [['E3 crop and rescale', NM, '', '', '', '', '']]
    names = list(dict.fromkeys(n for r in reports for n, _ in crop_rows(r)))
    for name in names:
        for r in reports:
            case = r['cases'].get(name)
            if case is None or case.get('status') == 'skipped':
                rows.append([name, r['profile'], NM, '', '', '', ''])
                continue
            exact, total, raw, *_, cpu = crop_case(case)
            occ = case.get('quality', {}).get('occupied')
            rows.append([name, r['profile'], f'{exact}/{total}', raw,
                         f"{occ['psnr_db']:.2f}" if occ else NM,
                         f"{occ['ssim']:.3f}" if occ else '',
                         f'{cpu:.1f}' if cpu is not None else ''])
    return table(['Case', 'Profile', 'Windows exact', 'Raw bit errors', 'PSNR dB', 'SSIM',
                  'Sync s'], rows)


def crop_numbers(res):
    n, shared = {}, {'CoverSeconds': set(), 'Windows': set(), 'TotalBits': set()}
    for r in crop_reports(res):
        p = f"EThree{camel(r['profile'])}"
        shared['CoverSeconds'].add(r['seconds'])
        base = r['cases'].get('baseline', {})
        if base.get('quality', {}).get('occupied'):
            n[f'{p}PsnrDb'] = f"{base['quality']['occupied']['psnr_db']:.2f}"
            n[f'{p}Ssim'] = f"{base['quality']['occupied']['ssim']:.3f}"
        moved, failed, raws = [], [], []
        for name, case in crop_rows(r):
            exact, total, _, lo, hi, cpu = crop_case(case)
            c = f'{p}{camel(name)}'
            shared['Windows'].add(total)
            if 'crf' in case.get('settings', {}):
                shared.setdefault(f'{camel(name)}Crf', set()).add(case['settings']['crf'])
            n[f'{c}Exact'] = str(exact)
            shared['TotalBits'] |= {x.get('total_bits') for x in case.get('packets', {}).values()} - {None}
            if lo is not None:
                n[f'{c}RawMin'], n[f'{c}RawMax'] = str(lo), str(hi)
                raws.append(hi)
                if exact == 0:
                    failed += [lo, hi]
            if cpu is not None:
                n[f'{c}SyncSeconds'] = f'{cpu:.1f}'
                # only cases where the pilot search found a non-identity geometry
                if any((g['scale_x'], g['scale_y'], g['shift_x'], g['shift_y']) != (1, 1, 0, 0)
                       for x in case['packets'].values() if (g := x.get('geometry'))):
                    moved.append(cpu)
        if raws:
            n[f'{p}RawMax'] = str(max(raws))
        if failed:
            n[f'{p}FailedRawMin'], n[f'{p}FailedRawMax'] = str(min(failed)), str(max(failed))
        if moved:
            n[f'{p}SyncSecondsMin'] = f'{min(moved):.1f}'
            n[f'{p}SyncSecondsMax'] = f'{max(moved):.1f}'
    for key, vals in shared.items():  # one value per E3 run, or the text would cite one of several
        if len(vals) > 1:
            raise ValueError(f'E3 reports disagree on {key}: {sorted(vals)}')
        if vals:
            n[f'EThree{key}'] = str(vals.pop())
    return n


E4_CHANNELS = ('writer-crf18', 'x264-crf18', 'x264-crf23', 'x264-crf28', 'x264-crf33')
# Only this PeerTube channel has a verified re-encode; 'peertube' rows (no copy check) and
# 'peertube-remux' rows (some stream-copied) are never used.
E4_PEERTUBE = 'peertube-lossless-rewrap'


def words(values):
    v = [str(x) for x in values]
    return v[0] if len(v) == 1 else ', '.join(v[:-1]) + ' and ' + v[-1]


def e4_cover(name, covers):
    c = covers[name]
    return c['generator'].split()[-1], c['fps']


def e4_rows(res):
    """{(cover, fps, profile): {(channel, mode): row}} from the x264 and verified PeerTube runs."""
    out = {}
    for exp, channels in (('capacity-records', E4_CHANNELS), ('capacity-peertube', (E4_PEERTUBE,))):
        if exp not in res:
            continue
        rec = res[exp]['records']
        for r in rec['rows']:
            if r['channel'] in channels:
                cover, fps = e4_cover(r['cover'], rec['covers'])
                out.setdefault((cover, fps, r['profile']), {})[(r['channel'], r['mode'])] = r
    return out


def e4_verified(row):
    return row.get('reencoded') is True and row.get('identical_frames') == 0


def e4_cell(rows, channel):
    h, e = rows.get((channel, 'hybrid')), rows.get((channel, 'embedded'))
    if h is None:
        return NM
    if channel == E4_PEERTUBE and not e4_verified(h):
        return 'copied' if (h.get('identical_frames') or 0) > 0 else 'not verified'
    cell = f"{h['exact']}/{h['records']}"
    return cell + (f" (e {e['exact']})" if e and e['exact'] != h['exact'] else '')


def capacity_records_table(res):
    rows = e4_rows(res)
    if not rows:
        return table(['Cover', 'Result'], [['E4 records', NM]])
    order = {'testsrc2': 0}
    body = []
    for (cover, fps, prof), r in sorted(rows.items(), key=lambda kv: (order.get(kv[0][0], 1),) + kv[0]):
        bps = next(x['payload_bits_per_second'] for x in r.values())
        body.append([cover, str(fps), prof, f'{bps:.0f}'] +
                    [e4_cell(r, c) for c in E4_CHANNELS + (E4_PEERTUBE,)])
    return table(['Cover', 'fps', 'Profile', 'Payload bit/s', 'Writer', 'CRF 18', 'CRF 23',
                  'CRF 28', 'CRF 33', 'PeerTube'], body)


def e4_layouts(res):
    """[(layout, profile, lanes, nominal bit/s, min PSNR, {crf: (within, codewords, worst)})]."""
    if 'capacity-bits' not in res:
        return []
    by = {}
    for r in res['capacity-bits']['bits']['rows']:
        by.setdefault(r['layout'], []).append(r)
    out = []
    for layout, rs in by.items():
        crfs = {}
        for c in sorted({c for r in rs for c in r['crf']}, key=int):
            cells = [r['crf'][c] for r in rs]
            crfs[c] = (sum(x['codewords_within_rs'] for x in cells), sum(x['codewords'] for x in cells),
                       max(x['max_byte_errors_per_codeword'] for x in cells))
        out.append((layout, rs[0]['registered_as'] or '', rs[0]['lanes'],
                    rs[0]['nominal_payload_bits_per_second'], min(r['luma_psnr_db'] for r in rs), crfs))
    return out


def capacity_layouts_table(res):
    lay = e4_layouts(res)
    if not lay:
        return table(['Layout', 'Result'], [['E4 layouts', NM]])
    crfs = list(lay[0][5])
    body = [[name, prof, str(lanes), str(bps), f'{psnr:.1f}'] +
            [f'{w}/{t} ({worst})' for w, t, worst in (c[k] for k in crfs)]
            for name, prof, lanes, bps, psnr, c in lay]
    return table(['Layout', 'Profile', 'Codewords', 'Nominal bit/s', 'Min PSNR dB'] +
                 [f'CRF {k}' for k in crfs], body)


def capacity_numbers(res):
    n, shared = {}, {}

    def one(key, value):
        shared.setdefault(key, set()).add(value)

    lay = e4_layouts(res)
    if lay:
        n['EFourLayouts'] = str(len(lay))
        n['EFourCrfValues'] = words(list(lay[0][5]))
        n.update({f'EFourCrf{camel(c)}': c for c in lay[0][5]})  # single values the text cites
        for name, prof, lanes, bps, psnr, c in lay:
            if prof:
                p = f'EFour{camel(prof)}'
                n[f'{p}NominalBitsPerSecond'] = str(bps)
                n[f'{p}MinPsnrDb'] = f'{psnr:.1f}'
                for k, (w, t, _) in c.items():
                    n[f'{p}WithinCrf{camel(k)}'], n[f'{p}CodewordsCrf{camel(k)}'] = str(w), str(t)
    for exp in ('capacity-bits', 'capacity-records', 'capacity-peertube'):
        if exp in res:
            one('RsCorrectableBytes', res[exp]['constants']['rs_correctable_bytes'])
            for prof, spec in res[exp]['profiles'].items():
                one(f'{camel(prof)}Lanes', spec['lanes'])
                one(f'{camel(prof)}Copies', spec['copies'])
    if 'capacity-bits' in res:
        sweep = [r for r in res['capacity-bits']['bits']['rows'] if r['registered_as'] != 'dct-v1']
        for key in ('pairs', 'copies'):
            vals = [r[key] for r in sweep]
            n[f'EFourSweep{key.capitalize()}Min'] = str(min(vals))
            n[f'EFourSweep{key.capitalize()}Max'] = str(max(vals))
        n['EFourSweepStrengths'] = words(sorted({f"{r['strength']:g}" for r in sweep}, key=float))
    rows = e4_rows(res)
    sums, through, ident, rewrap, fps_seen = {}, {}, [], 0, set()
    for (cover, fps, prof), r in rows.items():
        one('FpsValues', fps)
        fps_seen.add(fps)
        for (channel, mode), x in r.items():
            one('RecordBytes', x['record_bytes'])
            one(f'{camel(prof)}Records', x['records'])
            one(f'{camel(prof)}PayloadBitsPerSecond', f"{x['payload_bits_per_second']:.0f}")
            if channel == E4_PEERTUBE:
                if mode != 'hybrid':
                    continue
                rewrap += 1
                if x.get('identical_frames') is not None:  # rows without a frame check stay out
                    ident.append(x['identical_frames'])
                if not e4_verified(x):
                    continue
                key = (cover, prof, 'Peertube')
            elif mode == 'hybrid':
                key = (cover, prof, 'Writer' if channel.startswith('writer') else
                       camel(channel.split('-')[-1]))
            else:
                key = None
            if key:
                e, t = sums.get(key, (0, 0))
                sums[key] = (e + x['exact'], t + x['records'])
            if channel.startswith('x264-'):
                crf = int(channel.split('crf')[-1])
                ok = through.setdefault(cover, {}).setdefault(crf, True)
                through[cover][crf] = ok and x['exact'] == x['records']
    for (cover, prof, k), (e, t) in sums.items():
        stem = f'EFour{camel(cover)}{camel(prof)}{k}'
        n[f'{stem}Exact'] = str(e)
        n[f'{stem}{"Records" if k == "Peertube" else "Total"}'] = str(t)
    for cover, by in through.items():
        good = None
        for crf in sorted(by):
            if not by[crf]:
                break
            good = crf
        if good is not None:
            n[f'EFour{camel(cover)}AllExactThroughCrf'] = str(good)
    if rewrap:
        n['EFourPeertubeRewrapRows'] = str(rewrap)
    if ident:
        n['EFourPeertubeIdenticalFramesMax'] = str(max(ident))
        n['EFourPeertubeCheckedRows'] = str(len(ident))
        n['EFourPeertubeRowsWithIdenticalFrames'] = str(sum(i > 0 for i in ident))
    if fps_seen:
        n['EFourFpsCount'] = str(len(fps_seen))
    covers = [c for exp in ('capacity-records', 'capacity-peertube') if exp in res
              for c in res[exp]['records']['covers'].values()]
    for c in covers:
        one('CoverSeconds', c['seconds'])
    for key, vals in shared.items():
        if key == 'FpsValues':
            n['EFourFpsValues'] = words(sorted(vals))
            continue
        if len(vals) > 1:
            raise ValueError(f'E4 results disagree on {key}: {sorted(vals)}')
        n[f'EFour{key}'] = str(vals.pop())
    return n


E5_DETECTORS = ('features', 'targeted', 'cnn')
# Analysis choice stated in the text: feature-detector accuracy below this counts as near chance.
NEAR_CHANCE = 0.6


def e5_acc(cfg, detector='features'):
    return cfg['detection'][detector]['accuracy']


def detectability_table(res):
    if 'e5-detectability' not in res:
        return table(['Channel', 'Result'], [['E5 detectability', NM]])
    rows = []
    for ch, cfgs in res['e5-detectability']['channels'].items():
        for name, c in cfgs.items():
            det = c['detection']
            rows.append([ch, name, f"{c['blocks_modified_fraction']:.3f}",
                         f"{c['embed_psnr_db_mean']:.1f}", f"{c['packets_ok']}/{c['packets']}",
                         f"{c['goodput_bytes_per_slot']:.1f}"] +
                        [f"{det[d]['accuracy']:.3f} / {det[d]['auc']:.3f}" if d in det else 'not run'
                         for d in E5_DETECTORS])
    return table(['Channel', 'Config', 'Blocks', 'PSNR dB', 'Packets', 'Goodput B/slot',
                  'Features acc / AUC', 'Targeted acc / AUC', 'CNN acc / AUC'], rows)


def e5_figure(e5, path):
    fig, ax = plt.subplots(figsize=(5, 3.2))
    for i, (ch, cfgs) in enumerate(e5['channels'].items()):
        pts = sorted((c['goodput_bytes_per_slot'], e5_acc(c)) for c in cfgs.values())
        ax.plot(*zip(*pts), f'C{i}o', ms=4, label=ch)
    ax.axhline(0.5, color='k', ls=':', lw=1, label='chance')
    ax.axhline(NEAR_CHANCE, color='0.5', ls='--', lw=1, label='near-chance line')
    ax.set(xlabel='goodput (bytes per one-second slot)', ylabel='feature detector accuracy')
    ax.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(path, bbox_inches='tight',
                metadata={'CreationDate': None, 'Creator': None, 'Producer': None})
    plt.close(fig)


def detectability_numbers(res):
    if 'e5-detectability' not in res:
        return {}
    e5, n = res['e5-detectability'], {}
    proto = e5['protocol']
    n['EFiveCovers'], n['EFiveConfigs'] = str(len(e5['covers'])), str(len(e5['configs']))
    n['EFiveFolds'], n['EFiveSampleEveryFrames'] = str(proto['folds']), str(proto['sample_every_frames'])
    n['EFiveCnnEpochs'], n['EFiveCrop'] = str(proto['cnn_epochs']), str(proto['crop'])
    n['EFiveNearChance'] = f'{NEAR_CHANCE:.2f}'
    sizes = set()
    for ch, cfgs in e5['channels'].items():
        stem = f'EFive{camel(ch)}'
        for name, c in cfgs.items():
            p = f'{stem}{camel(name)}'
            n[f'{p}Goodput'] = f"{c['goodput_bytes_per_slot']:.1f}"
            n[f'{p}PacketsOk'], n[f'{p}Packets'] = str(c['packets_ok']), str(c['packets'])
            n[f'{p}Psnr'] = f"{c['embed_psnr_db_mean']:.1f}"
            n[f'{p}FrameBer'] = f"{c['frame_ber_mean']:.3f}"
            for d, short in (('features', 'Feat'), ('targeted', 'Targ'), ('cnn', 'Cnn')):
                if d in c['detection']:
                    det = c['detection'][d]
                    sizes.add(det['n'])
                    n[f'{p}{short}Acc'], n[f'{p}{short}Auc'] = f"{det['accuracy']:.3f}", f"{det['auc']:.3f}"
        near = [c for c in cfgs.values() if e5_acc(c) < NEAR_CHANCE]
        if near:
            best = max(c['goodput_bytes_per_slot'] for c in near)
            n[f'{stem}NearChanceGoodputMax'] = f'{best:.1f}'
            n[f'{stem}NearChanceBestConfig'] = tex(next(
                k for k, c in cfgs.items() if c in near and c['goodput_bytes_per_slot'] == best))
            if 'v1' in cfgs and cfgs['v1']['goodput_bytes_per_slot']:
                n[f'{stem}NearChanceGoodputPercent'] = (
                    f"{100 * best / cfgs['v1']['goodput_bytes_per_slot']:.1f}")
            n[f'{stem}NearChanceMinFeatAcc'] = f'{min(e5_acc(c) for c in near):.3f}'
            n[f'{stem}NearChancePacketPercentMax'] = (
                f"{100 * max(c['packets_ok'] / c['packets'] for c in near):.1f}")
        above = [(e5_acc(c), name, c) for name, c in cfgs.items() if e5_acc(c) >= NEAR_CHANCE]
        if above:
            acc, name, c = min(above, key=lambda t: t[0])
            n[f'{stem}AboveChanceMinFeatAcc'] = f'{acc:.3f}'
            n[f'{stem}AboveChanceMinConfig'] = tex(name)
            n[f'{stem}AboveChanceMinPacketPercent'] = f"{100 * c['packets_ok'] / c['packets']:.1f}"
    if len(sizes) == 1:
        n['EFiveFramesPerConfig'] = str(sizes.pop())
    ch = e5['channels']
    if {'loopback', 'peertube'} <= set(ch):
        # E5 has no per-clip copy check; a higher error rate after PeerTube is the evidence
        n['EFiveBerRaisedConfigs'] = str(sum(
            ch['peertube'][k]['frame_ber_mean'] > ch['loopback'][k]['frame_ber_mean']
            for k in ch['loopback'] if k in ch['peertube']))
    return n


def reencode_check_numbers(res):
    """Clips compared (PeerTube 720p decode vs loopback decode) and how many were identical."""
    exp = 'e5-peertube-reencode-check'
    if exp not in res:
        return {}
    r = res[exp]
    if not all(k in r for k in ('clips', 'identical', 'per_clip')):
        raise ValueError(f'{exp}: missing clips, identical or per_clip')
    same = sum(c['identical_frames'] is True for c in r['per_clip'].values())
    if r['clips'] != len(r['per_clip']) or r['identical'] != same:
        raise ValueError(f'{exp}: clips/identical disagree with per_clip')
    return {'EFiveReencodeClips': str(r['clips']), 'EFiveReencodeIdentical': str(r['identical'])}


def mux_numbers(res):
    """Exact counts, per-mode bytes / share of the snapshot / time ranges, and the probe facts."""
    exp = 'mux-showcase'
    if exp not in res:
        return {}
    r = res[exp]
    probe = r.get('rendition', {}).get('probe')
    if not probe or 'snapshot_bytes_local' not in r:
        raise ValueError(f'{exp}: missing rendition probe or snapshot_bytes_local')
    reads = r['reads']
    n = {'MuxExactAll': str(sum(x['exact'] is True for v in reads.values() for x in v)),
         'MuxReadsAll': str(sum(len(v) for v in reads.values())),
         'MuxKeyframeIntervalMin': f"{probe['keyframe_interval_s']['min']:.2f}",
         'MuxKeyframeIntervalMax': f"{probe['keyframe_interval_s']['max']:.2f}",
         'MuxBitrateMbps': f"{int(probe['bit_rate']) / 1e6:.2f}",
         'MuxFps': probe['r_frame_rate'].removesuffix('/1'),
         'MuxSnapshotMB': mb(r['snapshot_bytes_local'])}
    per_mode = {len(v) for v in reads.values()}
    requests = {x['requests'] for v in reads.values() for x in v}
    if len(per_mode) != 1 or len(requests) != 1:
        raise ValueError(f'{exp}: modes differ in read count or requests per read')
    n['MuxReadsPerMode'], n['MuxRequests'] = str(per_mode.pop()), str(requests.pop())
    for mode, v in reads.items():
        m, b, s = camel(mode), [x['bytes'] for x in v], [x['seconds'] for x in v]
        n[f'Mux{m}Exact'] = str(sum(x['exact'] is True for x in v))
        n[f'Mux{m}MinKB'], n[f'Mux{m}MaxKB'] = kb(min(b)), kb(max(b))
        n[f'Mux{m}MinPercent'], n[f'Mux{m}MaxPercent'] = (
            f'{100 * x / r["snapshot_bytes_local"]:.0f}' for x in (min(b), max(b)))
        n[f'Mux{m}MinSeconds'], n[f'Mux{m}MaxSeconds'] = f'{min(s):.2f}', f'{max(s):.2f}'
    return n


def numbers(res):
    """name -> printed value. Bytes in kB, full media in MB, times in s."""
    n = {}
    commits = {k: v['provenance']['git_commit'][:8] for k, v in res.items()}
    if len(set(commits.values())) == 1:
        n['ResultsCommit'] = next(iter(commits.values()), '')
    else:
        n.update({f'ResultsCommit{camel(k)}': c for k, c in commits.items()})
    if 'e1-read-scaling' in res:
        e1, series = res['e1-read-scaling'], e1_series(res['e1-read-scaling'])
        n['EOnePointsTotal'] = str(len(e1['points']))
        n['EOnePointsPassed'] = str(sum(p.get('status') == 'passed' for p in e1['points']))
        top = max((r for rows in series.values() for r, *_ in rows), default=None)
        if top is not None:
            n['EOneMaxRecords'] = str(top)
            n['EOneMaxSlots'] = str(next(p['slots'] for p in e1['points'] if p['records'] == top))
            for (mode, tr), rows in sorted(series.items()):
                row = next((x for x in rows if x[0] == top), None)
                if row:
                    n[f'EOne{camel(mode)}{camel(tr)}MedianKB'] = kb(row[1])
                    n[f'EOne{camel(mode)}{camel(tr)}MaxKB'] = kb(row[2])
            for tr, rows in e1_media(e1).items():
                n[f'EOneMedia{camel(tr)}MB'] = mb(dict(rows)[top])
            for p in e1['points']:
                if p['records'] == top and p.get('status') == 'passed':
                    stem = f'EOne{camel(p["mode"])}{camel(p["transport"])}'
                    look = p['lookups']
                    n[f'{stem}MedianRequests'] = f"{statistics.median(x['requests'] for x in look):g}"
                    # against this point's own media, not the per-transport median
                    pct = 100 * statistics.median(x['bytes'] for x in look) / p['media_bytes']
                    n[f'{stem}MedianPercent'] = f'{pct:.2f}'
            low = min(r for rows in series.values() for r, *_ in rows)
            n['EOneMinRecords'] = str(low)
            n['EOneMinSlots'] = str(next(p['slots'] for p in e1['points'] if p['records'] == low))
            counts = {len(p['lookups']) for p in e1['points'] if p.get('status') == 'passed'}
            if len(counts) == 1:
                n['EOneLookupsPerPoint'] = str(counts.pop())
    for exp, stem in (('e2-robustness-synthetic', 'ETwoSynthetic'),
                      ('e2-robustness-corpus', 'ETwoCorpus')):
        if exp in res:
            cases = case_rows(res[exp])
            ok = sum(c.get('status') == 'passed' for c in cases.values())
            n[f'{stem}CasesTotal'], n[f'{stem}CasesPassed'] = str(len(cases)), str(ok)
    if 'e2-robustness-synthetic' in res:
        crfs = sorted({int(m[1]) for c in res['e2-robustness-synthetic']['cases']
                       if (m := re.fullmatch(r'crf(\d+)', c))})
        if crfs:
            words = [str(c) for c in crfs]
            n['ETwoSyntheticCrfValues'] = (words[0] if len(words) == 1 else
                                           ', '.join(words[:-1]) + ' and ' + words[-1])
    if 'e2-robustness-synthetic' in res and 'capacity' in res['e2-robustness-synthetic']:
        cap = res['e2-robustness-synthetic']['capacity']
        n['ETwoSyntheticPayloadBytes'] = str(cap['payload_bytes'])
        n['ETwoSyntheticMeasuredBitsPerSecond'] = f"{cap['measured_payload_bits_per_second']:.1f}"
    caps = [c for label, c in capacities(res) if c and label.startswith('corpus clip')]
    if caps:
        for key, name in (('payload_bytes', 'PayloadBytes'),
                          ('measured_payload_bits_per_second', 'MeasuredBitsPerSecond')):
            vals = [c[key] for c in caps]
            fmt = str if key == 'payload_bytes' else '{:.1f}'.format
            n[f'ETwoCorpus{name}Min'], n[f'ETwoCorpus{name}Max'] = fmt(min(vals)), fmt(max(vals))
    for exp, stem in (('peertube-showcase', 'PeerTube'), ('mux-showcase', 'Mux')):
        if exp in res:
            n[f'{stem}Records'] = str(res[exp]['records'])
            for mode, (e, t, b, q, s) in provider_stats(res[exp]).items():
                n[f'{stem}{camel(mode)}MedianKB'] = kb(b)
                n[f'{stem}{camel(mode)}MedianRequests'] = f'{q:g}'
    n.update(rendition_numbers(res))
    n.update(crop_numbers(res))
    n.update(capacity_numbers(res))
    n.update(detectability_numbers(res))
    n.update(reencode_check_numbers(res))
    n.update(mux_numbers(res))
    return n


def generate(results, out):
    res, out = load_results(results), Path(out)
    (out / 'tables').mkdir(parents=True, exist_ok=True)
    (out / 'figures').mkdir(exist_ok=True)
    (out / 'numbers.tex').write_text(''.join(
        f'\\newcommand{{\\{k}}}{{{v}}}\n' for k, v in sorted(numbers(res).items())))
    for name, fn in (('robustness', robustness_table), ('capacity', capacity_table),
                     ('platform-reads', platform_table), ('renditions', renditions_table),
                     ('provenance', provenance_table), ('crop', crop_table),
                     ('capacity-records', capacity_records_table),
                     ('capacity-layouts', capacity_layouts_table),
                     ('detectability', detectability_table)):
        (out / 'tables' / f'{name}.tex').write_text(fn(res))
    if 'e1-read-scaling' in res:
        e1_figure(res['e1-read-scaling'], out / 'figures' / 'e1-bytes-vs-records.pdf')
    if 'e5-detectability' in res:
        e5_figure(res['e5-detectability'], out / 'figures' / 'e5-detect-vs-goodput.pdf')


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--results', type=Path, default=Path('paper/results'))
    ap.add_argument('--out', type=Path, default=Path('paper/generated'))
    a = ap.parse_args()
    generate(a.results, a.out)
