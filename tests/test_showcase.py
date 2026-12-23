import importlib.util
import json
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from streaming_db.index import build_snapshot
from streaming_db.packet import encode_packet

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


@pytest.mark.skipif(shutil.which('node') is None, reason='needs Node.js')
def test_mux_page_rebuilds_records_from_packets_alone(tmp_path):
    spec = importlib.util.spec_from_file_location('build_mux', ROOT / 'showcase/build_mux.py')
    build_mux = importlib.util.module_from_spec(spec)
    sys.modules['build_mux'] = build_mux  # dataclasses look their module up
    spec.loader.exec_module(build_mux)
    layout = build_snapshot(build_mux.RECORDS, build_mux.SECONDS, 'hybrid')
    packets = {slot: encode_packet(p.kind, p.snapshot, p.payload).hex()
               for slot, p in layout.packets.items()}
    script = tmp_path / 'read.mjs'
    script.write_text(f"""
import {{ rsDecode, parsePacket }} from {json.dumps((ROOT / 'showcase/public/decoder.js').as_uri())};
import {{ StreamSnapshot, decodeModel }} from {json.dumps((ROOT / 'showcase/public/stream.js').as_uri())};
const layout = [['name', 'str'], ['radius_km', 'float'], ['year_days', 'float'], ['rings', 'bool']];
const packets = Object.entries({json.dumps(packets)});
const read = async (order, change = (p) => p) => {{
  const snapshot = new StreamSnapshot(), found = [];
  for (const [slot, raw] of order) {{
    const {{ data }} = rsDecode(Uint8Array.from(Buffer.from(raw, 'hex')));
    found.push(...await snapshot.add(Number(slot), change(parsePacket(data), Number(slot))));
  }}
  return found.map((key) => decodeModel(snapshot.records.get(key), layout));
}};
const damage = (p, slot) => {{ if (slot === 5) p.payload[40] ^= 1; return p; }};
console.log(JSON.stringify({{ forward: await read(packets), backward: await read([...packets].reverse()),
  damaged: await read(packets, damage) }}));
""")
    out = json.loads(subprocess.run(['node', str(script)], check=True, capture_output=True,
                                    text=True).stdout)
    expected = sorted((asdict(p) for p in build_mux.PLANETS), key=lambda p: p['name'])
    assert out['forward'] == expected
    assert sorted(out['backward'], key=lambda p: p['name']) == expected
    assert out['damaged'] == expected[1:]  # slot 5 holds the first record; its SHA-256 fails
