"""Lint the paper source: no hand-typed numbers in sections, every citation backed by refs.bib."""

import re
from pathlib import Path

import pytest

PAPER = Path(__file__).resolve().parents[1] / 'paper'
SECTIONS = sorted((PAPER / 'sections').glob('*.tex'))
BIB = PAPER / 'refs.bib'

# Names and fixed design facts that contain digits but are not measurements.
ALLOWED = ('AES-256-GCM', 'SHA-256', 'H.264', 'HEVC', 'Reed-Solomon', '1280x720', '720p', 'HLS',
           'Apache-2.0', 'Version 2', 'fMP4', 'MP4', 'VP9', 'AV1', '360p', '480p', '640x360',
           'dct-rend-v1', 'dct-sync-v1', 'dct-v1', 'dct-v2', 'SPAM-686', 'a05')
COMMANDS = re.compile(r'\\(?:cite[a-z]*|ref|autoref|cref|label|input|include|includegraphics)\*?'
                      r'(?:\[[^\]]*\])*\{[^}]*\}')
CITE = re.compile(r'\\cite[a-z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}')
YEAR = re.compile(r'\b20[0-2]\d\b')


def strip(text):
    """Text left after comments, references and allowed names are removed."""
    text = re.sub(r'(?<!\\)%.*', '', text)
    text = COMMANDS.sub('', text)
    for name in ALLOWED:
        text = text.replace(name, '')
    return YEAR.sub('', text)


def bib_entries():
    text = BIB.read_text()
    return [e for e in re.split(r'\n(?=@)', '\n' + text)
            if re.match(r'@(?!comment|string|preamble)\w+\s*\{', e.strip(), re.IGNORECASE)]


def test_strip_catches_typed_number_and_keeps_allowed():
    assert re.search(r'\d', strip('a lookup fetched 703 kB'))
    assert re.search(r'\d', strip('about two\\,MB, or 0.2\\%'))
    ok = ('AES-256-GCM on 1280x720 H.264 (720p) HLS, Apache-2.0, Version 2, in 2024 '
          '\\texttt{dct-v1}, \\texttt{dct-sync-v1} and \\texttt{dct-rend-v1} on a 640x360 grid at 360p and 480p '
          '\\cite{rfc8216} \\ref{sec:x} \\includegraphics[width=\\linewidth]{f/e1.pdf} '
          '\\label{fig:e1} \\input{generated/numbers.tex} % 42')
    assert not re.search(r'\d', strip(ok))


def test_sections_exist():
    names = {p.stem for p in SECTIONS}
    assert {'intro', 'design', 'reads', 'robustness', 'limits', 'related',
            'conclusion'} <= names


@pytest.mark.parametrize('path', SECTIONS, ids=lambda p: p.name)
def test_no_hand_typed_numbers(path):
    bad = [f'{path.name}:{i}: {line.strip()}'
           for i, line in enumerate(strip(path.read_text()).splitlines(), 1)
           if re.search(r'\d', line)]
    assert not bad, 'hand-typed digits (use a numbers.tex macro):\n' + '\n'.join(bad)


def test_abstract_has_no_hand_typed_numbers():
    text = (PAPER / 'main.tex').read_text()
    abstract = re.search(r'\\begin\{abstract\}(.*?)\\end\{abstract\}', text, re.DOTALL)
    assert abstract, 'no abstract in main.tex'
    bad = [line.strip() for line in strip(abstract.group(1)).splitlines() if re.search(r'\d', line)]
    assert not bad, 'hand-typed digits in the abstract:\n' + '\n'.join(bad)


def test_bib_entries_have_source():
    entries = bib_entries()
    assert entries
    for e in entries:
        assert re.search(r'^\s*(doi|url)\s*=', e, re.MULTILINE | re.IGNORECASE), e.splitlines()[0]


def test_every_cite_resolves():
    keys = {re.match(r'@\w+\s*\{\s*([^,\s]+)', e.strip()).group(1) for e in bib_entries()}
    cited = {k.strip() for p in [*SECTIONS, PAPER / 'main.tex']
             for group in CITE.findall(p.read_text()) for k in group.split(',')}
    assert cited, 'no citations found'
    assert not cited - keys, f'cited but not in refs.bib: {sorted(cited - keys)}'
