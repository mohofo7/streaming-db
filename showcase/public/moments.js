// Shows each record of the recipe when playback reaches the moment it is tied to.
import { openVideo, optional } from './vendor/streaming-db.js';

const $ = (id) => document.getElementById(id);
const video = $('video'), button = $('play'), track = $('track'), card = $('card'), status = $('status');
const STEP = { primaryKey: 'name', fields: { name: 'str', at: 'float', amount: optional('float'), unit: 'str', tip: 'str' } };
const BASE = 4; // the records give amounts for four people
const steps = new Map(); // key -> record, once read from the video

let people = BASE, current = null, spoken = '';
const db = openVideo(video);
const say = (message, bad = false) => {
  if (message !== spoken) status.textContent = spoken = message;
  status.classList.toggle('bad', bad);
};
const el = (tag, className, text) => Object.assign(document.createElement(tag), { className, textContent: text });
const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const timed = () => db.index.records.filter((r) => r.moment !== null).sort((a, b) => a.moment - b.moment);

function amount(step) {
  if (step.amount === null) return '';
  const scale = step.unit === 'ml each' ? 1 : people / BASE; // a pancake stays the same size
  return `${(step.amount * scale).toLocaleString('en-US', { maximumFractionDigits: 1 })} ${step.unit}`.trim();
}

// The step the video is at now, or null when its record has not been read (yet).
function due() {
  const record = db.index && timed().findLast((r) => r.moment <= video.currentTime);
  return record && steps.has(record.key) ? record.key : null;
}

function paint() {
  current = due();
  const step = steps.get(current);
  card.hidden = !step;
  if (step) card.replaceChildren(el('span', 'card-name', step.name), ...(step.amount === null ? [] : [el('b', '', amount(step))]), el('span', 'card-tip', step.tip));
  for (const node of document.querySelectorAll('[data-key]')) {
    const record = steps.get(node.dataset.key);
    node.classList.toggle('known', Boolean(record));
    node.toggleAttribute('aria-current', node.dataset.key === current);
    if (node.classList.contains('pick')) node.querySelector('.k').textContent = record ? amount(record) || 'Now' : 'Not read yet';
  }
}

function jump({ moment, seconds }) {
  video.currentTime = Math.min(moment, seconds[0]); // from its first piece, so it can be read again
  video.play().catch(blocked);
}

function showIndex() {
  const records = timed();
  for (const record of records) {
    const tick = el('button', 'tick', '');
    tick.type = 'button'; tick.dataset.key = record.key;
    tick.style.left = `${record.moment / db.index.seconds * 100}%`;
    tick.setAttribute('aria-label', `${record.key}, at ${clock(record.moment)}`);
    tick.title = record.key;
    tick.addEventListener('click', () => jump(record));
    track.append(tick);
  }
  $('steps').replaceChildren(...records.map((record) => {
    const item = document.createElement('li'), pick = el('button', 'pick', '');
    pick.type = 'button'; pick.dataset.key = record.key;
    pick.append(el('span', 's', `${clock(record.moment)} ${record.key}`), el('span', 'k', ''));
    pick.addEventListener('click', () => jump(record));
    item.append(pick);
    return item;
  }));
  say(`Index read. ${records.length} steps are coming.`);
  paint();
}

let shown = null;
function tick() {
  if (due() !== shown) {
    paint();
    if (current) say(`${steps.get(current).name} was read from the picture, and its SHA-256 matches.`);
    shown = current;
  }
  $('head').style.transform = `scaleX(${video.duration ? video.currentTime / video.duration : 0})`;
  requestAnimationFrame(tick);
}

db.addEventListener('index', showIndex);
db.addEventListener('error', ({ detail }) => { video.pause(); say(`Reading stopped: ${detail.message}.`, true); });
db.model(STEP).watch((step, { key }) => { steps.set(key, step); paint(); });

function serve(change) {
  people = Math.min(12, Math.max(1, people + change));
  $('people').textContent = people === 1 ? '1 person' : `${people} people`;
  $('fewer').disabled = people === 1; $('more').disabled = people === 12;
  paint();
}
$('fewer').addEventListener('click', () => serve(-1));
$('more').addEventListener('click', () => serve(1));

const blocked = (err) => { if (err.name !== 'AbortError') say(`The browser did not start the video: ${err.message}`, true); };
button.addEventListener('click', () => (video.paused ? video.play().catch(blocked) : video.pause()));
video.addEventListener('play', () => { button.textContent = 'Pause'; if (!db.index) say('Reading the index from the first seconds.'); });
video.addEventListener('pause', () => { button.textContent = 'Play'; });
video.addEventListener('ended', () => {
  button.textContent = 'Play again';
  const total = db.index ? timed().length : 0;
  if (steps.size < total || !total) say(`${steps.size} of ${total || '?'} steps read. Play it again to read the rest.`, true);
  else say(`All ${total} steps were read from the video.`);
});
video.addEventListener('error', () => say(`The video did not load: ${video.error.message}`, true));

requestAnimationFrame(tick);
