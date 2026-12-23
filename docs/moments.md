# Records tied to moments

A record can belong to a second of the video. It is stored so that a player has it by the time
playback reaches that second: a recipe step when the ingredient goes in, a product when it is on
screen, a question when the lesson asks it. The data arrives with the video that the viewer is
already streaming, so it needs no request of its own.

[See it work](https://streaming-db.vercel.app/moments.html): the cards on that page are records read
from the video's pixels as it plays.

## With the ORM

Name the field that holds the second in `ModelSchema(..., moment=...)`. It must be an `int` or
`float` field; add `| None` if some records belong to no moment.

```python
from dataclasses import dataclass

from streaming_db.dataset import Dataset
from streaming_db.model import ModelDatabase, ModelSchema

@dataclass(frozen=True)
class Step:
    name: str
    at: float            # seconds from the start of the video
    text: str

steps = ModelSchema(Step, 'name', moment='at')
db = ModelDatabase.open(Dataset.create('recipe', 'cover.mp4'), [steps], key=None)
with db.session() as session:
    session.create(Step('flour', 8.0, 'Sift 200 g'))
    session.create(Step('milk', 12.5, 'Pour in 250 ml'))

store = db.store(Step)
assert [step.name for step in store.between(0, 10)] == ['flour']    # start <= at < end
store.update(Step('flour', 14.0, 'Sift 200 g'))                     # moves it in the video
assert [step.name for step in store.between(10, 18)] == ['milk', 'flour']
```

`between` reads only the records in that stretch. The field is stored in the record as usual, so
`get`, `query` and the command line see it too. Changing it moves the record.

## With plain keys and bytes

```python
from streaming_db.dataset import Dataset

dataset = Dataset.create('plain', 'cover.mp4', {'intro': b'hello'}, moments={'intro': 9})
dataset.apply({'outro': b'bye'}, moments={'outro': 15.5})
assert dataset.moments() == {'intro': 9.0, 'outro': 15.5}
dataset.update('intro', b'hi')                           # keeps its moment
dataset.apply({'intro': b'hi'}, moments={'intro': None}) # belongs to no moment now
```

`streaming_db.store.encode` takes `moments` too.

## In the browser

[js/streaming-db.js](../js/README.md) passes each record's `moment` to `watch`, and lists it in
`db.index.records`. A record can be read before its moment, so hold it until
`video.currentTime` gets there. [`moments.js`](../showcase/public/moments.js) shows one way to do
that, including after a viewer jumps.

## Where a record is stored

The last piece of the record goes in the second of its moment, and the rest directly before it. If
that second is taken by another tied record, the closest earlier free place is used. A record is
therefore never stored later than its moment. A record without a moment makes way for a tied one.

In the browser, a record that sits in its own second appeared about 0.25 s after the start of
that second (24 fps, Chromium), because the player needs a few frames of the second to read it.

## Limits

- **Space.** A second holds 167 bytes with `dct-v1`, or 1,169 with `dct-v2`. Records that are longer,
  or close together, start earlier. A viewer who jumps to a moment misses the pieces before it, so a
  player should jump to the record's first second (`record.seconds[0]`).
- **The start of the video.** The index fills the first seconds: six for the eight records of the
  recipe demo. A moment inside it is refused with `CapacityExceeded`, which says how long the index
  is. `dct-v2` packs the index into fewer seconds.
- **The index comes first.** The browser library places records only once it has seen the index. If
  viewers may start in the middle, call `await db.readIndex()` first.
- **Moments are visible.** With encryption, and with hidden keys, anyone with the video can still see
  at which seconds records sit.
- Moments are stored to the millisecond, up to 600 s. They follow the video's own timeline: cutting
  the start off the video breaks reading, as it does for every record.
