// Browser port of streaming_db's read path (dct-v1 profile): pixels -> bits -> Reed–Solomon -> packet -> record.
// Mirrors streaming_db/codec.py, packet.py and store.py's external (sidecar) read.

export const WIDTH = 1280, HEIGHT = 720, REPETITIONS = 6, STRENGTH = 32, CODEWORD = 255, BODY = 223;

// Weight matrix so that sum(W * block) == C[2,3] - C[3,2] for an orthonormal 8x8 DCT-II.
const W = new Float32Array(64);
{
  const c = (k, n) => Math.cos(((2 * n + 1) * k * Math.PI) / 16) * 0.5; // alpha(k)=1/2 for k>0
  for (let y = 0; y < 8; y++) for (let x = 0; x < 8; x++) W[y * 8 + x] = c(2, y) * c(3, x) - c(3, y) * c(2, x);
}

// luma: Float32Array/Uint8Array of WIDTH*HEIGHT. Returns per-bit scores (CODEWORD*8), averaged over repetitions.
export function scores(luma, indices) {
  const bits = CODEWORD * 8, out = new Float32Array(bits), cols = WIDTH / 8, lim = STRENGTH * 2;
  for (let i = 0; i < indices.length; i++) {
    const b = indices[i], by = (b / cols) | 0, bx = b % cols;
    let s = 0, base = by * 8 * WIDTH + bx * 8;
    for (let y = 0; y < 8; y++, base += WIDTH) for (let x = 0; x < 8; x++) s += W[y * 8 + x] * luma[base + x];
    out[(i / REPETITIONS) | 0] += Math.max(-lim, Math.min(lim, s)) / REPETITIONS;
  }
  return out;
}

export function lumaFromRGBA(rgba) {
  const n = WIDTH * HEIGHT, y = new Float32Array(n);
  for (let i = 0, j = 0; i < n; i++, j += 4) y[i] = 0.2126 * rgba[j] + 0.7152 * rgba[j + 1] + 0.0722 * rgba[j + 2];
  return y;
}

export function packBits(total) {
  const out = new Uint8Array(CODEWORD);
  for (let i = 0; i < total.length; i++) if (total[i] > 0) out[i >> 3] |= 0x80 >> (i & 7);
  return out;
}

// ---- Reed–Solomon RS(255,223) over GF(2^8), prim 0x11d, generator 2, fcr 0 (reedsolo defaults) ----
const EXP = new Uint8Array(512), LOG = new Uint8Array(256);
{ let x = 1; for (let i = 0; i < 255; i++) { EXP[i] = x; LOG[x] = i; x <<= 1; if (x & 0x100) x ^= 0x11d; }
  for (let i = 255; i < 512; i++) EXP[i] = EXP[i - 255]; }
const mul = (a, b) => (a && b ? EXP[LOG[a] + LOG[b]] : 0);
const div = (a, b) => (a ? EXP[(LOG[a] + 255 - LOG[b]) % 255] : 0);
const pow2 = (e) => EXP[((e % 255) + 255) % 255];
// Polynomials: index 0 = highest degree (reedsolo convention).
const polyEval = (p, x) => { let y = p[0]; for (let i = 1; i < p.length; i++) y = mul(y, x) ^ p[i]; return y; };

export function rsDecode(cw, nsym = CODEWORD - BODY) {
  const msg = Uint8Array.from(cw), n = msg.length;
  const synd = new Uint8Array(nsym);
  let clean = true;
  for (let i = 0; i < nsym; i++) { synd[i] = polyEval(msg, pow2(i)); if (synd[i]) clean = false; }
  if (clean) return { data: msg.slice(0, n - nsym), errors: [] };
  // Berlekamp–Massey (lowest-degree-first arrays here)
  let C = [1], B = [1], L = 0, m = 1, b = 1;
  for (let k = 0; k < nsym; k++) {
    let d = synd[k];
    for (let i = 1; i <= L; i++) d ^= mul(C[i] || 0, synd[k - i]);
    if (d === 0) { m++; continue; }
    const T = C.slice(), coef = div(d, b);
    while (C.length < B.length + m) C.push(0);
    for (let i = 0; i < B.length; i++) C[i + m] ^= mul(coef, B[i]);
    if (2 * L <= k) { L = k + 1 - L; B = T; b = d; m = 1; } else m++;
  }
  while (C.length > L + 1) C.pop();
  if (2 * L > nsym) throw new Error('Uncorrectable Reed–Solomon packet');
  // Chien search: error at position p (0 = first byte) has locator X = 2^(n-1-p)
  const pos = [];
  for (let p = 0; p < n; p++) {
    const xinv = pow2(-(n - 1 - p));
    let v = 0; for (let i = C.length - 1; i >= 0; i--) v = mul(v, xinv) ^ C[i];
    if (v === 0) pos.push(p);
  }
  if (pos.length !== L) throw new Error('Uncorrectable Reed–Solomon packet');
  // Forney: Omega = S(x) * Lambda(x) mod x^nsym (low-first)
  const omega = new Uint8Array(nsym);
  for (let i = 0; i < nsym; i++) for (let j = 0; j <= i && j < C.length; j++) omega[i] ^= mul(C[j], synd[i - j]);
  for (const p of pos) {
    const X = pow2(n - 1 - p), xinv = div(1, X);
    let num = 0; for (let i = nsym - 1; i >= 0; i--) num = mul(num, xinv) ^ omega[i];
    let den = 0; for (let i = 1; i < C.length; i += 2) den ^= mul(C[i], pow2(-(n - 1 - p) * (i - 1)));
    if (!den) throw new Error('Uncorrectable Reed–Solomon packet');
    msg[p] ^= mul(X, div(num, den)); // fcr = 0
  }
  for (let i = 0; i < nsym; i++) if (polyEval(msg, pow2(i))) throw new Error('Uncorrectable Reed–Solomon packet');
  return { data: msg.slice(0, n - nsym), errors: pos };
}

// ---- packet: '>4sBB16sH' header, payload, zero pad, CRC-32 over body[:-4] ----
const CRC = new Uint32Array(256);
for (let i = 0; i < 256; i++) { let c = i; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; CRC[i] = c >>> 0; }
const crc32 = (u8) => { let c = 0xffffffff; for (const x of u8) c = CRC[(c ^ x) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };

export function parsePacket(body) {
  const dv = new DataView(body.buffer, body.byteOffset, body.byteLength);
  const magic = String.fromCharCode(...body.slice(0, 4)), version = body[4], kind = body[5];
  const snapshot = body.slice(6, 22), length = dv.getUint16(22);
  if (magic !== 'VDB1' || version !== 1 || length > BODY - 24 - 4 || crc32(body.slice(0, BODY - 4)) !== dv.getUint32(BODY - 4))
    throw new Error('Invalid packet header or checksum');
  return { kind, snapshot, payload: body.slice(24, 24 + length) };
}

export const hex = (u8) => Array.from(u8, (x) => x.toString(16).padStart(2, '0')).join('');
