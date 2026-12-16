// Reads one record out of the playing data video, in the browser, using the sidecar index (hybrid snapshot).
import { scores, lumaFromRGBA, packBits, rsDecode, parsePacket, hex, CODEWORD } from './decoder.js';

const FRAMES_PER_SLOT = 3; // measured: one frame already decodes with 0 byte errors in Chromium; 3 adds margin

export async function loadSnapshot(base = 'media/') {
  const [index, indices] = await Promise.all([
    fetch(base + 'index.json').then((r) => r.json()),
    fetch(base + 'indices.json').then((r) => r.json()),
  ]);
  return { index, indices: Int32Array.from(indices) };
}

const seek = (video, t) => new Promise((resolve) => {
  video.addEventListener('seeked', resolve, { once: true });
  video.currentTime = t;
});

const sha256 = async (u8) => new Uint8Array(await crypto.subtle.digest('SHA-256', u8));

// onStep(name, detail) drives the UI: frame, bits, packet, record.
export async function readRecord({ video, canvas, snapshot, key, fps = 24, onStep = () => {} }) {
  const entry = snapshot.index.entries.find((e) => e.key === key);
  if (!entry) throw new Error(`No record named ${key}`);
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const started = performance.now();
  const chunks = [];
  let frames = 0, fixed = 0;
  const wasPaused = video.paused;
  video.pause();
  for (let i = 0; i < entry.count; i++) {
    const slot = entry.start + i;
    const total = new Float32Array(CODEWORD * 8);
    for (let k = 0; k < FRAMES_PER_SLOT; k++) {
      await seek(video, slot + (k * Math.floor(fps / FRAMES_PER_SLOT) + 0.5) / fps);
      ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      const s = scores(lumaFromRGBA(ctx.getImageData(0, 0, canvas.width, canvas.height).data), snapshot.indices);
      for (let j = 0; j < s.length; j++) total[j] += s[j] / FRAMES_PER_SLOT;
      frames++;
      onStep('frame', { slot, frame: k, time: video.currentTime });
    }
    const raw = packBits(total);
    onStep('bits', { slot, scores: total, raw });
    const { data, errors } = rsDecode(raw);
    fixed += errors.length;
    const packet = parsePacket(data);
    const dv = new DataView(packet.payload.buffer, packet.payload.byteOffset);
    const header = {
      kind: packet.kind, snapshot: hex(packet.snapshot),
      indexId: hex(packet.payload.slice(0, 16)), keyId: hex(packet.payload.slice(16, 24)),
      sequence: dv.getUint16(24), count: dv.getUint16(26),
    };
    const keyId = hex((await sha256(new TextEncoder().encode(key))).slice(0, 8));
    if (packet.kind !== 4 || header.snapshot !== snapshot.index.snapshot || header.keyId !== keyId
        || header.indexId !== snapshot.index.root_digest.slice(0, 32) || header.sequence !== i || header.count !== entry.count)
      throw new Error('Record identity mismatch');
    chunks.push(packet.payload.slice(28));
    onStep('packet', { slot, positions: errors, header, raw, corrected: data });
  }
  const value = new Uint8Array(chunks.reduce((n, c) => n + c.length, 0));
  chunks.reduce((o, c) => (value.set(c, o), o + c.length), 0);
  const digest = hex(await sha256(value));
  const ok = value.length === entry.length && digest === entry.sha256;
  const result = { key, value, text: new TextDecoder().decode(value), ok, digest, expected: entry.sha256,
                   slots: entry.count, frames, fixed, ms: Math.round(performance.now() - started) };
  onStep('record', result);
  if (!wasPaused) video.play();
  if (!ok) throw new Error('Record length or SHA-256 mismatch');
  return result;
}
