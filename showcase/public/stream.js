// Rebuilds a snapshot from packets alone: bootstrap, index pages, then records (index v2, embedded read).
// Mirrors VideoStore._embedded_v2 and _record in streaming_db/store.py. No sidecar file is used.
import { hex } from './decoder.js';

const sha = async (u8) => new Uint8Array(await crypto.subtle.digest('SHA-256', u8));
const view = (u8) => new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
const text = new TextDecoder('utf-8', { fatal: true });

export class StreamSnapshot {
  #packets = new Map();
  #root = null;
  index = null; // { slots, pages, entries } once every index page is read
  records = new Map(); // key -> value bytes, only after the SHA-256 matched

  has(slot) { return this.#packets.has(slot); }

  // What the index says a slot holds: 'index', a record key, 'empty', or null while unknown.
  holds(slot) {
    if (slot < 2) return 'index';
    if (!this.#root) return null;
    if (slot < 2 + this.#root.pages) return 'index';
    if (!this.index) return null;
    return this.index.entries.find((e) => slot >= e.start && slot < e.start + e.count)?.key ?? 'empty';
  }

  // Store one decoded packet and return the keys of the records it completed.
  async add(slot, packet) {
    this.#packets.set(slot, packet);
    if (!this.#root) await this.#readRoot();
    if (this.#root && !this.index) await this.#readPages();
    return this.index ? this.#readRecords() : [];
  }

  async #readRoot() {
    const root = this.#packets.get(2);
    for (const boot of [this.#packets.get(0), this.#packets.get(1)]) {
      if (!root || boot?.kind !== 1 || boot.payload.length !== 39) continue;
      const v = view(boot.payload), digest = hex(boot.payload.slice(7));
      if (boot.payload[0] !== 2) throw new Error(`Unsupported index version ${boot.payload[0]}`);
      if (hex(root.snapshot) !== hex(boot.snapshot) || hex(await sha(root.payload)) !== digest) continue;
      this.#root = { snapshot: hex(boot.snapshot), digest, slots: v.getUint16(2), pages: v.getUint16(4), height: boot.payload[6] };
      return;
    }
  }

  async #readPages() {
    const { snapshot, digest, slots, pages, height } = this.#root;
    const entries = [];
    let level = [{ slot: 2, digest }];
    for (let depth = height - 1; depth >= 0; depth--) {
      const next = [];
      for (const ref of level) {
        const page = this.#packets.get(ref.slot);
        if (!page) return;
        const raw = page.payload, v = view(raw);
        if (hex(page.snapshot) !== snapshot || !hex(await sha(raw)).startsWith(ref.digest) || raw[0] !== depth)
          throw new Error('Index page does not match its parent');
        for (let i = 0, p = 2; i < raw[1]; i++) {
          const key = text.decode(raw.slice(p + 1, p + 1 + raw[p]));
          p += 1 + raw[p];
          if (depth) {
            next.push({ slot: v.getUint16(p), digest: hex(raw.slice(p + 2, p + 18)) });
            p += 18;
          } else {
            entries.push({ key, start: v.getUint16(p), count: raw[p + 2], length: v.getUint16(p + 3), sha256: hex(raw.slice(p + 5, p + 37)) });
            p += 37;
          }
        }
      }
      level = next;
    }
    this.index = { slots, pages, entries };
  }

  async #readRecords() {
    const done = [];
    for (const e of this.index.entries) {
      if (this.records.has(e.key)) continue;
      const keyId = hex(await sha(new TextEncoder().encode(e.key))).slice(0, 16), value = [];
      for (let i = 0; i < e.count; i++) {
        const packet = this.#packets.get(e.start + i);
        if (!packet) break;
        const d = packet.payload, v = view(d);
        if (packet.kind !== 4 || hex(packet.snapshot) !== this.#root.snapshot || hex(d.slice(0, 16)) !== this.#root.digest.slice(0, 32)
            || hex(d.slice(16, 24)) !== keyId || v.getUint16(24) !== i || v.getUint16(26) !== e.count)
          throw new Error('Record identity mismatch');
        value.push(...d.slice(28));
      }
      const bytes = Uint8Array.from(value);
      if (bytes.length !== e.length || hex(await sha(bytes)) !== e.sha256) continue;
      if (this.records.has(e.key)) continue; // another add() finished it while this one hashed
      this.records.set(e.key, bytes);
      done.push(e.key);
    }
    return done;
  }
}

// Decodes one ORM record: 'SDBM', a 32-bit schema version, then the dataclass fields in order (docs/models.md).
export function decodeModel(bytes, layout) {
  const v = view(bytes), out = {};
  if (text.decode(bytes.slice(0, 4)) !== 'SDBM' || v.getUint32(4) !== 1) throw new Error('Not a version 1 record');
  let p = 8;
  for (const [name, type] of layout) {
    if (type === 'str') { const n = v.getUint16(p); out[name] = text.decode(bytes.slice(p + 2, p + 2 + n)); p += 2 + n; }
    else if (type === 'float') { out[name] = v.getFloat64(p); p += 8; }
    else { out[name] = bytes[p] === 1; p += 1; }
  }
  if (p !== bytes.length) throw new Error('Record has unexpected bytes');
  return out;
}
