# Signed videos

A creator can sign the [origin text](clips.md) with a private key. Anyone with the matching
public key can then check a copy of the video, or a clip cut from it.

**A match is evidence, not proof that a video is genuine.** It stops someone who copies your
signature onto another video. It does not stop a skilled forger: we changed a caption, a character's
pose and even the whole scene and still got a match ([below](#what-a-forger-can-do)). When it matters, use
the signed text and time to find the original, and compare.

```sh
streaming-db signing-key my.key      # keep this file private; publish the public key it prints
streaming-db encode --cover cover.mp4 --records records.json --output out \
    --origin 'Planets 3 · https://example.org/v/planets-3' --signing-key-file my.key
streaming-db origin downloaded-clip.mp4 --public-key 'BASE64…'
```

```text
0:00.6-0:08.6 signature fits: 0:02.0-0:10.0 of "Planets 3 · https://example.org/v/planets-3"
```

```python
from streaming_db.signature import SignedOrigin, check_signature, generate_signing_key, public_key

key = generate_signing_key()
encode('cover.mp4', records, 'out', origin=SignedOrigin('Planets 3 · https://…', key))
result = check_signature('downloaded-clip.mp4', public_key(key))
result.matched    # stretches: where in this file, and which part of the original
result.changed    # times signed by this key, but for a different picture
result.unbroken   # one matching stretch, but for less than 2 s at each end
```

The command exits with 0 only for an unbroken match. `Dataset` cannot sign yet; use `encode`.
The text can be 56 UTF-8 bytes long. The signature uses the same mark as an unsigned origin, so it
costs the same [picture quality and file size](clips.md#what-it-costs).

## What a result means

| Result | It shows | It does not show |
|---|---|---|
| Signature fits | The key's owner signed this text, and a video that looks roughly like this at this time | That small details, colours or sound are untouched, or who posted this copy |
| Different picture | The picture was edited, or the mark was copied from elsewhere | Which: a logo, or 5% more brightness or contrast, also does this |
| Nothing found | Nothing | That the video is fake: cropping, mirroring and heavy compression remove the mark |

It also depends on getting the public key from somewhere you trust. A stolen private key can sign
anything, and there is no way to withdraw a key.

## How it works

Every two seconds carry their own mark with an Ed25519 signature over the text, a random video
ID, the place in the video and the picture. The picture is measured as the mean brightness of each
of 40 × 15 cells over the two seconds, in steps of 12 levels. The checker measures the cells
again from the copy it was given, so a copied mark does not fit another picture. One hidden bit per
cell picks the rounding that keeps it away from a step's edge, and that is why a re-encoded copy
still gives exactly the same steps.

A clip needs to contain one complete signed span, so a clip of 4 s or more always has one. If a
cover lasts an odd number of seconds, the last second is unsigned. Files of an hour or more are
refused.

## Genuine copies

Measured on 2026-12-23 against a throwaway PeerTube v8.3.2 (`ci/peertube`), from a lossless
upload. Each video was published, cut 1.37 s in with x264 CRF 23, and the clip was
posted again. The cells show matching seconds out of the seconds in complete signed spans.

| Video | Published 720p | 480p | 360p | Clip | Reposted 720p | 480p | 360p |
|---|---|---|---|---|---|---|---|
| testsrc2 | 12/12 | 12/12 | 12/12 | 10/10 | 10/10 | 10/10 | 10/10 |
| mandelbrot | 12/12 | 12/12 | 12/12 | 10/10 | 4/10 | none | none |
| street traffic | 10/10 | 10/10 | 10/10 | 8/8 | 8/8 | 2/8 | none |
| animation | 4/4 | 4/4 | 4/4 | 2/2 | 2/2 | 2/2 | 2/2 |
| talking head | 4/4 | 4/4 | 4/4 | 2/2 | 2/2 | 2/2 | none |
| globe | 16/16 | 16/16 | 16/16 | 14/14 | 14/14 | 14/14 | 14/14 |
| title card | 6/6 * | 6/6 | 6/6 | 4/4 | 4/4 | 4/4 | 4/4 |
| plain grey | 6/6 * | 6/6 | 6/6 | 4/4 | 4/4 | 4/4 | 4/4 |

\* PeerTube served these two without changing a pixel. It re-encoded the other published 720p copies.

No genuine copy was reported as a different picture. The reader was adjusted on these files, so
expect somewhat less on others. An earlier upload of the four most detailed videos, cut at 0.71 s,
gave the same picture: the published copies matched except for 2 s of the traffic at 360p, and
the 360p reposts were lost.

The street, talking-head and globe videos are upscaled from small originals. Conversion to 25 or
30 fps, to full-range colour and to VP9, and 2% more brightness also passed on the two videos
tried. YouTube was not tested.

## What a forger can do

The public key, the marks and this code are public, so a forger can test a fake until it passes.

**Stopped.** We copied the marks of each of 9 videos onto the pictures of the others. All 70 copies
between different videos were reported as a different picture. (Two of the nine open with the same
footage, and those two passed, as they should.) Simple edits are caught by size. The table counts
opaque squares put at random places, 60 tries each:

| Square at 720p | 16 px | 24 px | 32 px | 48 px | 64 px | 96 px |
|---|---|---|---|---|---|---|
| 100 levels brighter or darker | 55 | 60 | 60 | 60 | 60 | 60 |
| 30 levels | 1 | 25 | 54 | 60 | 60 | 60 |
| 10 levels | 0 | 0 | 0 | 20 | 39 | 60 |

Pieces of a signed video put in another order still match piece by piece, but not as one unbroken
stretch, and each piece shows its original time.

**Not stopped.** A forger who shifts the brightness of each cell back to the signed step gets a match.
All 9 fakes we tried that way passed, and the four we re-encoded with x264 CRF 23 still did:

- a caption changed from "VOTE YES" to "VOTE NO", with a faint smudge as the only trace
- an animated character shown in another pose, with uneven shading
- a different scene altogether (three fakes), washed out or darkened in patches but easy to recognise
- the mirrored picture, and 2 to 8 foreign frames among the 48 of a span

These passed without any correction: swapped colours, one foreign frame, and each two seconds played
backwards. Sound is not signed at all, so a new voice over the real pictures passes.

More care would not close this gap. A mark holds 195 bytes, and that is far too little to pin down two
seconds of picture. Closing it takes a detailed reference from outside the copy: the original video.
