// streaming-db for the browser: reads records out of the frames of a <video> element.
// One file, no dependencies. Usage and limits: README.md in this folder.
// SPDX-License-Identifier: Apache-2.0
//
// Mirrors the read path of the Python package: codec.py, packet.py, index.py (v2 to v4),
// store.py (embedded mode), crypto.py and schema.py.

/** Every failure the library reports. `code` is one of: unreadable, corrupt, unsupported,
 *  encrypted, not-encrypted, wrong-key, schema, hidden-keys, usage. */
export class StreamingDBError extends Error {
  constructor(code, message) { super(message); this.name = 'StreamingDBError'; this.code = code; }
}
const fail = (code, message) => { throw new StreamingDBError(code, message); };

const view = (u8) => new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
const utf8 = (text) => new TextEncoder().encode(text);
const strict = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const text = (u8) => { try { return strict.decode(u8); } catch { return fail('corrupt', 'Invalid UTF-8'); } };
export const hex = (u8) => Array.from(u8, (x) => x.toString(16).padStart(2, '0')).join('');
const sha256 = async (u8) => hex(new Uint8Array(await crypto.subtle.digest('SHA-256', u8)));

// ---- Codec: pixels to bits ----

export const WIDTH = 1280, HEIGHT = 720, CODEWORD = 255;
const BODY = 223, LIMIT = 64; // LIMIT: twice the embedding strength, as in codec.py

// pairs: (u1, v1, u2, v2), a bit is the sign of c[u1,v1] - c[u2,v2]. dct-sync-v1 reads as dct-v1
// while the picture is neither cropped nor rescaled.
const PROFILES = {
  'dct-v1': { pairs: [[2, 3, 3, 2]], copies: 6, lanes: 1, scale: 1 },
  'dct-v2': { pairs: [[2, 3, 3, 2], [1, 4, 4, 1]], copies: 2, lanes: 7, scale: 1 },
  'dct-rend-v1': { pairs: [[1, 2, 2, 1], [2, 3, 3, 2], [1, 3, 3, 1]], copies: 5, lanes: 1, scale: 2 },
};

// numpy.random.default_rng(2026).permutation(n)[:count]: PCG64, then Fisher-Yates from the top.
function permutation(n, count) {
  const mask = (1n << 128n) - 1n, low = 0xffffffffffffffffn;
  let state = 185168654372936159333097075870931536645n, spare = null;
  const next32 = () => {
    if (spare !== null) { const x = spare; spare = null; return x; }
    state = (state * 0x2360ed051fc65da44385df649fccf645n + 253583831573602660626028118101560951819n) & mask;
    const x = (state >> 64n) ^ (state & low), turn = state >> 122n;
    const out = ((x >> turn) | (x << (64n - turn))) & low;
    spare = Number(out >> 32n);
    return Number(out & 0xffffffffn);
  };
  const items = Int32Array.from({ length: n }, (_, i) => i);
  for (let i = n - 1; i > 0; i--) {
    const bits = 2 ** (32 - Math.clz32(i)) - 1, kept = items[i];
    let j;
    do j = (next32() & bits) >>> 0; while (j > i);
    items[i] = items[j]; items[j] = kept;
  }
  return items.slice(0, count);
}

export class Codec {
  constructor(name) {
    Object.assign(this, { name }, PROFILES[name]);
    this.width = WIDTH / this.scale;
    this.blocks = (this.width * HEIGHT) / this.scale / 64;
    this.bits = CODEWORD * 8 * this.lanes;
    /** For every copy of every bit: pair * blocks + block. */
    this.positions = permutation(this.blocks * this.pairs.length, this.bits * this.copies);
    const basis = (k, n) => Math.cos(((2 * n + 1) * k * Math.PI) / 16) / 2;
    this.weights = this.pairs.map(([u1, v1, u2, v2]) => Float32Array.from({ length: 64 }, (_, i) =>
      basis(u1, i >> 3) * basis(v1, i & 7) - basis(u2, i >> 3) * basis(v2, i & 7)));
  }

  /** Scores one frame of luma. Returns the mean score of each bit, positive for 1, and how well
   *  the copies agree (0 to 1), which tells clean frames from damaged ones. */
  scores(luma) {
    const { positions, copies, blocks, width, weights } = this, columns = width / 8;
    const mean = new Float32Array(this.bits);
    let power = 0, pairs = 0;
    for (let bit = 0, i = 0; bit < mean.length; bit++) {
      let sum = 0;
      for (let copy = 0; copy < copies; copy++, i++) {
        const block = positions[i] % blocks, w = weights[(positions[i] / blocks) | 0];
        let at = ((block / columns) | 0) * 8 * width + (block % columns) * 8, s = 0;
        for (let y = 0; y < 64; y += 8, at += width) {
          s += w[y] * luma[at] + w[y + 1] * luma[at + 1] + w[y + 2] * luma[at + 2] + w[y + 3] * luma[at + 3]
            + w[y + 4] * luma[at + 4] + w[y + 5] * luma[at + 5] + w[y + 6] * luma[at + 6] + w[y + 7] * luma[at + 7];
        }
        s = Math.max(-LIMIT, Math.min(LIMIT, s));
        sum += s; power += s * s;
      }
      pairs += sum * sum;
      mean[bit] = sum / copies;
    }
    return { mean, agreement: Math.max(0, (pairs - power) / ((copies - 1) * power + 1e-6)) };
  }
}
const codecs = {};
const codec = (name) => (codecs[name] ??= new Codec(name));

export function lumaFromRGBA(rgba) {
  const luma = new Float32Array(rgba.length / 4);
  for (let i = 0, j = 0; i < luma.length; i++, j += 4)
    luma[i] = 0.2126 * rgba[j] + 0.7152 * rgba[j + 1] + 0.0722 * rgba[j + 2];
  return luma;
}

function halve(luma) {
  const out = new Float32Array(luma.length / 4), w = WIDTH / 2;
  for (let y = 0; y < HEIGHT / 2; y++) for (let x = 0; x < w; x++) {
    const i = y * 2 * WIDTH + x * 2;
    out[y * w + x] = (luma[i] + luma[i + 1] + luma[i + WIDTH] + luma[i + WIDTH + 1]) / 4;
  }
  return out;
}

/** The codeword bytes of one lane. */
export function packBits(scores, lane = 0) {
  const out = new Uint8Array(CODEWORD), from = lane * CODEWORD * 8;
  for (let i = 0; i < CODEWORD * 8; i++) if (scores[from + i] > 0) out[i >> 3] |= 0x80 >> (i & 7);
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
const uncorrectable = () => fail('corrupt', 'Uncorrectable Reed–Solomon packet');

/** Repairs up to 16 wrong bytes. Returns the data bytes and the positions that were wrong. */
export function rsDecode(codeword) {
  const msg = Uint8Array.from(codeword), n = msg.length, nsym = CODEWORD - BODY;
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
  if (2 * L > nsym) uncorrectable();
  // Chien search: error at position p (0 = first byte) has locator X = 2^(n-1-p)
  const pos = [];
  for (let p = 0; p < n; p++) {
    const xinv = pow2(-(n - 1 - p));
    let v = 0; for (let i = C.length - 1; i >= 0; i--) v = mul(v, xinv) ^ C[i];
    if (v === 0) pos.push(p);
  }
  if (pos.length !== L) uncorrectable();
  // Forney: Omega = S(x) * Lambda(x) mod x^nsym (low-first)
  const omega = new Uint8Array(nsym);
  for (let i = 0; i < nsym; i++) for (let j = 0; j <= i && j < C.length; j++) omega[i] ^= mul(C[j], synd[i - j]);
  for (const p of pos) {
    const X = pow2(n - 1 - p), xinv = div(1, X);
    let num = 0; for (let i = nsym - 1; i >= 0; i--) num = mul(num, xinv) ^ omega[i];
    let den = 0; for (let i = 1; i < C.length; i += 2) den ^= mul(C[i], pow2(-(n - 1 - p) * (i - 1)));
    if (!den) uncorrectable();
    msg[p] ^= mul(X, div(num, den)); // fcr = 0
  }
  for (let i = 0; i < nsym; i++) if (polyEval(msg, pow2(i))) uncorrectable();
  return { data: msg.slice(0, n - nsym), errors: pos };
}

// ---- Packet: '>4sBB16sH' header, payload, zero pad, CRC-32 over all but the last 4 bytes ----

const CRC = new Uint32Array(256);
for (let i = 0; i < 256; i++) { let c = i; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; CRC[i] = c >>> 0; }
const crc32 = (u8) => { let c = 0xffffffff; for (const x of u8) c = CRC[(c ^ x) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };

/** Returns { kind, snapshot, payload }; kind is 1 bootstrap, 2 index page, 3 index leaf, 4 data. */
export function parsePacket(body) {
  const v = view(body), length = v.getUint16(22), kind = body[5];
  if (v.getUint32(0) !== 0x56444231 || body[4] !== 1 || kind < 1 || kind > 4 || length > BODY - 28 // 'VDB1'
      || crc32(body.subarray(0, BODY - 4)) !== v.getUint32(BODY - 4))
    fail('corrupt', 'Invalid packet header or checksum');
  return { kind, snapshot: hex(body.subarray(6, 22)), payload: body.slice(24, 24 + length) };
}

// ---- Snapshot: index and records, rebuilt from packets alone ----

const HEADER = 28, CHUNK = BODY - 28 - HEADER, MAX_VALUE_V3 = 4096;

// Keys are sorted by code point, which UTF-16 comparison gets wrong above U+FFFF.
function after(a, b) {
  const x = [...a], y = [...b];
  for (let i = 0; i < x.length && i < y.length; i++) if (x[i] !== y[i]) return x[i].codePointAt(0) > y[i].codePointAt(0);
  return x.length > y.length;
}

// `packet(slot)` is passed to each method: it resolves to a packet, or rejects when it cannot.
class Snapshot {
  #root = null;
  #pages = new Map();

  async root(packet) {
    if (this.#root) return this.#root;
    let problem;
    for (const slot of [0, 1]) { // two copies of the bootstrap
      try {
        const boot = await packet(slot), raw = boot.payload, version = raw[0];
        if (boot.kind !== 1 || !raw.length) fail('corrupt', 'The video has no bootstrap packet');
        if (version < 2 || version > 4) fail('unsupported', `Unsupported index version ${version}`);
        if (raw.length !== 39) fail('corrupt', 'Invalid bootstrap packet');
        const v = view(raw), root = { snapshot: boot.snapshot, version, slots: v.getUint16(2),
          pages: v.getUint16(4), height: raw[6], digest: hex(raw.subarray(7)) };
        if (root.height < 1 || root.height > 8 || root.pages < 1 || root.pages > root.slots - 2)
          fail('corrupt', 'Invalid bootstrap packet');
        await this.#page(root, { slot: 2, digest: root.digest }, root.height - 1, packet);
        return (this.#root ??= root);
      } catch (error) {
        if (!(error instanceof StreamingDBError) || error.code === 'unsupported') throw error;
        if (!problem || error.code === 'missing') problem = error;
      }
    }
    throw problem;
  }

  async #page(root, ref, level, packet) {
    if (this.#pages.has(ref.slot)) return this.#pages.get(ref.slot);
    const { kind, snapshot, payload: raw } = await packet(ref.slot);
    if (snapshot !== root.snapshot || !(await sha256(raw)).startsWith(ref.digest)
        || kind !== (level ? 2 : 3) || raw[0] !== level || !raw[1])
      fail('corrupt', 'An index page does not match its parent');
    const v = view(raw), items = [];
    try {
      let p = 2;
      for (let i = 0; i < raw[1]; i++) {
        const key = text(raw.subarray(p + 1, p + 1 + raw[p]));
        p += 1 + raw[p];
        if (level) {
          items.push({ key, slot: v.getUint16(p), digest: hex(raw.subarray(p + 2, p + 18)) });
          p += 18;
        } else {
          const start = v.getUint16(p);
          let count, length = 0, moment = null, tokens = null;
          if (root.version === 4) {
            p += 2;
            for (let unit = 1, more = true; more; unit *= 128, p++) { length += (v.getUint8(p) & 127) * unit; more = raw[p] > 127; }
            count = Math.max(1, Math.ceil(length / CHUNK));
            const end = p + 1 + v.getUint8(p);
            for (p++; p < end; p += 2 + raw[p + 1]) { // extras: tag, size, bytes
              if (raw[p] >= 128) fail('unsupported', `Unsupported index entry extra ${raw[p]}`);
              if (raw[p] === 1) moment = v.getUint32(p + 2) / 1000;
              if (raw[p] === 2) tokens = raw.slice(p + 2, p + 2 + raw[p + 1]);
            }
            if (p !== end) throw new RangeError();
          } else {
            count = raw[p + 2]; length = v.getUint16(p + 3); p += 5;
          }
          items.push({ key, start, count, length, moment, tokens, sha256: hex(raw.subarray(p, p + 32)) });
          p += 32;
        }
      }
      if (p !== raw.length) throw new RangeError();
    } catch (error) {
      if (error instanceof RangeError) fail('corrupt', 'An index page has the wrong length');
      throw error;
    }
    for (const e of items) {
      if (level ? e.slot <= ref.slot || e.slot >= 2 + root.pages
        : e.start < 2 + root.pages || e.start + e.count > root.slots || (root.version < 4 && e.length > MAX_VALUE_V3)
          || e.count !== Math.max(1, Math.ceil(e.length / CHUNK)))
        fail('corrupt', 'An index entry is out of bounds');
    }
    this.#pages.set(ref.slot, items);
    return items;
  }

  /** The index entry of one key, reading only the pages on its path; undefined if absent. */
  async entry(key, packet) {
    const root = await this.root(packet);
    let ref = { slot: 2, digest: root.digest };
    for (let level = root.height - 1; level > 0; level--) {
      ref = (await this.#page(root, ref, level, packet)).find((child) => !after(key, child.key));
      if (!ref) return undefined;
    }
    return (await this.#page(root, ref, 0, packet)).find((e) => e.key === key);
  }

  /** Every index entry, in key order. */
  async entries(packet) {
    const root = await this.root(packet), seen = new Set();
    let level = [{ slot: 2, digest: root.digest }];
    for (let depth = root.height - 1; depth >= 0; depth--) {
      const next = [];
      for (const ref of level) {
        if (seen.has(ref.slot)) fail('corrupt', 'An index page has two parents');
        seen.add(ref.slot);
        next.push(...await this.#page(root, ref, depth, packet));
      }
      level = next;
    }
    return level;
  }

  /** The value of one entry, checked against its SHA-256. */
  async value(entry, packet) {
    const root = await this.root(packet);
    // Index v3 and v4 bind a record's packets to its own digest, v2 to the whole snapshot.
    const own = root.version >= 3, snapshot = own ? entry.sha256.slice(0, 32) : root.snapshot;
    const index = own ? entry.sha256.slice(32) : root.digest.slice(0, 32);
    const id = (await sha256(utf8(entry.key))).slice(0, 16);
    const value = new Uint8Array(entry.length);
    for (let i = 0, at = 0; i < entry.count; i++) {
      const { kind, snapshot: found, payload } = await packet(entry.start + i);
      if (kind !== 4 || found !== snapshot || payload.length < HEADER || hex(payload.subarray(0, 24)) !== index + id
          || view(payload).getUint16(24) !== i || view(payload).getUint16(26) !== entry.count)
        fail('corrupt', `Record ${entry.key} does not belong to this index`);
      const chunk = payload.subarray(HEADER);
      if (at + chunk.length > value.length) fail('corrupt', `Record ${entry.key} is too long`);
      value.set(chunk, at);
      at += chunk.length;
    }
    if (await sha256(value) !== entry.sha256) fail('corrupt', `Record ${entry.key} fails its SHA-256 check`);
    return value;
  }
}

// ---- VideoDB: frames to packets ----

// Where in a second to sample when seeking, best spread first. The ends are avoided everywhere,
// because a re-encoded frame there can mix two seconds.
const SAMPLES = [0.5, 0.3, 0.7, 0.4, 0.6, 0.8, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75];
const FIRST = 0.2, LAST = 0.85, SEEK_TIMEOUT = 30000;

/** Records inside the video that `video` plays. Events, all with their data in `detail`:
 *  'packet' { second, lane, repaired }, 'index' (see `index`), 'record' (see `records`) and
 *  'error' (a StreamingDBError; logged to the console unless a listener calls preventDefault). */
export class VideoDB extends EventTarget {
  #video; #context; #secret; #snapshot = new Snapshot(); #codec = null;
  #packets = new Map(); // window * lanes + lane -> packet
  #sums = new Map(); // window -> { profile name -> { plain, weighted } }
  #entries = null; #owners = new Set(); // slots that hold records, once the index is known
  #failed = new Set(); #watchers = 0; #run = null; #seeking = false; #queue = Promise.resolve(); #busy = false;

  /** Set once the whole index is read: { seconds, indexSeconds, records: [{ key, length, sha256, seconds, moment, tokens }] }.
   *  seconds: where the data is stored. moment: the second it belongs to, or null.
   *  tokens: what Model.query tests to skip records, or null. */
  index = null;
  /** Records read so far: key -> { key, value, sha256, seconds, moment }. Encrypted values stay sealed. */
  records = new Map();

  constructor(video, key, hideKeys) {
    super();
    if (!globalThis.crypto?.subtle) fail('usage', 'streaming-db needs a secure page (https:// or localhost)');
    if (hideKeys && !key) fail('usage', 'hideKeys needs an encryption key');
    this.#video = video;
    this.#secret = key ? new Secret(key) : null;
    this.hideKeys = hideKeys;
    const canvas = document.createElement('canvas');
    this.#context = canvas.getContext('2d', { willReadFrequently: true });
  }

  /** Typed access to the records of one schema: { primaryKey, fields, name?, version? }. */
  model(schema) { return new Model(this, this.#secret, schema); }

  /** Reads frames as the video plays. Returns a function that stops it. */
  watch() {
    let active = true;
    if (this.#watchers++ === 0) this.#loop();
    return () => {
      if (active && --this.#watchers === 0) this.#run = null;
      active = false;
    };
  }

  #loop() {
    const video = this.#video, run = (this.#run = {});
    const frame = (time) => {
      if (this.#run !== run) return;
      next();
      const part = time % 1;
      if (video.paused || this.#seeking || part < FIRST || part > LAST) return;
      try {
        if (this.#ingest(Math.floor(time))) this.#advance();
      } catch (error) {
        this.#run = null; // for example a cross-origin video: no later frame can work either
        this.report(error);
      }
    };
    const next = () => (video.requestVideoFrameCallback
      ? video.requestVideoFrameCallback((_, meta) => frame(meta.mediaTime))
      : requestAnimationFrame(() => frame(video.currentTime)));
    next();
  }

  // Reads what the packets so far allow; a packet that has not been seen yet ends that attempt.
  async #advance() {
    if (this.#busy) { this.#busy = 'again'; return; }
    const cached = async (slot) => this.#packets.get(this.#place(slot)) ?? fail('missing', '');
    do {
      this.#busy = true;
      for (const entry of this.#entries ?? [null]) {
        const id = entry?.key ?? null; // null stands for the index itself
        if (this.#failed.has(id) || (entry && (this.records.has(id)
          || this.#span(entry).some((slot) => !this.#packets.has(this.#place(slot)))))) continue;
        try {
          if (entry) await this.#record(entry, cached);
          else { await this.#list(cached); this.#busy = 'again'; }
        } catch (error) {
          if (error.code === 'missing') continue;
          this.#failed.add(id);
          this.report(error);
        }
      }
    } while (this.#busy === 'again');
    this.#busy = false;
  }

  #place(slot) { // media.locate: with several lanes, the second bootstrap copy lives in window 1
    const { lanes } = this.#codec, slots = this.#slots;
    return lanes > 1 && slots !== lanes && (slot === 1 || slot === lanes) ? lanes + 1 - slot : slot;
  }
  #slots = 0; // 0 until the bootstrap is known

  async #list(packet) {
    if (this.#entries) return this.#entries;
    const root = await this.#snapshot.root(packet), entries = await this.#snapshot.entries(packet);
    if (this.#entries) return this.#entries;
    this.#slots = root.slots;
    const { lanes } = this.#codec;
    const pages = Array.from({ length: 2 + root.pages }, (_, slot) => slot);
    this.index = { seconds: root.slots / lanes, indexSeconds: this.#seconds(pages),
      records: entries.map((e) => ({ key: e.key, length: e.length, sha256: e.sha256, seconds: this.#seconds(this.#span(e)), moment: e.moment, tokens: e.tokens })) };
    for (const e of entries) for (const slot of this.#span(e)) this.#owners.add(this.#place(slot));
    this.#entries = entries;
    this.dispatchEvent(new CustomEvent('index', { detail: this.index }));
    return entries;
  }

  #span(entry) { return Array.from({ length: entry.count }, (_, i) => entry.start + i); }
  #seconds(slots) {
    return [...new Set(slots.map((slot) => Math.floor(this.#place(slot) / this.#codec.lanes)))].sort((a, b) => a - b);
  }

  async #record(entry, packet) {
    const value = this.records.get(entry.key)?.value ?? await this.#snapshot.value(entry, packet);
    if (!this.records.has(entry.key)) {
      const record = { key: entry.key, value, sha256: entry.sha256, seconds: this.#seconds(this.#span(entry)), moment: entry.moment };
      this.records.set(entry.key, record);
      this.dispatchEvent(new CustomEvent('record', { detail: record }));
    }
    return this.records.get(entry.key);
  }

  /** Reads one record by its index key, seeking to the seconds that hold it. The stored bytes come
   *  back as they are, encrypted or not; undefined if there is no such key. */
  get(key) {
    return this.#seek(async (packet) => {
      const entry = await this.#snapshot.entry(key, packet);
      return entry && this.#record(entry, packet);
    });
  }

  /** Reads the whole index, seeking if needed. */
  async readIndex() {
    if (!this.index) await this.#seek((packet) => this.#list(packet));
    return this.index;
  }

  // Runs `task` with a packet source that seeks, then puts the video back. One task at a time.
  #seek(task) {
    const run = this.#queue.then(async () => {
      const video = this.#video;
      let before = null;
      try {
        return await task(async (slot) => {
          if (!before) {
            const known = this.#codec && this.#packets.get(this.#place(slot));
            if (known) return known;
            if (video.readyState < 1) await settled(video, 'loadedmetadata', () => { if (video.networkState === 0) video.load(); });
            before = { time: video.currentTime, playing: !video.paused && !video.ended };
            this.#seeking = true;
            video.pause();
          }
          return this.#find(slot);
        });
      } finally {
        if (before) {
          video.currentTime = before.time;
          this.#seeking = false;
          if (before.playing) video.play().catch(() => {});
        }
      }
    });
    this.#queue = run.catch(() => {});
    return run;
  }

  async #find(slot) {
    const video = this.#video;
    // Slot 1 is the only one read before the lane count is known; it is always in second 1 then.
    const where = () => (this.#codec ? this.#place(slot) : slot);
    const second = () => (this.#codec ? Math.floor(where() / this.#codec.lanes) : slot);
    const lookup = () => (this.#codec ? this.#packets.get(where()) : undefined);
    for (const part of SAMPLES) {
      if (lookup()) return lookup();
      const window = second();
      if (window >= video.duration) break;
      const shown = await showFrame(video, Math.min(window + part, video.duration));
      if (Math.floor(shown) === window) this.#ingest(window, true);
    }
    return lookup() ?? fail('unreadable', `Second ${second()} of the video could not be read `
      + `(the player shows ${video.videoWidth}x${video.videoHeight}; most videos need their 1280x720 stream)`);
  }

  // Adds the frame on screen to its second and decodes what it can. Returns whether a packet is new.
  #ingest(window, wanted = false) {
    const { videoWidth: w, videoHeight: h } = this.#video;
    const native = w === WIDTH && h === HEIGHT;
    // dct-rend-v1 reads any 16:9 stream from 360p up; the others need the exact 720p grid.
    if (!native && (h < HEIGHT / 2 || Math.abs(w * 9 - h * 16) > h / 10)) return false;
    if (!wanted && this.#entries && !this.#open(window)) return false;
    const names = (this.#codec ? [this.#codec.name] : Object.keys(PROFILES))
      .filter((name) => native || PROFILES[name].scale === 2);
    if (!names.length) return false;

    const context = this.#context, { canvas } = context;
    const width = native ? WIDTH : WIDTH / 2, height = native ? HEIGHT : HEIGHT / 2;
    if (canvas.width !== width || canvas.height !== height) { canvas.width = width; canvas.height = height; }
    let rgba;
    try {
      context.drawImage(this.#video, 0, 0, width, height);
      rgba = context.getImageData(0, 0, width, height).data;
    } catch (error) {
      if (error.name !== 'SecurityError') throw error;
      fail('usage', 'The browser blocks reading this video. Set crossorigin="anonymous" on the <video> before its '
        + 'source, and have the video host send CORS headers');
    }
    const luma = lumaFromRGBA(rgba);
    let half = native ? null : luma;
    if (!this.#sums.has(window)) this.#sums.set(window, {});
    const sums = this.#sums.get(window);
    let found = false;
    for (const name of names) {
      const c = codec(name);
      const { mean, agreement } = c.scores(c.scale === 1 ? luma : (half ??= halve(luma)));
      const sum = (sums[name] ??= { plain: new Float32Array(c.bits), weighted: new Float32Array(c.bits) });
      for (let i = 0; i < mean.length; i++) { sum.plain[i] += mean[i]; sum.weighted[i] += agreement * agreement * mean[i]; }
      for (let lane = 0; lane < c.lanes; lane++) {
        if (this.#codec && this.#packets.has(window * c.lanes + lane)) continue;
        for (const mix of [sum.plain, sum.weighted]) {
          let packet, repaired;
          try {
            const { data, errors } = rsDecode(packBits(mix, lane));
            packet = parsePacket(data); repaired = errors.length;
          } catch { continue; } // not readable yet, or nothing stored here
          this.#codec = c;
          this.#packets.set(window * c.lanes + lane, packet);
          this.dispatchEvent(new CustomEvent('packet', { detail: { second: window, lane, repaired } }));
          found = true;
          break;
        }
      }
      if (found) break; // the packet's checksum settles which profile this video uses
    }
    if (this.#entries && !this.#open(window)) this.#sums.delete(window);
    return found;
  }

  // Whether a second still holds record packets that have not been read.
  #open(window) {
    const { lanes } = this.#codec;
    for (let place = window * lanes; place < (window + 1) * lanes; place++)
      if (this.#owners.has(place) && !this.#packets.has(place)) return true;
    return false;
  }

  report(error) {
    if (this.dispatchEvent(new CustomEvent('error', { detail: error, cancelable: true }))) console.error(error);
  }
}

/** Opens the records in the video a <video> element plays.
 *  key: the dataset's encryption key, 32 bytes or the base64 text `streaming-db keygen` writes.
 *  hideKeys: true for datasets written with hide_keys=True. */
export function openVideo(video, { key = null, hideKeys = false } = {}) { return new VideoDB(video, key, hideKeys); }

function settled(video, event, start) {
  return new Promise((resolve, reject) => {
    const finish = (error) => {
      clearTimeout(timer);
      video.removeEventListener(event, done); video.removeEventListener('error', broken);
      if (error) reject(new StreamingDBError('unreadable', error)); else resolve();
    };
    const done = () => finish(), broken = () => finish(`The video failed to load: ${video.error?.message || 'unknown error'}`);
    const timer = setTimeout(finish, SEEK_TIMEOUT, 'The video did not respond to a seek within 30 seconds');
    video.addEventListener(event, done); video.addEventListener('error', broken);
    start();
  });
}

// Seeks and resolves to the media time of the frame that is then on screen.
async function showFrame(video, time) {
  let shown, painted = () => {};
  const handle = video.requestVideoFrameCallback?.((_, meta) => { shown = meta.mediaTime; painted(); });
  await settled(video, 'seeked', () => { video.currentTime = time; });
  // Some browsers paint just after 'seeked'. A hidden tab, or the same frame again, never paints.
  if (handle !== undefined && shown === undefined) await new Promise((resolve) => { painted = resolve; setTimeout(resolve, 100); });
  if (handle !== undefined) video.cancelVideoFrameCallback(handle);
  return shown ?? video.currentTime;
}

// ---- Encryption (crypto.py) ----

const HIDDEN = /^~[A-Za-z0-9_-]{24}$/;
const sealed = (u8) => u8.length > 3 && view(u8).getUint32(0) === 0x53444245; // 'SDBE'

async function hmac(raw, ...parts) {
  const mac = await crypto.subtle.importKey('raw', raw, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await crypto.subtle.sign('HMAC', mac, joined(...parts)));
}
const joined = (...parts) => Uint8Array.from(parts.flatMap((part) => [...(typeof part === 'string' ? utf8(part) : part)]));

class Secret {
  #raw; #aes; #mac;
  constructor(key) {
    let raw = key;
    if (typeof key === 'string') {
      try { raw = Uint8Array.from(atob(key.trim()), (c) => c.charCodeAt(0)); } catch { raw = null; }
    }
    if (!(raw instanceof Uint8Array) || raw.length !== 32) fail('usage', 'The key must be 32 bytes, or base64 text of 32 bytes');
    this.#raw = raw.slice();
  }

  async open(recordKey, data) {
    if (!sealed(data)) fail('not-encrypted', 'This record is not encrypted; open the video without a key');
    if (data.length < 33 || data[4] !== 1) fail('corrupt', 'Unsupported or truncated encrypted record');
    this.#aes ??= crypto.subtle.importKey('raw', this.#raw, 'AES-GCM', false, ['decrypt']);
    const name = utf8(recordKey), header = new Uint8Array(5 + name.length);
    header.set(data.subarray(0, 5)); header.set(name, 5);
    try {
      return new Uint8Array(await crypto.subtle.decrypt(
        { name: 'AES-GCM', iv: data.subarray(5, 17), additionalData: header }, await this.#aes, data.subarray(17)));
    } catch { return fail('wrong-key', 'Cannot decrypt the record: wrong key, or the record was altered'); }
  }

  async hide(recordKey) {
    this.#mac ??= hmac(this.#raw, 'streaming-db hidden primary keys v1');
    const token = (await hmac(await this.#mac, recordKey)).subarray(0, 18);
    return '~' + btoa(String.fromCharCode(...token)).replaceAll('+', '-').replaceAll('/', '_');
  }

  tokenKey() { return hmac(this.#raw, TOKEN_KEY); }
}

// The key of field-filter tokens. Without encryption anyone may compute it: the records are public too.
const tokenKey = (secret) => (secret ? secret.tokenKey() : hmac(new Uint8Array(32), TOKEN_KEY));
const TOKEN_KEY = 'streaming-db field index v1', SIGNATURE_SIZE = 4, TOKEN_SIZE = 2;

// ---- Models (schema.py) ----

class Optional { constructor(kind) { this.kind = kind; } }
/** Marks a field that Python declares as `T | None`; it reads as null when empty. */
export const optional = (kind) => new Optional(kind);

const SIZED = {
  str: text,
  bytes: (raw) => raw.slice(),
  int: (raw) => {
    if (!raw.length) fail('corrupt', 'Invalid integer');
    const value = BigInt.asIntN(raw.length * 8, BigInt(`0x${hex(raw)}`));
    return integer(value);
  },
};
const integer = (value) => (Number.isSafeInteger(Number(value)) ? Number(value) : value); // a BigInt when it must be

function checkKind(kind, name) {
  if (kind instanceof Optional) return checkKind(kind.kind, name);
  if (Array.isArray(kind) && kind.length === 1) return checkKind(kind[0], name);
  if (kind && typeof kind === 'object' && !Array.isArray(kind)) return Object.entries(kind).forEach(([n, k]) => checkKind(k, n));
  if (!['str', 'bytes', 'int', 'bool', 'float', 'datetime'].includes(kind)) fail('usage', `Unsupported type for field ${name}`);
}

// A field value as text, the way Python's ModelSchema.index_field writes it. Two values of one
// field are equal if their texts are.
function fieldText(kind, value, name) {
  if (kind instanceof Optional) return value === null ? '' : fieldText(kind.kind, value, name);
  if (kind === 'str' && typeof value === 'string') return `s${value}`;
  if (kind === 'int' && (Number.isSafeInteger(value) || typeof value === 'bigint')) return `i${value.toString(16)}`;
  if (kind === 'bool' && typeof value === 'boolean') return `b${Number(value)}`;
  if (kind === 'float' && typeof value === 'number') return `f${value}`;
  if (kind === 'datetime' && typeof value === 'string') return `t${value}`;
  return fail('usage', `Cannot filter field ${name} by this value; use a function`);
}

function readField(kind, raw, at) { // returns [value, next offset]
  const v = view(raw);
  const flag = () => (v.getUint8(at) > 1 ? fail('corrupt', 'Invalid flag in record') : raw[at] === 1);
  if (kind instanceof Optional) return flag() ? readField(kind.kind, raw, at + 1) : [null, at + 1];
  if (Array.isArray(kind)) {
    const items = [];
    let count = v.getUint16(at), item;
    for (at += 2; count > 0; count--) { [item, at] = readField(kind[0], raw, at); items.push(item); }
    return [items, at];
  }
  if (typeof kind === 'object') {
    const values = {};
    for (const name of Object.keys(kind)) [values[name], at] = readField(kind[name], raw, at);
    return [values, at];
  }
  if (kind === 'bool') return [flag(), at + 1];
  if (kind === 'float') return [v.getFloat64(at), at + 8];
  if (kind === 'datetime') return [isoTime(v.getBigInt64(at + 1), flag()), at + 9];
  let size = v.getUint16(at);
  at += 2;
  if (size === 0xffff) { size = v.getUint32(at); at += 4; } // fields of 65,535 bytes or more
  const end = at + size;
  if (end > raw.length) throw new RangeError();
  return [SIZED[kind](raw.subarray(at, end)), end];
}

// Python's isoformat(). A string, because Date would drop the microseconds and the missing zone.
function isoTime(micros, utc) {
  const part = ((micros % 1000000n) + 1000000n) % 1000000n;
  const date = new Date(Number((micros - part) / 1000n));
  if (Number.isNaN(date.getTime()) || date.getUTCFullYear() < 1 || date.getUTCFullYear() > 9999) fail('corrupt', 'Invalid datetime in record');
  return date.toISOString().slice(0, 19) + (part ? `.${String(part).padStart(6, '0')}` : '') + (utc ? '+00:00' : '');
}

/** Reads the records of one Python ModelSchema. Made by VideoDB.model(). */
export class Model {
  #db; #secret; #schema; #prefix; #magic;

  constructor(db, secret, { primaryKey, fields, name = null, version = 1, indexes = [] }) {
    checkKind(fields, 'fields');
    for (const field of indexes) if (!Object.hasOwn(fields, field)) fail('usage', `There is no field ${field} to index`);
    if (!['str', 'int'].includes(fields?.[primaryKey])) fail('usage', "primaryKey must name a 'str' or 'int' field");
    this.#db = db; this.#secret = secret; this.#schema = { primaryKey, fields, version, indexes };
    this.#prefix = name === null ? '' : `${name}:`;
    this.#magic = name === null ? 'SDBM' : `SDBN${String.fromCharCode(name.length)}${name}`;
  }

  /** Reads one record by primary key, seeking to it; undefined if there is none. */
  async get(primaryKey) {
    const kind = this.#schema.fields[this.#schema.primaryKey];
    if (kind === 'int' ? !Number.isSafeInteger(primaryKey) && typeof primaryKey !== 'bigint' : typeof primaryKey !== 'string')
      fail('usage', `The primary key must be ${kind === 'int' ? 'an integer' : 'a string'}`);
    const record = await this.#db.get(await this.#indexKey(primaryKey));
    return record && this.#decode(record);
  }

  /** Every primary key of this model, seeking if needed. Hidden keys make this read every record. */
  async keys() {
    if (this.#db.hideKeys) return (await this.query()).map((record) => record[this.#schema.primaryKey]);
    return (await this.#entries()).map(({ key }) => {
      const value = key.slice(this.#prefix.length);
      return this.#schema.fields[this.#schema.primaryKey] === 'int' ? integer(BigInt(value)) : value;
    });
  }

  /** The records for which `where(record)` is true, or whose fields equal those of an object `where`,
   *  or all. Fields in the schema's `indexes` decide which records are read; otherwise it is every
   *  record of the model. */
  async query(where = {}) {
    if (typeof where === 'function') return this.#query(where, null);
    const { fields, indexes } = this.#schema, wanted = {};
    for (const [name, value] of Object.entries(where)) {
      if (!Object.hasOwn(fields, name)) fail('usage', `There is no field ${name}`);
      wanted[name] = fieldText(fields[name], value, name);
    }
    return this.#query((record) => Object.entries(wanted).every(([name, value]) => fieldText(fields[name], record[name], name) === value),
      indexes.some((name) => name in wanted) ? wanted : null);
  }

  async #query(where, wanted) {
    const found = [], secret = wanted && await tokenKey(this.#secret);
    for (const entry of await this.#entries()) {
      if (wanted && !await this.#mayMatch(entry, wanted, secret)) continue;
      const record = await this.#decode(await this.#db.get(entry.key), true);
      if (record !== undefined && where(record)) found.push(record);
    }
    return found;
  }

  // Judged by the index alone (crypto.field_tokens). True if the tokens are not of this exact schema.
  async #mayMatch({ sha256: digest, tokens }, wanted, secret) {
    const { version, indexes } = this.#schema, magic = this.#magic;
    if (tokens?.length !== SIGNATURE_SIZE + TOKEN_SIZE * indexes.length) return true;
    const salt = Uint8Array.from(digest.match(/../g), (byte) => parseInt(byte, 16));
    const same = async (at, size, ...parts) => {
      const token = await hmac(secret, salt, ...parts);
      return tokens.subarray(at, at + size).every((byte, i) => byte === token[i]);
    };
    const number = new Uint8Array(4);
    view(number).setUint32(0, version);
    if (!await same(0, SIGNATURE_SIZE, '\0', magic.slice(0, 4), number, magic.slice(4), ...indexes.map((name) => `\0${name}`))) return true;
    for (const [i, name] of indexes.entries())
      if (name in wanted && !await same(SIGNATURE_SIZE + TOKEN_SIZE * i, TOKEN_SIZE, `\x01${name}\0${wanted[name]}`)) return false;
    return true;
  }

  /** Calls `callback(record, { key, seconds, moment })` for each record as the video plays past it, and
   *  at once for those already read. Returns a function that stops it. Problems go to the
   *  'error' event of the VideoDB. */
  watch(callback) {
    const db = this.#db;
    const show = async (record) => {
      try {
        if (!this.#mine(record.key)) return;
        const value = await this.#decode(record, true);
        if (active && value !== undefined) callback(value, { key: record.key, seconds: record.seconds, moment: record.moment });
      } catch (error) { db.report(error); }
    };
    let active = true;
    const listener = (event) => show(event.detail);
    [...db.records.values()].forEach(show);
    db.addEventListener('record', listener);
    const stop = db.watch();
    return () => { active = false; db.removeEventListener('record', listener); stop(); };
  }

  async #entries() {
    const { records } = await this.#db.readIndex();
    return records.filter(({ key }) => this.#mine(key));
  }

  #mine(key) {
    if (HIDDEN.test(key) !== this.#db.hideKeys)
      fail('hidden-keys', this.#db.hideKeys ? 'This video has visible primary keys; open it without hideKeys'
        : 'This video hides its primary keys; open it with its key and hideKeys: true');
    return this.#db.hideKeys || (key.startsWith(this.#prefix)
      && (this.#schema.fields[this.#schema.primaryKey] !== 'int' || /^(0|-?[1-9][0-9]*)$/.test(key.slice(this.#prefix.length))));
  }

  #indexKey(primaryKey) {
    const key = this.#prefix + primaryKey;
    return this.#db.hideKeys ? this.#secret.hide(key) : key;
  }

  // With `foreign`, a record of another schema gives undefined instead of an error.
  async #decode({ key, value }, foreign = false) {
    if (!this.#secret && sealed(value)) fail('encrypted', 'This record is encrypted; open the video with its key');
    const raw = this.#secret ? await this.#secret.open(key, value) : value;
    const { primaryKey, fields, version } = this.#schema, magic = this.#magic, start = magic.length + 4;
    // 'SDBM' version fields, or 'SDBN' version name-length name fields
    const found = String.fromCharCode(...raw.subarray(0, 4), ...raw.subarray(8, start));
    if (raw.length < start || found !== magic) {
      if (foreign) return undefined;
      fail('schema', `Record ${key} is not of this model`);
    }
    if (view(raw).getUint32(4) !== version) fail('schema', `Expected schema version ${version}, found ${view(raw).getUint32(4)}`);
    let record, end;
    try { [record, end] = readField(fields, raw, start); } catch (error) {
      if (!(error instanceof RangeError)) throw error;
    }
    if (end !== raw.length) fail('schema', `Record ${key} does not fit the declared fields`);
    if (await this.#indexKey(record[primaryKey]) !== key) fail('corrupt', `Record ${key} holds another primary key`);
    return record;
  }
}
