import shutil
import subprocess

from scripts import provider_survival as survival


def test_kit_round_trip_and_renamed_lossy_download(tmp_path, monkeypatch):
    monkeypatch.setattr(survival, 'SECONDS', 10)
    kit = tmp_path / 'kit'
    survival.make(kit, [('testsrc', 4, 'small')], {})
    name = 'sdb-testsrc-4fps-small'

    control = survival.check(kit, None, tmp_path / 'control.json', include_uploads=True)
    assert control['videos'][name]['status'] == 'passed'
    assert control['provenance']['git_commit'] and 'git_status' in control['provenance']

    # Lossy re-encode under a name with no hint: matched by its window-0 fingerprint.
    downloads = tmp_path / 'downloads'
    downloads.mkdir()
    subprocess.run(['ffmpeg', '-v', 'error', '-i', str(kit / 'upload' / f'{name}.mp4'),
                    '-c:v', 'libx264', '-b:v', '1500k', '-g', '8', str(downloads / 'x.mp4')],
                   check=True, timeout=120)
    shutil.copyfile(downloads / 'x.mp4', downloads / 'upload-without-extension')
    (downloads / 'x.mp4').unlink()
    report = survival.check(kit, downloads, tmp_path / 'report.json')
    row = report['videos'][name]
    assert row['file'] == 'upload-without-extension'
    assert row['exact_windows'] == row['total_windows']
    assert row['readback']['embedded']['exact'] == row['readback']['embedded']['total']


def test_missing_download_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(survival, 'SECONDS', 10)
    kit = tmp_path / 'kit'
    survival.make(kit, [('gray', 4, 'small')], {})
    (tmp_path / 'empty').mkdir()
    report = survival.check(kit, tmp_path / 'empty', tmp_path / 'r.json')
    assert report['videos']['sdb-gray-4fps-small'] == {'status': 'missing'}
