import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_showcase_reads_every_product_through_mock_provider(tmp_path):
    spec = importlib.util.spec_from_file_location('showcase', ROOT / 'examples/showcase/run.py')
    showcase = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(showcase)
    result = showcase.main(['--provider', 'mock', '--output', str(tmp_path / 'r.json')])
    for rows in result['reads'].values():
        assert all(r['exact'] and r['bytes'] < result['snapshot_bytes_local'] for r in rows)
    assert result['moments'] == {'sku-002': {'moment': 12.5, 'last_second': 12},
                                 'sku-005': {'moment': 16, 'last_second': 16}}
    assert result['sidecar_mismatch']['external']['error']
    assert result['sidecar_mismatch']['hybrid']['exact']
    assert result['provenance']['git_commit'] and 'git_status' in result['provenance']
    assert json.loads((tmp_path / 'r.json').read_text())['provenance']['argv']


def test_showcase_uses_the_current_browser_library():
    """Vercel publishes only showcase/, so the pages carry a copy of js/streaming-db.js."""
    copy = ROOT / 'showcase/public/vendor/streaming-db.js'
    assert copy.read_bytes() == (ROOT / 'js/streaming-db.js').read_bytes(), \
        'run: cp js/streaming-db.js showcase/public/vendor/'
