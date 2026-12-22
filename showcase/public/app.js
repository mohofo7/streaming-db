import { loadSnapshot, readRecord } from './reader.js';

const $ = (id) => document.getElementById(id);
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
const stats = await fetch('media/stats.json').then((r) => r.json());
const get = (path) => path.split('.').reduce((o, k) => o?.[k], stats);
const fmt = {
  mb: (v) => `${(v / 1e6).toFixed(1)} MB`,
  db: (v) => `${v.toFixed(1)} dB`,
  ssim: (v) => v.toFixed(3),
  n: (v) => (typeof v === 'number' ? v.toLocaleString('en-US') : v),
};
for (const el of document.querySelectorAll('[data-stat]')) {
  const v = get(el.dataset.stat);
  if (v !== undefined) el.textContent = fmt[el.dataset.fmt || 'n'](v);
}
const over = ((stats.bytes.data / stats.bytes.original - 1) * 100).toFixed(0);
$('provenance').innerHTML = `Measured ${stats.generated} on ${stats.machine} by <code>showcase/build_assets.py</code>. `
  + `The file with data is ${over}% larger; encoding took ${stats.encode_seconds} s. `
  + `The reader numbers are a loopback HTTP server, so they show bytes and requests, not network speed.`;
$('reads').innerHTML = Object.entries(stats.reads).map(([k, r]) =>
  `<tr><td>${k}</td><td>${r.bytes} B</td><td>${fmt.mb(r.bytes_received)} of ${fmt.mb(stats.bytes.data)}</td>`
  + `<td>${r.requests}</td><td>${r.seconds.toFixed(2)} s</td></tr>`).join('');

// ---- Compare: two videos locked together, wipe between them ----
const orig = $('vid-original'), data = $('vid-data'), stage = $('stage');
const setPos = (v) => stage.style.setProperty('--pos', `${v}%`);
$('wipe').addEventListener('input', (e) => setPos(e.target.value));
const sync = () => {
  if (Math.abs(data.currentTime - orig.currentTime) > 0.06) data.currentTime = orig.currentTime;
  const t = orig.currentTime;
  $('time').textContent = `${Math.floor(t / 60)}:${(t % 60).toFixed(1).padStart(4, '0')}`;
  $('slot').textContent = Math.floor(t);
};
orig.addEventListener('timeupdate', sync);
orig.addEventListener('seeked', sync);
const play = $('play');
const setPlaying = (on) => {
  for (const v of [orig, data]) on ? v.play().catch(() => {}) : v.pause();
  play.textContent = on ? 'Pause' : 'Play';
  play.setAttribute('aria-pressed', String(on));
};
play.addEventListener('click', () => setPlaying(orig.paused));
if (reduceMotion) setPlaying(false);

// ---- Live read ----
const snapshot = await loadSnapshot();
const reader = $('vid-reader');
const frame = $('frame'), loupe = $('loupe'), bits = $('bits');
const steps = [...document.querySelectorAll('.step')];
const activate = (i) => steps.forEach((s, j) => s.classList.toggle('active', i === j));
const used = new Set(snapshot.indices);

function drawLoupe() {
  // 16x9 blocks around the frame centre, magnified; dots mark blocks that carry bits.
  const ctx = loupe.getContext('2d'), bx0 = 72, by0 = 41, s = loupe.width / 128;
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(frame, bx0 * 8, by0 * 8, 128, 72, 0, 0, loupe.width, loupe.height);
  ctx.strokeStyle = 'rgba(255,255,255,.55)'; ctx.lineWidth = 1;
  for (let x = 0; x <= 16; x++) { ctx.beginPath(); ctx.moveTo(x * 8 * s + .5, 0); ctx.lineTo(x * 8 * s + .5, loupe.height); ctx.stroke(); }
  for (let y = 0; y <= 9; y++) { ctx.beginPath(); ctx.moveTo(0, y * 8 * s + .5); ctx.lineTo(loupe.width, y * 8 * s + .5); ctx.stroke(); }
  ctx.fillStyle = '#1d24d6';
  for (let y = 0; y < 9; y++) for (let x = 0; x < 16; x++)
    if (used.has((by0 + y) * 160 + bx0 + x)) ctx.fillRect(x * 8 * s + 3, y * 8 * s + 3, 5, 5);
}

const BW = 51, BH = 40, CELL = 10;
function drawBits(scores, upto = scores.length) {
  const ctx = bits.getContext('2d');
  ctx.fillStyle = '#10147e'; ctx.fillRect(0, 0, bits.width, bits.height);
  for (let i = 0; i < upto; i++) {
    const v = scores[i], a = Math.min(1, Math.abs(v) / 40);
    ctx.fillStyle = v > 0 ? `rgba(255,255,255,${0.25 + 0.75 * a})` : `rgba(140,144,240,${0.1 + 0.3 * a})`;
    ctx.fillRect((i % BW) * CELL + 1, Math.floor(i / BW) * CELL + 1, CELL - 2, CELL - 2);
  }
}
const animateBits = (scores) => new Promise((resolve) => {
  if (reduceMotion) { drawBits(scores); return resolve(); }
  const t0 = performance.now(), dur = 450;
  const tick = (t) => {
    const k = Math.min(1, (t - t0) / dur);
    drawBits(scores, Math.round(scores.length * (1 - (1 - k) ** 3)));
    k < 1 ? requestAnimationFrame(tick) : resolve();
  };
  requestAnimationFrame(tick);
});

function showHex(raw, corrected, errors) {
  const fixed = new Set(errors);
  $('hex').innerHTML = Array.from(raw, (b, i) => {
    const h = b.toString(16).padStart(2, '0');
    return fixed.has(i) ? `<span class="fix" title="repaired">${h}</span>`
      : i >= 223 ? `<span class="tail">${h}</span>` : h;
  }).join(' ');
  $('rs-note').textContent = errors.length
    ? `${errors.length} wrong byte${errors.length > 1 ? 's' : ''} found and repaired (highlighted). The last 32 bytes are parity.`
    : 'No wrong bytes in this packet. The last 32 bytes are parity; they could have repaired up to 16.';
}

const short = (h) => `${h.slice(0, 8)}…${h.slice(-6)}`;
let busy = false;
async function read(key, button) {
  if (busy) return;
  busy = true;
  for (const b of document.querySelectorAll('.pick')) { b.setAttribute('aria-checked', String(b === button)); b.disabled = true; }
  $('value').textContent = ''; $('verdict').textContent = 'Reading…'; $('verdict').classList.remove('bad');
  for (const id of ['m-frames', 'm-fixed', 'm-ms', 'm-sha']) $(id).textContent = '–';
  let pending = Promise.resolve();
  try {
    if (reader.readyState < 1) await new Promise((r) => reader.addEventListener('loadedmetadata', r, { once: true }));
    await readRecord({
      video: reader, canvas: frame, snapshot, key, fps: stats.fps,
      onStep: (name, d) => {
        if (name === 'frame') {
          activate(0); drawLoupe();
          $('frame-note').textContent = `Second ${d.slot}, frame ${d.frame + 1} of 3, at ${d.time.toFixed(3)} s.`;
        } else if (name === 'bits') {
          activate(1); pending = animateBits(d.scores);
        } else if (name === 'packet') {
          activate(2); showHex(d.raw, d.corrected, d.positions);
          $('header').innerHTML = [['kind', `${d.header.kind} (data)`], ['snapshot', short(d.header.snapshot)],
            ['key id', d.header.keyId], ['piece', `${d.header.sequence + 1} of ${d.header.count}`]]
            .map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join('');
        } else if (name === 'record') {
          activate(3);
          $('value').textContent = d.text;
          $('m-frames').textContent = d.frames;
          $('m-fixed').textContent = d.fixed;
          $('m-ms').textContent = `${d.ms} ms`;
          $('m-sha').textContent = d.ok ? `match ${d.digest.slice(0, 12)}…` : 'mismatch';
          $('m-sha').className = 'sha';
          $('verdict').textContent = d.ok ? `${d.value.length} bytes, SHA-256 matches the index.` : 'SHA-256 does not match.';
          $('verdict').classList.toggle('bad', !d.ok);
        }
      },
    });
  } catch (err) {
    $('verdict').textContent = `Read failed: ${err.message}. Try again; a slow network can stall the seek.`;
    $('verdict').classList.add('bad');
  } finally {
    await pending;
    busy = false;
    for (const b of document.querySelectorAll('.pick')) b.disabled = false;
  }
}

$('picker').innerHTML = snapshot.index.entries.map((e) =>
  `<button class="pick" role="radio" aria-checked="false" data-key="${e.key}"><span class="k">${e.key.replace(':', ':<wbr>')}</span>`
  + `<span class="s">${e.length} B · second${e.count > 1 ? 's' : ''} ${e.start}${e.count > 1 ? `–${e.start + e.count - 1}` : ''}</span></button>`).join('');
for (const b of document.querySelectorAll('.pick')) b.addEventListener('click', () => read(b.dataset.key, b));
drawBits(new Float32Array(2040));

// First visit to the read section reads the first record by itself, so the pipeline is never empty for long.
new IntersectionObserver((entries, obs) => {
  if (entries.some((e) => e.isIntersecting)) { obs.disconnect(); if (!busy) document.querySelector('.pick')?.click(); }
}, { threshold: 0.35 }).observe($('read'));

// The header's main action turns into a filled button once the hero has scrolled past.
const bar = document.querySelector('.bar');
new IntersectionObserver(([e]) => bar.toggleAttribute('data-past', !e.isIntersecting), { rootMargin: '-66px 0px 0px 0px' })
  .observe(document.querySelector('.hero'));
