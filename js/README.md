# streaming-db in the browser

Reads the records that the Python package hid in a video, out of the frames of a `<video>`
element on your own page. One JavaScript file, no dependencies, 14 KB compressed.

It is not on npm. Copy [`streaming-db.js`](streaming-db.js) into your site.

```html
<video id="player" src="planets.mp4" crossorigin="anonymous" controls></video>
<script type="module">
  import { openVideo } from './streaming-db.js';

  const planets = openVideo(document.getElementById('player')).model({
    primaryKey: 'name',
    fields: { name: 'str', radius_km: 'float', year_days: 'float', rings: 'bool' },
  });

  // Each record as the video plays past it
  planets.watch((planet, { seconds }) => console.log(planet.name, 'is in second', seconds[0]));
</script>
```

To look a record up instead of waiting for it:

```js
const earth = await planets.get('Earth');                    // undefined if there is none
const names = await planets.keys();
const large = await planets.query((planet) => planet.radius_km > 20000); // reads every planet
const ringed = await planets.query({ rings: true });         // reads only matches if indexed
```

These seek the player to the seconds that hold the data, then put it back where it was. To leave
the visible player alone, give `openVideo` a second `<video>` element with the same source.

## What the page and the video need

- **A secure page.** `https://` or `localhost`; browsers offer their cryptography nowhere else.
- **Permission to read the pixels.** For a video on another host, set `crossorigin="anonymous"`
  before the source, and the host must send CORS headers. Mux does.
- **The 1280×720 stream.** With an adaptive player such as hls.js, pin that quality, as
  [`mux.js`](../showcase/public/mux.js) does. Only videos written with `dct-rend-v1` can be read
  from any 16:9 stream of 360p or more.

## Schema

Give the same fields, in the same order, as the Python dataclass, with the same `name` and
`version` as its `ModelSchema`. If that schema has `indexes`, give the same list, for example
`indexes: ['rings']`: `query({ rings: true })` then seeks only to the records that match. Without it
the answer is the same, but every record is read.

`query` takes an object of values that fields must equal (not `bytes`, lists or nested fields), or
a function.

| Python | Here | You get |
| --- | --- | --- |
| `str`, `bool`, `float` | `'str'`, `'bool'`, `'float'` | string, boolean, number |
| `int` | `'int'` | number, or a BigInt beyond 2^53 |
| `bytes` | `'bytes'` | `Uint8Array` |
| `datetime` | `'datetime'` | ISO text, with `+00:00` if it is UTC |
| `list[T]` | `['str']` | array |
| `T \| None` | `optional('str')` (import it) | value or `null` |
| nested dataclass | `{ name: 'str', born: 'int' }` | object |

A `bytes` field can hold a whole file, such as a picture:
`image.src = URL.createObjectURL(new Blob([file.data], { type: 'image/jpeg' }))`. The player
seeks through every second that holds it, so a large one takes a while; see [files.md](../docs/files.md).

## Encrypted datasets

```js
const db = openVideo(video, { key, hideKeys: false });
```

`key` is the dataset's key: 32 bytes, or the text that `streaming-db keygen` writes. Pass
`hideKeys: true` if the dataset was written with `hide_keys=True`.

**Do not put the key in your page's code.** Every visitor could then read every record. Send it only
to people who are allowed to read the data, for example after they sign in.

## Events and errors

`openVideo` returns an `EventTarget`. The data is in `event.detail`:

| Event | Detail |
| --- | --- |
| `packet` | `{ second, lane, repaired }`: one piece was decoded, and how many bytes were repaired |
| `index` | `{ seconds, indexSeconds, records }`, also available as `db.index` |
| `record` | `{ key, value, sha256, seconds, moment }`, the stored bytes, also in the map `db.records` |
| `error` | A problem while watching. Logged to the console unless you call `preventDefault()` |

`seconds` lists where a record is stored. `moment` is the second of the video it belongs to, or `null`
if the writer gave none. A record can be read before its moment, so wait for `video.currentTime` to
reach it before you show it.

`db.watch()` and `db.get(indexKey)` work without a schema and give those stored bytes.

Every failure is a `StreamingDBError` with a `code`: `unreadable`, `corrupt`, `unsupported`,
`encrypted`, `not-encrypted`, `wrong-key`, `schema`, `hidden-keys` or `usage`. A record is only
returned if its SHA-256 matches the index inside the video.

Use a new `openVideo` when the element gets another video.

## Limits

- It only reads. Writing needs the Python package.
- `watch` can place records only once it has seen the index, which is in the first seconds. If a
  viewer may start in the middle, call `await db.readIndex()` first.
- Cropped or rescaled `dct-sync-v1` videos are not realigned here; the Python reader does that.
- Index v1 (six records at most, no longer written) and the `index.json` sidecar are not read.
- Tested in Chromium. Safari and Firefox have not been tested.

## Speed: no WebAssembly

Median time per 1280×720 frame, in headless Chromium without a GPU on a 4-core cloud machine
(2026-12-23), and with the browser's own 4× CPU slowdown as a stand-in for a slow device:

| Step | Normal | 4× slower |
| --- | --- | --- |
| Browser: draw the frame and hand over its pixels | 6.5 ms | 41 ms |
| Brightness of every pixel | 4.3 ms | 23 ms |
| Read the bits, `dct-v1` | 7.1 ms | 27 ms |
| Read the bits, `dct-v2` | 5.4 ms | 60 ms |
| Repair a packet with 16 wrong bytes | 0.2 ms | 0.7 ms |

A second of video shows 24 frames or more, and a clean one needs only one of them, so there is
time to spare even on the slow setting. WebAssembly would not touch the first row, which is the
browser's own work. The first lookup also spends about 5 ms per format on setup.
