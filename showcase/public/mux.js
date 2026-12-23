// Plays a video from Mux and reads its records out of the frames while it plays.
import Hls from './vendor/hls.light.min.mjs';
import { scores, lumaFromRGBA, packBits, rsDecode, parsePacket, CODEWORD, WIDTH, HEIGHT } from './decoder.js';
import { StreamSnapshot, decodeModel } from './stream.js';

const $ = (id) => document.getElementById(id);
const video = $('video'), button = $('play'), status = $('status');
const LAYOUT = [['name', 'str'], ['radius_km', 'float'], ['year_days', 'float'], ['rings', 'bool']];
const MIN_FRAMES = 3; // averaged before the first decode attempt of a second
const escape = (s) => s.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`); // names come from the video
const number = (v) => v.toLocaleString('en-US');

const canvas = document.createElement('canvas');
canvas.width = WIDTH; canvas.height = HEIGHT;
const ctx = canvas.getContext('2d', { willReadFrequently: true });

let config, indices, hls, snapshot, sums, passed, repaired, bytes = 0, painted = '', failed = false;
const say = (message, bad = false) => { status.textContent = message; status.classList.toggle('bad', bad); };

function reset() {
  snapshot = new StreamSnapshot(); sums = new Map(); passed = new Set(); repaired = 0;
  $('rows').innerHTML = '<tr class="wait"><td colspan="5">The names appear once the index has been read, about four seconds in.</td></tr>';
  paint();
}

function paint() {
  const now = Math.floor(video.currentTime), total = snapshot.index?.slots ?? config?.seconds ?? 20;
  const cells = Array.from({ length: total }, (_, s) => {
    const holds = snapshot.holds(s), read = snapshot.has(s);
    const state = read ? 'done' : holds === 'empty' ? 'empty' : holds && passed.has(s) ? 'missed' : 'todo';
    const label = { index: 'index', empty: '–' }[holds] ?? (holds ? escape(holds) : '');
    return `<li class="${state}${s === now && !video.ended ? ' now' : ''}"><b>${s}</b><span>${label}</span></li>`;
  }).join('');
  if (cells !== painted) $('slots').innerHTML = painted = cells;
  $('m-records').textContent = `${snapshot.records.size} of ${snapshot.index?.entries.length ?? '?'}`;
  $('m-fixed').textContent = repaired;
  $('m-bytes').textContent = `${(bytes / 1e6).toFixed(1)} MB`;
}

function showIndex() {
  $('rows').innerHTML = snapshot.index.entries.map((e) =>
    `<tr data-key="${escape(e.key)}"><th scope="row">${escape(e.key)}</th><td colspan="4" class="wait">in second ${e.start}</td></tr>`).join('');
}

function showRecord(key) {
  const planet = decodeModel(snapshot.records.get(key), LAYOUT);
  const entry = snapshot.index.entries.find((e) => e.key === key);
  const row = [...$('rows').children].find((r) => r.dataset.key === key);
  row.className = 'got';
  row.innerHTML = `<th scope="row">${escape(planet.name)}</th><td>${number(planet.radius_km)} km</td><td>${number(planet.year_days)} days</td>`
    + `<td>${planet.rings ? 'yes' : 'no'}</td><td class="sha">second ${entry.start}, SHA-256 ${entry.sha256.slice(0, 8)}… matches</td>`;
  say(`${planet.name}: radius ${number(planet.radius_km)} km, year ${number(planet.year_days)} days, ${planet.rings ? 'has' : 'no'} rings.`);
}

async function readFrame(time) {
  const slot = Math.floor(time), part = time - slot, current = snapshot;
  // Stay away from the ends of the second, where a re-encoded frame can mix two packets.
  if (part < 0.2 || part > 0.85 || current.has(slot) || current.holds(slot) === 'empty') return;
  ctx.drawImage(video, 0, 0, WIDTH, HEIGHT);
  const s = scores(lumaFromRGBA(ctx.getImageData(0, 0, WIDTH, HEIGHT).data), indices);
  const sum = sums.get(slot) ?? { total: new Float32Array(CODEWORD * 8), frames: 0 };
  sums.set(slot, sum);
  for (let i = 0; i < s.length; i++) sum.total[i] += s[i];
  if (++sum.frames < MIN_FRAMES) return;
  let packet;
  try {
    const { data, errors } = rsDecode(packBits(sum.total));
    packet = parsePacket(data);
    repaired += errors.length;
  } catch { return; } // not readable yet, or an empty second: the next frame tries again
  const hadIndex = current.index !== null;
  const keys = await current.add(slot, packet);
  if (current !== snapshot) return;
  if (!hadIndex && current.index) showIndex();
  keys.forEach(showRecord);
}

const nextFrame = (fn) => (video.requestVideoFrameCallback
  ? video.requestVideoFrameCallback((_, meta) => fn(meta.mediaTime))
  : requestAnimationFrame(() => fn(video.currentTime)));
let last = 0;
function onFrame(time) {
  nextFrame(onFrame);
  if (Math.floor(time) > Math.floor(last)) passed.add(Math.floor(last));
  last = time;
  if (!video.paused) readFrame(time).catch((err) => { video.pause(); say(`Reading stopped: ${err.message}.`, true); });
  paint();
}

function connect() {
  failed = false;
  hls?.destroy();
  hls = new Hls({ autoStartLoad: false });
  hls.on(Hls.Events.MANIFEST_PARSED, () => {
    // The records sit on the 1280x720 pixel grid, so read that rendition and no other.
    const level = hls.levels.findIndex((l) => l.width === WIDTH && l.height === HEIGHT);
    if (level < 0) return fail('Mux did not offer the 1280×720 stream');
    // Removed, not only unselected: after an error hls.js would fall back to a smaller one.
    for (let i = hls.levels.length - 1; i >= 0; i--) if (i !== level) hls.removeLevel(i);
    hls.loadLevel = 0;
    hls.startLoad(0);
  });
  hls.on(Hls.Events.FRAG_LOADED, (_, { frag }) => {
    bytes += frag.stats.loaded;
    $('m-host').textContent = new URL(frag.url).host;
  });
  hls.on(Hls.Events.ERROR, (_, e) => { if (e.fatal) fail(`The stream from Mux stopped (${e.details})`); });
  hls.loadSource(`https://stream.mux.com/${config.playback_id}.m3u8`);
  hls.attachMedia(video);
}

function fail(message) {
  failed = true;
  hls.destroy(); hls = null;
  video.pause();
  button.textContent = 'Try again';
  say(`${message}. Nothing was read from anywhere else.`, true);
}

button.addEventListener('click', () => {
  if (!video.paused && !failed) return video.pause();
  if (video.ended || failed) {
    // Keep what was read if some seconds were missed, so a second pass can fill them in.
    if (failed || snapshot.records.size === snapshot.index?.entries.length) reset();
    passed.clear(); last = 0;
  }
  if (!hls) { bytes = 0; connect(); }
  video.play().catch((err) => { if (err.name !== 'AbortError') say(`The browser did not start the video: ${err.message}`, true); });
});
video.addEventListener('play', () => { button.textContent = 'Pause'; say('Reading the frames as they play.'); });
video.addEventListener('pause', () => {
  if (failed || video.ended) return;
  button.textContent = 'Play';
  if (!status.classList.contains('bad')) say('Paused.');
});
video.addEventListener('ended', () => {
  passed.add(Math.floor(last)); paint();
  button.textContent = 'Play again';
  const total = snapshot.index?.entries.length, got = snapshot.records.size;
  if (!total) say('The index could not be read this time. Play it again to add more frames.', true);
  else if (got < total) say(`${got} of ${total} records read. Play it again to fill in the seconds that were missed.`, true);
  else say(`All ${total} records read from the Mux stream, and every SHA-256 matches.`);
});

reset();
try {
  if (!Hls.isSupported()) throw new Error('This browser cannot hand the stream to the page. Use a current Chrome, Edge, Firefox or Safari');
  const load = async (path) => { const r = await fetch(path); if (!r.ok) throw new Error(`Could not load ${path}`); return r.json(); };
  [config, indices] = await Promise.all([load('media/mux.json'), load('media/indices.json').then((i) => Int32Array.from(i))]);
  video.poster = `https://image.mux.com/${config.playback_id}/thumbnail.jpg?time=2&width=1280`;
  button.disabled = false;
  say('Press play. The video and the data both come from Mux.');
  nextFrame(onFrame);
} catch (err) {
  say(`${err.message}.`, true);
}
