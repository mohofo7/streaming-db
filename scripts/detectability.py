"""Detectability trade-off study (paper experiment E5).

Can standard steganalysis tell marked frames from clean ones, and what does each step of
lower detectability cost in robustness and capacity?

    python scripts/detectability.py build    --work /tmp/det       # covers, clean + marked MP4s
    python scripts/detectability.py peertube --work /tmp/det       # optional: PeerTube re-encode
    python scripts/detectability.py analyse  --work /tmp/det --output e5-detectability.json

Covers are synthetic FFmpeg sources (labelled synthetic). Clean and marked clips of one cover
go through the identical x264 encode (CRF 18, as ``encode_media``), so a detector cannot
cheat on compression differences. Channels: ``loopback`` (that encode) and ``peertube``
(uploaded to the self-hosted ``ci/peertube`` instance, re-encoded by it, read from its HLS).
Never run against a third-party platform. Detectors are trained on our own clips only:

* ``targeted``: knows dct-v1 and its public seed; thresholds the mean |c23-c32| margin on the
  v1 block positions (Kerckhoffs: the attacker has the code, not the key).
* ``features``: DCT-pair histograms + SPAM-686 with logistic regression (classic baseline).
* ``cnn``: a small CNN with a fixed high-pass front end, on 128x128 luma crops.

All detectors are scored on covers held out from training (grouped k-fold by cover).
"""
import argparse
import json
import subprocess
import sys
import warnings
import zlib
from multiprocessing import Pool
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.benchmark import provenance  # noqa: E402
from streaming_db.adaptive import CODEWORD_BITS, AdaptiveDCTCodec  # noqa: E402
from streaming_db.codec import HEIGHT, WIDTH  # noqa: E402
from streaming_db.packet import MAX_PAYLOAD, IntegrityError, decode_packet, encode_packet  # noqa: E402

FPS, SECONDS = 24, 8
FRAME = WIDTH * HEIGHT * 3 // 2
STUDY_KEY = b'detectability study key, not a secret'
SAMPLE_EVERY = 6  # frames used by the detectors
FOLDS = 4

N = 'noise=alls={}:allf=t'
COVERS = {  # id: lavfi graph. All synthetic; noisy variants stand in for sensor noise.
    'testsrc2': 'testsrc2=s=1280x720:r=24',
    'testsrc2-noise': f'testsrc2=s=1280x720:r=24,gblur=1,{N.format(8)}',
    'mandelbrot': 'mandelbrot=s=1280x720:r=24',
    'mandelbrot-noise': f'mandelbrot=s=1280x720:r=24,{N.format(6)}',
    'life': 'life=s=320x180:r=24:mold=10:ratio=0.3:death_color=#202060:life_color=#e0c040,'
            'scale=1280:720',
    'life-noise': 'life=s=640x360:r=24:mold=20:ratio=0.5,scale=1280:720,' + N.format(10),
    'cellauto': 'cellauto=s=640x360:r=24:rule=110,scale=1280:720,gblur=1.5',
    'cellauto-noise': 'cellauto=s=320x180:r=24:rule=30,scale=1280:720,gblur=2,' + N.format(8),
    'gradients': 'gradients=s=1280x720:r=24:speed=0.02',
    'gradients-noise': 'gradients=s=1280x720:r=24:speed=0.03:n=5,' + N.format(5),
    'sierpinski': 'sierpinski=s=1280x720:r=24',
    'sierpinski-noise': 'sierpinski=s=1280x720:r=24:type=triangle,gblur=1,' + N.format(7),
    'zoneplate': 'zoneplate=s=1280x720:r=24:kt2=8:kx2=40:ky2=40',
    'smptehdbars-noise': 'smptehdbars=s=1280x720:r=24,' + N.format(10),
    'colorspectrum-noise': 'colorspectrum=s=1280x720:r=24:type=all,scroll=h=0.002,' + N.format(6),
    'rgbtestsrc-blur': 'rgbtestsrc=s=1280x720:r=24,gblur=3,' + N.format(4),
}

# The ladder: dct-v1, then one knob at a time towards lower detectability.
CONFIGS = {
    'v1': {},
    'keyed': {'key': STUDY_KEY},
    'kt-s32': {'key': STUDY_KEY, 'texture': True},
    'kt-s16': {'key': STUDY_KEY, 'texture': True, 'strength': 16},
    'kt-s8': {'key': STUDY_KEY, 'texture': True, 'strength': 8},
    'kt-s8-a05': {'key': STUDY_KEY, 'texture': True, 'strength': 8, 'compensation': 0.5},
    'kt-s8-half': {'key': STUDY_KEY, 'texture': True, 'strength': 8, 'bits_per_frame': 1020},
    'kt-s16-half': {'key': STUDY_KEY, 'texture': True, 'strength': 16, 'bits_per_frame': 1020},
    'kt-s8-quarter': {'key': STUDY_KEY, 'texture': True, 'strength': 8, 'bits_per_frame': 510},
    'kt-s4-quarter': {'key': STUDY_KEY, 'texture': True, 'strength': 4, 'bits_per_frame': 510},
    'kt-s4-eighth': {'key': STUDY_KEY, 'texture': True, 'strength': 4, 'bits_per_frame': 255},
}


def codec_for(name):
    return AdaptiveDCTCodec(**CONFIGS[name])


def run(argv, **kw):
    return subprocess.run(argv, check=True, timeout=1800, **kw)


def x264(raw_frames, path):
    """The encode_media x264 settings, to MP4 instead of HLS."""
    run(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
         '-s', f'{WIDTH}x{HEIGHT}', '-r', str(FPS), '-i', 'pipe:0', '-c:v', 'libx264',
         '-preset', 'fast', '-crf', '18', '-threads', '2', '-g', str(FPS),
         '-keyint_min', str(FPS), '-sc_threshold', '0', '-pix_fmt', 'yuv420p',
         '-movflags', '+faststart', str(path)], input=b''.join(raw_frames))


def frames(source, limit=FPS * SECONDS):
    """yuv420p frames as bytes (luma = first WIDTH*HEIGHT bytes); scale/fps forced to 720p24."""
    out = run(['ffmpeg', '-v', 'error', '-i', str(source), '-an', '-vf',
               f'scale={WIDTH}:{HEIGHT},fps={FPS}', '-frames:v', str(limit), '-f', 'rawvideo',
               '-pix_fmt', 'yuv420p', 'pipe:1'], capture_output=True).stdout
    return [out[i:i + FRAME] for i in range(0, len(out) - FRAME + 1, FRAME)]


def luma(raw):
    return np.frombuffer(raw, dtype=np.uint8, count=WIDTH * HEIGHT).reshape(HEIGHT, WIDTH)


def payload_bits(cover, config, codec):
    """Real RS packets with random payloads; a packet spans 2040/bits slots."""
    rng = np.random.default_rng(zlib.crc32(f'{cover}/{config}'.encode()))
    span = CODEWORD_BITS // codec.bits
    bits = []
    for _ in range(SECONDS // span):
        word = encode_packet(1, rng.bytes(16), rng.bytes(MAX_PAYLOAD))
        bits.extend(np.unpackbits(np.frombuffer(word, np.uint8)).reshape(span, codec.bits))
    return np.array(bits)  # (SECONDS, bits)


def build_cover(args):
    work, cover = args
    folder = work / cover
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / 'cover.mp4').exists():
        run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', COVERS[cover], '-t',
             str(SECONDS), '-c:v', 'libx264', '-crf', '12', '-preset', 'fast', '-pix_fmt',
             'yuv420p', str(folder / 'cover.mp4')])
    raw = frames(folder / 'cover.mp4')
    assert len(raw) == FPS * SECONDS, (cover, len(raw))
    if not (folder / 'clean.mp4').exists():
        x264(raw, folder / 'clean.mp4')
    psnr = {}
    for name in CONFIGS:
        target = folder / f'marked-{name}.mp4'
        codec = codec_for(name)
        bits = payload_bits(cover, name, codec)
        np.save(folder / f'bits-{name}.npy', bits)
        if target.exists():
            continue
        marked, mse = [], []
        for i, frame in enumerate(raw):
            y = codec.embed_bits(luma(frame), bits[i // FPS])
            mse.append(np.mean((y.astype(np.float64) - luma(frame)) ** 2))
            marked.append(y.tobytes() + frame[WIDTH * HEIGHT:])
        x264(marked, target)
        psnr[name] = float(10 * np.log10(255 ** 2 / max(np.mean(mse), 1e-12)))
    old = json.loads((folder / 'psnr.json').read_text()) if (folder / 'psnr.json').exists() else {}
    (folder / 'psnr.json').write_text(json.dumps({**old, **psnr}))
    return cover


def cmd_build(args):
    args.work.mkdir(parents=True, exist_ok=True)
    with Pool(args.jobs) as pool:
        for cover in pool.imap_unordered(build_cover, [(args.work, c) for c in COVERS]):
            print('built', cover, flush=True)


def cmd_peertube(args):
    """Upload every clean/marked clip to the self-hosted PeerTube and keep its 720p HLS.

    PeerTube stream-copies an upload that is already H.264 under its bitrate cap (its "quick
    transcode"), which our CRF 18 clips are. So each clip is first rewrapped losslessly
    (x264 -qp 0, same decoded pixels) to make PeerTube run its own x264 re-encode. One clean
    clip is also uploaded as is, to record the stream copy.
    """
    from streaming_db.providers.peertube import PeerTubeProvider
    provider = PeerTubeProvider(poll_seconds=1.0)

    def through_peertube(src, out):
        if out.exists():
            return
        rendition = provider.resolve(provider.upload(src))
        tmp = out.with_suffix('.part.mp4')
        run(['ffmpeg', '-v', 'error', '-y', '-i', rendition.url, '-c', 'copy', str(tmp)])
        tmp.rename(out)

    first = next(iter(COVERS))
    through_peertube(args.work / first / 'clean.mp4', args.work / first / 'peertube-direct-clean.mp4')
    for cover in COVERS:
        for clip in ['clean', *(f'marked-{n}' for n in CONFIGS)]:
            master = args.work / cover / f'master-{clip}.mp4'
            run(['ffmpeg', '-v', 'error', '-y', '-i', str(args.work / cover / f'{clip}.mp4'),
                 '-c:v', 'libx264', '-qp', '0', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                 str(master)])
            through_peertube(master, args.work / cover / f'peertube-{clip}.mp4')
            master.unlink()
            print('peertube', cover, clip, flush=True)


def decoded_md5(path):
    return run(['ffmpeg', '-v', 'error', '-i', str(path), '-f', 'md5', '-'],
               capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------- features

def block_dct(y):
    from scipy.fft import dctn
    blocks = y.astype(np.float32).reshape(HEIGHT // 8, 8, WIDTH // 8, 8).transpose(0, 2, 1, 3)
    return dctn(blocks, axes=(-2, -1), norm='ortho').reshape(-1, 8, 8)


PAIRS = ((2, 3, 3, 2), (1, 2, 2, 1), (3, 4, 4, 3), (1, 3, 3, 1))


def dct_features(coeff):
    out = []
    for r1, c1, r2, c2 in PAIRS:
        d = coeff[:, r1, c1] - coeff[:, r2, c2]
        out.append(np.histogram(np.clip(d, -60, 60), bins=61, range=(-61, 61))[0])
        out.append(np.histogram(np.clip(coeff[:, r1, c1], -40, 40), bins=41, range=(-41, 41))[0])
    return np.concatenate(out).astype(np.float32) / len(coeff)


def spam686(y, t=3):
    x = y.astype(np.int16)

    def cooc(d0, d1, d2):
        idx = (np.clip(d0, -t, t) + t) * 49 + (np.clip(d1, -t, t) + t) * 7 + np.clip(d2, -t, t) + t
        return np.bincount(idx.ravel(), minlength=343) / idx.size

    straight, diagonal = [], []
    for img in (x, x[:, ::-1], x.T, x.T[:, ::-1]):  # right, left, down, up
        d = img[:, :-1] - img[:, 1:]
        straight.append(cooc(d[:, :-2], d[:, 1:-1], d[:, 2:]))
    for img in (x, x[:, ::-1], x[::-1], x[::-1, ::-1]):
        d = img[:-1, :-1] - img[1:, 1:]
        diagonal.append(cooc(d[:-2, :-2], d[1:-1, 1:-1], d[2:, 2:]))
    return np.concatenate([np.mean(straight, 0), np.mean(diagonal, 0)]).astype(np.float32)


V1_INDICES = AdaptiveDCTCodec().indices


def targeted_stat(coeff):
    """Mean clipped |c23-c32| on the public dct-v1 blocks: high when v1 forced its margin."""
    d = np.abs(coeff[V1_INDICES, 2, 3] - coeff[V1_INDICES, 3, 2])
    return float(np.mean(np.minimum(d, 64)))


CROP, CROPS_PER_FRAME = 128, 6


def analyse_clip(args):
    """Per clip: features and crops of sampled frames, and robustness on every slot."""
    path, config, cover = args
    raw = frames(path)
    sampled = list(range(0, len(raw), SAMPLE_EVERY))
    feats, stats, crops = [], [], []
    rng = np.random.default_rng(zlib.crc32(cover.encode()))  # same crop spots clean/marked
    for i in sampled:
        y = luma(raw[i])
        coeff = block_dct(y)
        feats.append(np.concatenate([dct_features(coeff), spam686(y)]))
        stats.append(targeted_stat(coeff))
        for _ in range(CROPS_PER_FRAME):
            r = rng.integers(0, (HEIGHT - CROP) // 8) * 8
            c = rng.integers(0, (WIDTH - CROP) // 8) * 8
            crops.append(y[r:r + CROP, c:c + CROP])
    result = {'frames': len(raw), 'features': np.array(feats), 'targeted': np.array(stats),
              'crops': np.array(crops)}
    if config is not None:
        codec = codec_for(config)
        truth = np.load(Path(path).parent / f'bits-{config}.npy')
        slots = min(len(raw) // FPS, len(truth))
        slot_bits, frame_err = [], []
        for s in range(slots):
            scores = [codec.scores(luma(raw[s * FPS + j])) for j in range(FPS)]
            frame_err.append(np.mean([np.mean((sc > 0) != truth[s]) for sc in scores]))
            slot_bits.append(np.mean(scores, 0) > 0)
        slot_bits = np.array(slot_bits)
        span = CODEWORD_BITS // codec.bits
        ok = 0
        for p in range(slots // span):
            word = np.packbits(slot_bits[p * span:(p + 1) * span].ravel()).tobytes()
            try:
                decode_packet(word)
                ok += 1
            except IntegrityError:
                pass
        result.update(slot_ber=float(np.mean(slot_bits != truth[:slots])),
                      frame_ber=float(np.mean(frame_err)), packets=slots // span, packets_ok=ok)
    return result


def grouped_folds(groups):
    covers = sorted(set(groups))
    order = np.random.default_rng(7).permutation(len(covers))
    return [{covers[j] for j in order[f::FOLDS]} for f in range(FOLDS)]


def feature_detector(x, y, groups):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    warnings.filterwarnings('ignore', category=FutureWarning)  # sklearn renaming C -> alpha
    prob = np.zeros(len(y))
    for test in grouped_folds(groups):
        te = np.array([g in test for g in groups])
        model = make_pipeline(StandardScaler(), LogisticRegression(C=0.1, max_iter=3000))
        model.fit(x[~te], y[~te])
        prob[te] = model.predict_proba(x[te])[:, 1]
    return prob, float(roc_auc_score(y, prob))


def targeted_detector(stat, y, groups):
    """Threshold picked on training covers (best accuracy), applied to held-out covers."""
    from sklearn.metrics import roc_auc_score
    pred = np.zeros(len(y))
    for test in grouped_folds(groups):
        te = np.array([g in test for g in groups])
        cands = np.unique(stat[~te])
        acc = [np.mean((stat[~te] > c) == y[~te]) for c in cands]
        pred[te] = stat[te] > cands[int(np.argmax(acc))]
    return pred, float(roc_auc_score(y, stat))


def cnn_detector(crops, y, groups, epochs, seed=0):
    import torch
    from torch import nn
    torch.manual_seed(seed)
    torch.set_num_threads(4)
    kv = np.array([[-1, 2, -2, 2, -1], [2, -6, 8, -6, 2], [-2, 8, -12, 8, -2],
                   [2, -6, 8, -6, 2], [-1, 2, -2, 2, -1]], np.float32) / 12
    sq = np.zeros((5, 5), np.float32)
    sq[1:4, 1:4] = np.array([[-1, 2, -1], [2, -4, 2], [-1, 2, -1]]) / 4
    h2 = np.zeros((5, 5), np.float32)
    h2[2, 1:4] = [1, -2, 1]
    hpf = torch.tensor(np.stack([kv, sq, h2, h2.T])[:, None])

    def model():
        def block(i, o, pool=True):
            layers = [nn.Conv2d(i, o, 3, padding=1, bias=False), nn.BatchNorm2d(o), nn.ReLU()]
            return layers + ([nn.AvgPool2d(2)] if pool else [])
        net = nn.Sequential(nn.Conv2d(1, 4, 5, padding=2, bias=False), nn.Hardtanh(-3, 3),
                            *block(4, 8), *block(8, 16), *block(16, 32), *block(32, 64),
                            *block(64, 128), nn.AdaptiveAvgPool2d(1), nn.Flatten(),
                            nn.Linear(128, 2))
        net[0].weight.data.copy_(hpf)
        net[0].weight.requires_grad_(False)
        return net

    x = torch.tensor(crops, dtype=torch.float32)[:, None] - 128
    yt = torch.tensor(y, dtype=torch.long)
    prob = np.zeros(len(y))
    for test in grouped_folds(groups):
        te = np.array([g in test for g in groups])
        tr_idx = np.flatnonzero(~te)
        net = model()
        opt = torch.optim.Adam([p for p in net.parameters() if p.requires_grad], 1e-3)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
        for _ in range(epochs):
            net.train()
            for b in np.array_split(np.random.permutation(tr_idx), max(1, len(tr_idx) // 32)):
                xb = x[b]
                flip = torch.rand(len(b)) < 0.5
                xb[flip] = xb[flip].flip(-1)
                opt.zero_grad()
                nn.functional.cross_entropy(net(xb), yt[b]).backward()
                opt.step()
            sched.step()
        net.eval()
        with torch.no_grad():
            te_idx = np.flatnonzero(te)
            for b in np.array_split(te_idx, max(1, len(te_idx) // 256)):
                prob[b] = torch.softmax(net(x[b]), 1)[:, 1].numpy()
    return prob


def scores(prob, y, groups, unit):
    """Accuracy at 0.5 per frame, P_E = min over thresholds of (FA+MD)/2, per-clip accuracy."""
    from sklearn.metrics import roc_auc_score, roc_curve
    fpr, tpr, _ = roc_curve(y, prob)
    clips = {}
    for p, label, g in zip(prob, y, groups):
        clips.setdefault((g, label), []).append(p)
    clip_acc = np.mean([(np.mean(v) > 0.5) == k[1] for k, v in clips.items()])
    return {'unit': unit, 'n': int(len(y)), 'accuracy': float(np.mean((prob > 0.5) == y)),
            'p_e': float(np.min((fpr + 1 - tpr) / 2)), 'auc': float(roc_auc_score(y, prob)),
            'clip_accuracy': float(clip_acc), 'clips': len(clips)}


def cmd_verify(args):
    """Per PeerTube clip: did PeerTube re-encode it? Compares decoded-frame MD5 with loopback."""
    clips = {}
    for cover in COVERS:
        for clip in ['clean', *(f'marked-{n}' for n in CONFIGS)]:
            folder = args.work / cover
            clips[f'{cover}/{clip}'] = {
                'identical_frames': decoded_md5(folder / f'{clip}.mp4')
                == decoded_md5(folder / f'peertube-{clip}.mp4')}
    report = {'experiment': 'e5-peertube-reencode-check', 'provenance': provenance(),
              'what': 'decoded-frame MD5 of each PeerTube 720p HLS clip vs its loopback clip',
              'clips': len(clips), 'identical': sum(c['identical_frames'] for c in clips.values()),
              'per_clip': clips}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as f:
        f.write(json.dumps(report, indent=2) + '\n')


def cmd_analyse(args):
    channels = ['loopback'] + (['peertube'] if args.peertube else [])
    import sklearn
    import torch
    libraries = {'numpy': np.__version__, 'scikit-learn': sklearn.__version__,
                 'torch': torch.__version__}
    report = {'experiment': 'e5-detectability', 'provenance': provenance() | {'libraries': libraries},
              'cover': f'synthetic: {len(COVERS)} FFmpeg lavfi sources, 1280x720, {FPS} fps, '
                       f'{SECONDS} s each (labelled synthetic, not natural video)',
              'covers': COVERS, 'configs': {k: {kk: vv for kk, vv in v.items() if kk != 'key'}
                                            | {'keyed': 'key' in v} for k, v in CONFIGS.items()},
              'protocol': {'sample_every_frames': SAMPLE_EVERY, 'folds': FOLDS,
                           'split': 'grouped by cover (clean and marked of a cover together)',
                           'crop': CROP, 'crops_per_frame': CROPS_PER_FRAME,
                           'cnn_epochs': args.epochs,
                           'decoder': f'mean of {FPS} frame scores per one-second slot'},
              'max_payload_bytes_per_packet': MAX_PAYLOAD, 'channels': {}}
    if args.peertube:
        first = args.work / next(iter(COVERS))
        report['peertube_direct_upload_is_stream_copy'] = (
            decoded_md5(first / 'clean.mp4') == decoded_md5(first / 'peertube-direct-clean.mp4'))
        report['protocol']['peertube'] = ('clip rewrapped with x264 -qp 0 (lossless), uploaded '
                                          'to ci/peertube v8.3.2, its 720p HLS rendition read')
    configs = args.configs or list(CONFIGS)
    cnn_configs = set(configs if args.cnn_configs is None else args.cnn_configs)
    with Pool(args.jobs) as pool:
        for channel in channels:
            prefix = '' if channel == 'loopback' else 'peertube-'
            jobs = [(args.work / c / f'{prefix}clean.mp4', None, c) for c in COVERS]
            clean = dict(zip(COVERS, pool.map(analyse_clip, jobs)))
            report['channels'][channel] = {}
            for config in configs:
                jobs = [(args.work / c / f'{prefix}marked-{config}.mp4', config, c)
                        for c in COVERS]
                marked = dict(zip(COVERS, pool.map(analyse_clip, jobs)))
                entry = robustness(marked, config, args.work)
                entry['detection'] = detect(clean, marked, config in cnn_configs, args.epochs)
                report['channels'][channel][config] = entry
                print(channel, config, json.dumps(entry), flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as f:
        f.write(json.dumps(report, indent=2, allow_nan=False) + '\n')


def robustness(marked, config, work):
    codec = codec_for(config)
    packets = sum(m['packets'] for m in marked.values())
    ok = sum(m['packets_ok'] for m in marked.values())
    psnr = [json.loads((work / c / 'psnr.json').read_text())[config] for c in marked]
    rate = ok / packets
    return {'blocks_modified_per_frame': int(len(codec.indices)),
            'blocks_modified_fraction': len(codec.indices) / (WIDTH * HEIGHT // 64),
            'payload_bytes_per_slot': MAX_PAYLOAD * codec.bits / CODEWORD_BITS,
            'goodput_bytes_per_slot': MAX_PAYLOAD * codec.bits / CODEWORD_BITS * rate,
            'packets': packets, 'packets_ok': ok, 'packet_success': rate,
            'slot_ber_mean': float(np.mean([m['slot_ber'] for m in marked.values()])),
            'slot_ber_max': float(np.max([m['slot_ber'] for m in marked.values()])),
            'frame_ber_mean': float(np.mean([m['frame_ber'] for m in marked.values()])),
            'embed_psnr_db_mean': float(np.mean(psnr)), 'embed_psnr_db_min': float(np.min(psnr)),
            'frames_per_clip': sorted({m['frames'] for m in marked.values()})}


def detect(clean, marked, with_cnn, epochs):
    def stack(key, per_item=1):
        xs, ys, gs = [], [], []
        for label, side in ((0, clean), (1, marked)):
            for cover, r in side.items():
                xs.append(r[key])
                ys += [label] * len(r[key])
                gs += [cover] * len(r[key])
        return np.concatenate(xs), np.array(ys), gs

    x, y, g = stack('features')
    prob, _ = feature_detector(x, y, g)
    out = {'features': scores(prob, y, g, 'frame')}
    s, y, g = stack('targeted')
    pred, _ = targeted_detector(s, y, g)
    # AUC/P_E from the raw statistic; accuracy from the threshold learned on training covers.
    out['targeted'] = scores(s, y, g, 'frame') | {'accuracy': float(np.mean(pred == y)),
                                                  'clip_accuracy': None}
    if with_cnn:
        c, y, g = stack('crops')
        prob = cnn_detector(c, y, g, epochs)
        frame_g = [f'{gi}#{i // CROPS_PER_FRAME}' for i, gi in enumerate(g)]
        # Average crop probabilities per frame, then score per frame.
        per = {}
        for p, label, fg, gi in zip(prob, y, frame_g, g):
            per.setdefault((fg, label), [gi, []])[1].append(p)
        fp = np.array([np.mean(v[1]) for v in per.values()])
        fy = np.array([k[1] for k in per])
        out['cnn'] = scores(fp, fy, [v[0] for v in per.values()], 'frame') | {
            'crop_accuracy': float(np.mean((prob > 0.5) == y))}
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('command', choices=['build', 'peertube', 'analyse', 'verify'])
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--epochs', type=int, default=8)
    parser.add_argument('--peertube', action='store_true', help='analyse the PeerTube clips too')
    parser.add_argument('--configs', nargs='*')
    parser.add_argument('--cnn-configs', nargs='*')
    args = parser.parse_args()
    args.work = args.work.resolve()
    {'build': cmd_build, 'peertube': cmd_peertube, 'analyse': cmd_analyse,
     'verify': cmd_verify}[args.command](args)


if __name__ == '__main__':
    main()
