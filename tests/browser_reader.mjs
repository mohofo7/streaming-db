// Runs js/streaming-db.js in Node.js against a stand-in for <video> and <canvas>.
// argv[2] is a JSON file: { frames: [file of 1280x720 luma per second], scale, script }.
// `script` is the body of an async function; what it returns is printed as JSON.
import { readFileSync } from 'node:fs';
import * as lib from '../js/streaming-db.js';

const job = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const seconds = job.frames.map((file) => readFileSync(file));

class Video extends EventTarget {
  readyState = 1; paused = true; ended = false; #time = 0;
  videoWidth = 1280 / job.scale; videoHeight = 720 / job.scale; duration = seconds.length;
  visited = new Set();
  get currentTime() { return this.#time; }
  set currentTime(time) {
    this.#time = time;
    setImmediate(() => this.dispatchEvent(new Event('seeked')));
  }
  pause() { this.paused = true; }
  async play() { this.paused = false; }
}

globalThis.document = { createElement: () => {
  const canvas = { width: 0, height: 0 };
  let luma;
  canvas.getContext = () => ({
    canvas,
    drawImage(video) { video.visited.add(Math.floor(video.currentTime)); luma = seconds[Math.floor(video.currentTime)]; },
    getImageData(x, y, width, height) {
      const data = new Uint8ClampedArray(width * height * 4), step = 1280 / width;
      for (let i = 0; i < width * height; i++) {
        // Area average, as a platform's own downscale would do.
        let sum = 0;
        const at = Math.floor(i / width) * step * 1280 + (i % width) * step;
        for (let dy = 0; dy < step; dy++) for (let dx = 0; dx < step; dx++) sum += luma[at + dy * 1280 + dx];
        data.fill(Math.round(sum / step ** 2), i * 4, i * 4 + 4);
      }
      return { data };
    },
  });
  return canvas;
} };

// Playback: every animation frame moves the video 0.1 s on.
let onFrame = () => {};
globalThis.requestAnimationFrame = (callback) => { onFrame = callback; };
async function play(video) {
  video.play();
  for (let time = 0; time < video.duration; time += 0.1) {
    Object.defineProperty(video, 'currentTime', { value: time, configurable: true });
    onFrame();
    await new Promise((resolve) => setTimeout(resolve, 1));
  }
  await new Promise((resolve) => setTimeout(resolve, 500)); // the last seconds decode on after they were shown
  video.pause();
}
const caught = async (task) => { try { await task(); return 'no error'; } catch (e) { return e.code ?? String(e); } };

const run = new Function('lib', 'video', 'play', 'caught', `return (async () => { ${job.script} })()`);
const result = await run(lib, new Video(), play, caught);
const text = JSON.stringify(result, (_, v) => (typeof v === 'bigint' ? `${v}n` : v instanceof Uint8Array ? [...v] : v));
process.stdout.write(text, () => process.exit(0)); // a pipe takes long results in pieces
