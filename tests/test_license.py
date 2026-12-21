from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_license_is_apache():
    text = (ROOT / 'LICENSE').read_text()
    assert 'Apache License' in text and 'Version 2.0, January 2004' in text
    # tomllib is 3.11+; the project supports 3.10.
    assert 'license = {text = "Apache-2.0"}' in (ROOT / 'pyproject.toml').read_text()
