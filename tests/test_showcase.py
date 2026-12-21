import json
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_showcase_reads_every_product_through_mock_provider(tmp_path):
    spec = importlib.util.spec_from_file_location('showcase', ROOT / 'examples/showcase/run.py')
    showcase = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(showcase)
    result = showcase.main(['--provider', 'mock', '--output', str(tmp_path / 'r.json')])
    for rows in result['reads'].values():
        assert all(r['exact'] and r['bytes'] < result['snapshot_bytes_local'] for r in rows)
    assert result['sidecar_mismatch']['external']['error']
    assert result['sidecar_mismatch']['hybrid']['exact']
    assert result['provenance']['git_commit'] and 'git_status' in result['provenance']
    assert json.loads((tmp_path / 'r.json').read_text())['provenance']['argv']
