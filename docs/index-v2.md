# Scalable index v2

Index v2 replaces the fixed six-record directory with bounded, digest-linked pages. The media
packet profile and v1 reader remain unchanged; new snapshots use v2, and readers select the index
format from the sidecar or bootstrap version.

## Media layout

Each video window carries one packet with at most 195 payload bytes. The two redundant bootstrap
packets occupy slots 0 and 1. The root page is always at slot 2. All remaining pages are assigned
slots in breadth-first order, left to right within each level; leaves occupy the last level.

Bootstrap payloads use `>BBHHB32s`:

| Field | Meaning |
| --- | --- |
| profile | `2` |
| mode | `1` for embedded, `2` for hybrid |
| slots | Number of one-second video windows |
| pages | Total number of tree pages, including the root |
| height | Number of levels; a root leaf has height 1 |
| root digest | SHA-256 of the root page payload |

The canonical reserved prefix is `2 + pages` slots. Data records start there in every mode, and
free slots are spread between sorted records as in v1. External mode writes no bootstrap or page
packets: it leaves slots `0..2+pages-1` untouched, but still uses the same canonical data starts.
Thus all modes have identical entries and root digests, and the same index-slot overhead.

Every page starts with `level (B), count (B)`. A leaf has level 0 and stores `count` v1-format
entries: `key_length (B), UTF-8 key, start (H), chunk_count (B), value_length (H), SHA-256 (32
bytes)`. An internal page has level at least 1 and stores `count` child descriptors:
`last_key_length (B), last_key_of_child_subtree, child_slot (H), SHA-256(child_payload)[:16]`.
Pages are greedily packed in sorted order, first into leaves and then into internal levels until
one root remains. A leaf can be the root. Page packing depends only on key/descriptor lengths;
the fixed-width data start fields do not change page sizes.

The tree digest is computed bottom-up from page payloads. An internal page hashes each child
payload to 16 bytes; the bootstrap binds the full root digest. Data packets continue to bind
`root_digest[:16]`, the key identifier, and fragment sequence through the existing `DATA_HEADER`.
Page payloads, including the root, must not exceed 195 bytes.

## Sidecars and compatibility

A v2 sidecar keeps the v1 `profile`, `snapshot`, `slots`, `mode`, `root_digest`, and `entries`
fields, with `version: 2`. Entry fields remain `key`, `start`, `count`, `length`, and `sha256`.
The reader rebuilds the canonical tree from sorted entries, validates entry starts at or after
`2 + pages` in every mode, and requires the rebuilt root digest to match. V2 sidecars are limited
to 262,144 bytes. V1 sidecars retain their 32,768-byte limit and existing layout.

V1 snapshots continue to use their original bootstrap, root, leaf layout and six-record limit.
Readers dispatch v1 and v2 by their version fields. A valid sidecar or packet with an unknown
version raises `UnsupportedVersion`; it is not reinterpreted as another version, retried as a
backup copy, or used to trigger hybrid fallback. Other damaged or mismatched data raises
`IntegrityError`.

## Bounds and capacity

Keys contain 1–32 UTF-8 bytes. Values are bytes up to 4,096 bytes; each data chunk carries at
most 167 value bytes, so a value occupies at most 25 data slots. Empty values still occupy one
slot. Snapshots contain at least one record and at most 600 video slots. V2 has no fixed record
count: the tree pages and data chunks must fit the canonical layout,
`2 + pages + sum(record_chunks) <= slots`. This is checked before media output is created.

`MAX_HEIGHT` is 8. It cannot be exceeded within 600 slots: even ignoring the canonical page-slot
overhead, at most 600 one-slot records need at most 300 leaves (two maximum-length-key entries
fit in a leaf), and a maximum-length-key internal page holds at least three children. Repeated
ceil-divisions by three yield at most seven levels. Shorter keys only increase page fanout.

## Lookup and corruption checks

Embedded lookup tries bootstrap slots 0 and 1 in order. A bootstrap is accepted only when its
version, mode, slot count, page count and height are valid and slot 2 has the expected kind,
snapshot ID and root digest. The reader descends one child per lower level. It checks page kind,
level, snapshot, parent digest, child-slot bounds and ordering, and verifies the selected child's
last key against its separator. A key greater than the root's last separator returns `KeyError`
without reading another page or any data slot. Leaf entries are validated against the canonical
reserved prefix and the video bounds before data is read.

External lookup reads the sidecar and selected data windows. Hybrid lookup prefers the sidecar,
falling back to embedded traversal for ordinary corruption or absence; an unsupported version
is reported directly. Record chunks are accepted only when their packet snapshot, index digest,
key identifier, sequence, length and value digest all match.

For an embedded lookup, the worst-case page request budget is up to 4 bootstrap/root reads
(trying both bootstrap copies and their roots), plus `height - 1` lower-level pages, plus up to
25 data chunks. At `MAX_HEIGHT`, this is at most 36 video-window reads. External mode uses the
sidecar plus up to 25 data chunks; hybrid mode uses the embedded bound only when it falls back.

## Measured capacity

These limits come from `build_snapshot` on a 600-second cover in hybrid mode. Keys are
fixed-length ASCII keys, and every value has the listed size. Index slots include both
bootstrap copies. External and embedded modes reserve the same slots. One more record is
rejected with `CapacityExceeded` in every row. Typical embedded reads are bootstrap, one
page per level, and data. Worst-case reads also try the backup bootstrap and root.

| Key bytes | Value bytes | Max records | Pages | Height | Index slots | Data slots | Usable value bytes | Sidecar bytes | Embedded reads (typical / worst) |
|---|---|---|---|---|---|---|---|---|---|
| 4 | 0 | 464 | 134 | 4 | 136 | 464 | 0 | 57735 | 6 / 8 |
| 4 | 167 | 464 | 134 | 4 | 136 | 464 | 77488 | 58663 | 6 / 8 |
| 4 | 4096 | 23 | 7 | 2 | 9 | 575 | 94208 | 3138 | 28 / 30 |
| 8 | 0 | 461 | 137 | 4 | 139 | 461 | 0 | 59207 | 6 / 8 |
| 8 | 167 | 461 | 137 | 4 | 139 | 461 | 76987 | 60129 | 6 / 8 |
| 8 | 4096 | 23 | 7 | 2 | 9 | 575 | 94208 | 3230 | 28 / 30 |
| 16 | 0 | 420 | 177 | 5 | 179 | 420 | 0 | 57319 | 7 / 9 |
| 16 | 167 | 420 | 177 | 5 | 179 | 420 | 70140 | 58159 | 7 / 9 |
| 16 | 4096 | 23 | 11 | 3 | 13 | 575 | 94208 | 3415 | 29 / 31 |
| 32 | 0 | 340 | 257 | 6 | 259 | 340 | 0 | 51879 | 8 / 10 |
| 32 | 167 | 340 | 257 | 6 | 259 | 340 | 56780 | 52559 | 8 / 10 |
| 32 | 4096 | 23 | 19 | 4 | 21 | 575 | 94208 | 3783 | 30 / 32 |

Index overhead ranges from about 1.5% of the video (9 of 600 slots, large values) to 43%
(259 slots, 32-byte keys and one-chunk values). Usable value capacity is at most 94,208 bytes
per 10 minutes. The embedding bitrate does not change: more records consume more windows,
not more bits per window.

End-to-end HLS tests cover 10 records (height 2) and 33 records (height 3). Larger trees are
covered by builder and fake-source traversal tests, not by encoded video.

## Index v3

Index v3 lets a new snapshot reuse the video of unchanged records. Pages,
bootstraps, sidecars, limits and capacity are those of v2, with `3` as the bootstrap profile and
sidecar version. `streaming_db.store.encode` still writes v2. Two rules differ:

- **Data packets name their record, not their snapshot.** The packet's 16-byte snapshot field holds
  the first half of the value's SHA-256, and the 16-byte index field of `DATA_HEADER` the second
  half. v2 stores the snapshot ID and root digest there, which changes every packet on every write.
  The key identifier, fragment sequence, count and full value digest are checked as in v2. Index
  packets still carry the snapshot ID, so a sidecar that belongs to another video is detected from
  the bootstrap.
- **Records can sit in any order.** v2 requires data slots to follow key order. v3 only forbids
  overlaps and starts inside the index prefix. A full encode packs the records at the end of the
  video and leaves one free run after the index. A later write keeps unchanged records in place,
  puts new ones in the last free run that fits, and blanks the seconds of deleted ones.

## Index v4

`Dataset` writes index v4, and so does `streaming_db.store.encode` when it is given `moments` or a
value over 4,096 bytes. Data packets, internal pages and placement freedom are those of v3, with `4` as the bootstrap profile and
sidecar version. Only the leaf entry differs:

`key_length (B), UTF-8 key, start (H), value_length (LEB128), extras_length (B), extras, SHA-256 (32
bytes)`

- **The chunk count is not stored.** It is always `max(1, ceil(value_length / 167))`. Together with
  the variable-length value length this keeps an entry without extras at the size it had in v3 (for
  values of 128 to 4,096 bytes; shorter values save a byte).
- **Values have no limit of their own.** v1 to v3 stop at 4,096 bytes. In v4 a value may take every
  slot the index leaves free, up to 9,600 slots. `encode` writes v4 for a longer value. A reader's
  request budget grows with the number of windows the record takes. See [files.md](files.md).
- **Extras** are `tag (B), size (B), bytes`, in increasing tag order. Tag `1` is the record's
  [moment](moments.md): four bytes, big-endian milliseconds. Tag `2` holds the
  [field-filter tokens](#field-filter-tokens). Readers skip unknown tags below 128, and
  raise `UnsupportedVersion` for unknown tags from 128 up.

Sidecar entries with extras carry the same bytes as hexadecimal text in `extras`. The first write to
a v3 dataset publishes a v4 snapshot and still copies the segments that did not change.

### Field-filter tokens

A record whose schema has [`indexes`](models.md#indexed-fields) carries `signature (4 bytes)`, then
one 2-byte token per indexed field, in the order of `indexes`. Each is the start of an HMAC-SHA256:

- key: `HMAC-SHA256(dataset key, "streaming-db field index v1")`, with 32 zero bytes as the dataset
  key of unencrypted records;
- signature message: the entry's 32-byte SHA-256, `00`, the record header of the schema (`SDBM` or
  `SDBN`, version, name), then `00` and the name of each indexed field;
- token message: the entry's SHA-256, `01`, the field name, `00`, and the value: nothing for `None`,
  else `s` and the text, `i` and signed lowercase hexadecimal, `b` and `0` or `1`, or `t` and the ISO
  8601 text of Python's `isoformat()`.

A reader skips a record only if the signature matches its own schema and a token differs. It checks
the fields of every record it does read, because one wrong record in 65,536 passes a token.
