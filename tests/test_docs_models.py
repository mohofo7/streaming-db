"""Run every Python example in docs/models.md, docs/moments.md and docs/files.md against a real cover video."""

import re
import shutil
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parent.parent / 'docs'
EXAMPLES = [example for name in ('models.md', 'moments.md', 'files.md') for example in
            re.findall(r'```python\n(.*?)```', (DOCS / name).read_text(), re.S)]


def test_models_doc_has_examples():
    assert len(EXAMPLES) >= 2


@pytest.mark.parametrize('index', range(len(EXAMPLES)))
def test_models_doc_example_runs(cover, tmp_path, monkeypatch, index):
    shutil.copyfile(cover, tmp_path / 'cover.mp4')
    monkeypatch.chdir(tmp_path)
    exec(compile(EXAMPLES[index], f'docs example {index + 1}', 'exec'),
         {'__name__': f'models_doc_{index}'})
