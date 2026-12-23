// Plays a video from Mux and reads its records out of the frames while it plays.
import Hls from './vendor/hls.light.min.mjs';
import { openVideo, WIDTH, HEIGHT } from './vendor/streaming-db.js';

const $ = (id) => document.getElementById(id);
const video = $('video'), button = $('play'), status = $('status');
const PLANET = { primaryKey: 'name', fields: { name: 'str', radius_km: 'float', year_days: 'float', rings: 'bool' } };
const escape = (s) => s.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`); // names come from the video
const number = (v) => v.toLocaleString('en-US');

let config, hls, db, stop, read, passed, repaired, last = 0, bytes = 0, painted = '', failed = false;
const say = (message, bad = false) => { status.textContent = message; status.classList.toggle('bad', bad); };

function reset() {
  stop?.();
  read = new Set(); passed = new Set(); repaired = 0;
  db = openVideo(video);
  db.addEventListener('packet', ({ detail }) => { read.add(detail.second); repaired += detail.repaired; paint(); });
  db.addEventListener('index', () => { showIndex(); paint(); });
  db.addEventListener('error', ({ detail }) => { video.pause(); say(`Reading stopped: ${detail.message}.`, true); });
  stop = db.model(PLANET).watch(showRecord);
  $('rows').innerHTML = '<tr class="wait"><td colspan="5">The names appear once the index has been read, about four seconds in.</td></tr>';
  paint();
}

// What the index says a second holds: 'index', a record key, 'empty', or null while unknown.
function holds(second) {
  if (!db.index) return second < 2 ? 'index' : null;
  if (db.index.indexSeconds.includes(second)) return 'index';
  return db.index.records.find((r) => r.seconds.includes(second))?.key ?? 'empty';
}

function paint() {
  const now = Math.floor(video.currentTime), total = db.index?.seconds ?? config?.seconds ?? 20;
  const cells = Array.from({ length: total }, (_, s) => {
    const held = holds(s);
    const state = read.has(s) ? 'done' : held === 'empty' ? 'empty' : held && passed.has(s) ? 'missed' : 'todo';
    const label = { index: 'index', empty: '–' }[held] ?? (held ? escape(held) : '');
    return `<li class="${state}${s === now && !video.ended ? ' now' : ''}"><b>${s}</b><span>${label}</span></li>`;
  }).join('');
  if (cells !== painted) $('slots').innerHTML = painted = cells;
  $('m-records').textContent = `${db.records.size} of ${db.index?.records.length ?? '?'}`;
  $('m-fixed').textContent = repaired;
  $('m-bytes').textContent = `${(bytes / 1e6).toFixed(1)} MB`;
}

function showIndex() {
  $('rows').innerHTML = db.index.records.map((e) =>
    `<tr data-key="${escape(e.key)}"><th scope="row">${escape(e.key)}</th><td colspan="4" class="wait">in second ${e.seconds[0]}</td></tr>`).join('');
}

function showRecord(planet, { key, seconds }) {
  const row = [...$('rows').children].find((r) => r.dataset.key === key);
  row.className = 'got';
  row.innerHTML = `<th scope="row">${escape(planet.name)}</th><td>${number(planet.radius_km)} km</td><td>${number(planet.year_days)} days</td>`
    + `<td>${planet.rings ? 'yes' : 'no'}</td><td class="sha">second ${seconds[0]}, SHA-256 ${db.records.get(key).sha256.slice(0, 8)}… matches</td>`;
  say(`${planet.name}: radius ${number(planet.radius_km)} km, year ${number(planet.year_days)} days, ${planet.rings ? 'has' : 'no'} rings.`);
  paint();
}

video.addEventListener('timeupdate', () => {
  const now = Math.floor(video.currentTime);
  if (now > last) passed.add(last);
  last = now;
  paint();
});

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
    if (failed || db.records.size === db.index?.records.length) reset();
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
  passed.add(last); paint();
  button.textContent = 'Play again';
  const total = db.index?.records.length, got = db.records.size;
  if (!total) say('The index could not be read this time. Play it again to add more frames.', true);
  else if (got < total) say(`${got} of ${total} records read. Play it again to fill in the seconds that were missed.`, true);
  else say(`All ${total} records read from the Mux stream, and every SHA-256 matches.`);
});

try {
  reset();
  if (!Hls.isSupported()) throw new Error('This browser cannot hand the stream to the page. Use a current Chrome, Edge, Firefox or Safari');
  const response = await fetch('media/mux.json');
  if (!response.ok) throw new Error('Could not load media/mux.json');
  config = await response.json();
  video.poster = `https://image.mux.com/${config.playback_id}/thumbnail.jpg?time=2&width=1280`;
  button.disabled = false;
  say('Press play. The video and the data both come from Mux.');
} catch (err) {
  say(`${err.message}.`, true);
}
