import subprocess

import pytest


@pytest.fixture(scope='session')
def cover(tmp_path_factory):
    path = tmp_path_factory.mktemp('cover') / 'cover.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=1280x720:rate=4:duration=18', '-c:v', 'libx264',
                    '-threads', '1', '-preset', 'ultrafast', '-crf', '18', str(path)],
                   check=True, timeout=60)
    return path
