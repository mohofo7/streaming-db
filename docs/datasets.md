# Immutable dataset catalogs

A dataset is a catalog over immutable `streaming-db` snapshots. `Dataset.create(path, cover,
records, mode)` copies the original unmarked cover and writes the initial version. Later
`apply`, `create_record`, `update`, and `delete` operations publish new snapshot directories;
they never edit a published snapshot or cover. A new snapshot copies the segments of the
previous one that did not change. `rollback(version)` appends a catalog version
that points to the selected earlier snapshot without re-encoding it.

```text
dataset/
  catalog.json
  cover/<sha256>.mp4
  snapshots/
    v000001-<32-hex-uuid>/
      video.m3u8
      index.json                 # absent in embedded mode
      seg-000000.ts
      ...
    v000002-<32-hex-uuid>/
      ...
```

Snapshot directories are ordinary output from `streaming_db.store.encode`. The catalog stores
snapshot identities and record counts, never keys or values. Empty versions have no snapshot
directory; their `path`, `snapshot`, and `root_digest` fields are all `null`.

## Catalog format

`catalog.json` is canonical compact JSON (`sort_keys=True`, compact separators). Its fields are:

| Field | Meaning |
| --- | --- |
| `format` | `streaming-db-catalog` |
| `version` | Catalog schema version, currently `1` |
| `dataset` | 32 lowercase hexadecimal characters |
| `index_mode` | `external`, `embedded`, or `hybrid` used to create snapshots |
| `cover` | Relative copied-cover path and its SHA-256 |
| `head` | Latest version number |
| `versions` | Contiguous version rows from `1` through `head` |
| `checksum` | SHA-256 of the canonical catalog object with `checksum` omitted |
| `origin` | Optional: the public text marked into every frame ([clips](clips.md)) |

Each version row contains `version`, `parent`, `operation`, `path`, `snapshot`, `root_digest`,
and `records`. `operation` is `create`, `apply`, or `rollback`; each parent is an earlier
version. A non-empty row's path is `snapshots/v<six-digit-version>-<32-hex-uuid>`, and its
snapshot ID and root digest bind the catalog entry to the media index. The head is the last
listed version, including after rollback. Catalogs are limited to 1 MiB and 10,000 versions;
missing, malformed, checksum-invalid, or unsupported catalogs fail with `CatalogError`.

## Discovery and pinned reads

Open the dataset directory (or its HTTP directory URL) with `Dataset.open`. The catalog is the
only way to discover the current head and later versions. An old `video.m3u8` cannot discover a
newer snapshot: it remains a pinned, immutable view. A pinned embedded snapshot can still be
read directly with `VideoStore` even if the catalog is absent.

`get(key, version=None)` and `keys(version=None)` default to the catalog head and can select an
older version explicitly. Each lookup follows only that version's snapshot reference; it does
not scan history or other snapshots. Snapshot ID and root digest are checked against the
catalog before results are returned. URL-backed datasets support reads only.

## Publication and writer limits

Local writes use `<dataset>/.writer.lock`, created exclusively with the writer PID. A second
writer receives `WriterBusy`; the lock is never broken automatically. If a process crashes and
leaves a stale lock, inspect it and remove it manually only after confirming its writer is no
longer active.

While holding the lock, a writer reloads the catalog, checks `expected_head` when supplied,
verifies the copied cover hash, and reads the current index. Non-empty results are encoded
into a new directory, and every record in a re-encoded second is read back and compared before
publication. The new
canonical catalog is written to a unique temporary file, flushed and `fsync`ed, atomically
replaced, then the dataset directory is `fsync`ed. Until replacement, readers continue to see
the old head. Failed pre-publication writes do not advance the catalog; any snapshot directory
already created is left as an orphan.

This is atomic publication for one local writer, not a multi-writer or distributed-consensus
protocol. `orphans()` lists snapshot directories not referenced by any catalog version; it
does not delete or collect them.

## I/O cost

Opening a dataset reads its catalog once; a `get` then performs one indexed snapshot lookup.

A write re-encodes only the seconds of video that differ: the index, the changed or deleted
records, and records that share those seconds. The other segments are copied byte for byte
from the previous snapshot, and the original audio is kept throughout. Copied segments are not
read back again. The whole video is encoded, and every record read and verified, when:

- the dataset is empty, or its latest snapshot was written by an older release (once);
- more than half of the seconds differ;
- a new record does not fit in one free run of seconds, which also repacks the records;
- the installed FFmpeg or x264 produces different H.264 stream parameters than before.

Adding one 150-byte record to a dataset of 20 took 6.7 to 6.8 s on a 60 s, 24 fps cover, against
32.7 to 32.8 s when every write encoded the whole video. On a 240 s cover it took 6.9 to 7.4 s: the
cost follows the number of changed seconds and index pages, not the length of the video. (Synthetic
`testsrc2` cover with audio, two writes each, 4 CPU cores.)

The index is rewritten on every write, so batching changes into one `apply` call or one session
is still much cheaper than separate CRUD operations.

Datasets use [index v4](index-v2.md#index-v4), whose data packets make this possible. Releases that
only know older indexes cannot read snapshots written by this one, and report an unsupported
version. This release reads all four.
