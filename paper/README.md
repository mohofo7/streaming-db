# Paper source

LaTeX source of the arXiv preprint on streaming-db. Every measured number in the paper comes
from a result file in `results/` (see [results/README.md](results/README.md)); none is typed by
hand.

## Build

Requirements: Python with `matplotlib` (`pip install -r requirements.txt`), and either
[tectonic](https://tectonic-typesetting.github.io/) or a TeX Live with `latexmk`
(on Debian/Ubuntu: `apt-get install latexmk texlive-latex-recommended texlive-latex-extra
texlive-fonts-recommended texlive-bibtex-extra`).

```sh
make -C paper          # regenerate generated/ from results/, then build build/main.pdf
make -C paper arxiv    # also write build/arxiv.tar.gz for upload to arXiv
make -C paper clean    # remove build/ and generated/
```

`make` uses tectonic if it is on `PATH`, otherwise `latexmk -pdf`. It fails if the LaTeX log
reports an undefined reference or citation. `build/` and `generated/` are not committed.

## Layout

| Path | What it is |
|---|---|
| `main.tex` | Preamble, title, abstract; inputs `generated/numbers.tex` and the sections |
| `sections/*.tex` | One file per section |
| `refs.bib` | References; every entry has a `doi` or `url` and was checked against its source |
| `make_figures.py` | Writes `generated/numbers.tex` (macros), `generated/tables/*.tex`, `generated/figures/*.pdf` |
| `results/` | Committed result files with provenance; do not edit |

## Rules for editing the text

- Measured values only through the macros in `generated/numbers.tex` or the generated tables.
  If a number has no macro, add it to `make_figures.py` with a test in
  `tests/test_paper_figures.py`.
- `tests/test_paper_lint.py` fails on any digit left in `sections/*.tex` after removing
  citations, references, labels, inputs, graphics paths, comments and a short allow-list of
  names (`AES-256-GCM`, `H.264`, `1280x720`, ...). Spell out design constants in words.
- Every `\cite` key must exist in `refs.bib`, and every entry needs a `doi` or `url`.
- Results from synthetic covers are labelled synthetic; missing YouTube, Mux and corpus data
  reads "not measured".
