import os
import shutil
import subprocess
import time

import pytest
from PIL import Image, ImageDraw
from test_house_api import house_client  # noqa: F401

BOX = [.2, .4, .15, .25]
MOVED = [.58, .4, .15, .25]


def kitchen(width=320, height=180, positions=()):
    image = Image.new('RGB', (width, height), 'darkslategray')
    draw = ImageDraw.Draw(image)
    for x, y, w, h in positions:
        x, y, w, h = round(x*width), round(y*height), round(w*width), round(h*height)
        draw.rectangle((x, y, x+w-1, y+h-1), fill='orange')
        for i in range(2, w-4, 8):
            for j in range(2, h-4, 8):
                draw.rectangle((x+i, y+j, x+i+3, y+j+3), fill='navy' if (i+j) % 3 else 'cyan')
    return image


def record(path, end, positions, *, duration=10):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('retained playback requires ffmpeg and ffprobe')
    pictures = [kitchen(positions=at).tobytes() for at in positions]
    frames = b''.join(pixels * (duration * 4 // len(pictures)) for pixels in pictures)
    subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'rawvideo', '-pixel_format', 'rgb24',
                    '-video_size', '320x180', '-framerate', '4', '-i', 'pipe:0', '-c:v', 'libx264', '-threads', '1',
                    '-pix_fmt', 'yuv420p', '-f', 'mpegts', str(path)], input=frames, check=True, timeout=10)
    os.utime(path, (end, end))


def poll(client, response):
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload['status'] == 'running' and payload['segments'][0]['kind'] == 'anchor'
    assert response.headers['Location'] == payload['poll_url']
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        response = client.get(payload['poll_url'])
        assert response.status_code == 200, response.text
        if response.json()['status'] != 'running':
            return response.json()
        time.sleep(.05)
    pytest.fail('investigation did not finish')


def test_signed_in_footage_selection_tracks_arbitrary_object_and_marks_swaps_and_gaps(house_client):  # noqa: F811
    client = house_client
    root = client.app.state.media.buffer
    end = int(time.time()) - 180
    for index, (offset, positions) in enumerate([(0, [BOX]), (10, [MOVED]), (20, [BOX, MOVED]),
                                                 (50, [MOVED]), (60, [BOX])]):
        record(root / f'1793747900984577979-{index:06}.ts', end + offset, [positions])
    route = '/house/api/investigations'
    anchor = {'at': end - 2, 'box': BOX}
    assert client.post(route, json=anchor, headers={'Authorization': ''}).status_code == 401
    assert client.post(route, json=anchor | {'box': [.9, .9, .2, .2]}).status_code == 400
    assert client.post(route, json=anchor | {'at': str(end)}).status_code == 400
    playback = client.get('/house/api/footage/chunk', params={'at': anchor['at']})
    assert playback.status_code == 200
    result = poll(client, client.post(route, json=anchor))
    assert result['status'] == 'complete', result
    assert any(s['kind'] == 'sighting' and abs(s['box'][0] - MOVED[0]) < .03 for s in result['segments'])
    assert any(s['kind'] == 'ambiguous' and s['alternatives'] for s in result['segments'])
    assert any(g['start'] <= end + 20.1 and g['end'] >= end + 39.9 for g in result['gaps'])
    assert all('footage_url' in s and 'resident_id' not in s for s in result['segments'])
    assert result['coverage']['clock_estimated']
    assert client.get(result['poll_url'], headers={'Authorization': f'Bearer {client.token(1)}'}).status_code == 404


def test_investigation_reports_expired_or_unrecorded_anchor(house_client):  # noqa: F811
    client = house_client
    result = poll(client, client.post('/house/api/investigations', json={'at': 10, 'box': BOX}))
    assert result['status'] == 'unavailable'
    assert 'expired' in result['message']
