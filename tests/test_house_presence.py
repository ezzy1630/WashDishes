import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from test_house_api import house_client  # noqa: F401
from test_house_investigations import BOX, record


def test_prior_presence_returns_playable_moments_at_the_original_spot(house_client):  # noqa: F811
    client = house_client
    store = client.app.state.store
    end = int(time.time()) - 180
    seen = datetime.fromtimestamp(end + 30, timezone.utc)
    item = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}], at=seen, location='Island', box=BOX)
    oid = item['id']
    store.add_evidence(oid, 'absence', 'before.jpg', 'snapshot', 'Before it was put down',
                       at=datetime.fromtimestamp(end - 7, timezone.utc))
    store.add_evidence(oid, 'first', 'first.jpg', 'snapshot', 'Dish left unattended', at=seen,
                       capture={'box': BOX, 'stage': 'leaving', 'box_kind': 'candidate_item'})
    near = {'kind': 'person', 'score': .85, 'box': BOX}
    far = near | {'box': [.8, .2, .1, .4]}
    with sqlite3.connect(store.root / 'journal.db') as journal:
        journal.executemany('INSERT INTO frames VALUES(?,?)', [
            (end + t, json.dumps(people)) for t, people in [
                (-100, [near]), (-8, [near]), (-6, [near]), (-5, [near]), (-4, []), (-3, [near]),
                (-2, [far]), (13, [near]), (20, [near]), (21, [near]),
                (24, [near]), (25, [near]), (30, [near]), (32, [near]),
            ]
        ])
    buffer = client.app.state.media.buffer
    for index, offset in enumerate([-60, 0, 30, 40]):
        record(buffer / f'1793747900984577979-{index:06}.ts', end + offset, [[BOX]])

    route = f'/house/api/dishes/{oid}/prior-presence'
    assert client.get(route, headers={'Authorization': ''}).status_code == 401
    assert client.get('/house/api/dishes/9999/prior-presence').status_code == 404
    response = client.get(route)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['location'] == 'Island'
    recent, earlier = result['moments']
    assert (recent['start'], recent['end'], recent['seconds']) == (end + 20, end + 25, 5)
    assert (earlier['start'], earlier['end'], earlier['seconds']) == (end - 6, end - 3, 1)
    playback = client.get('/house/api/footage/chunk', params={'at': recent['at']})
    assert playback.status_code == 200, playback.text

    url = urlsplit(recent['thumbnail_url'])
    image = client.get(url.path + '?' + url.query, headers={'Authorization': ''})
    assert image.status_code == 200, image.text if image.status_code != 200 else ''
    assert image.headers['content-type'] == 'image/jpeg'
    assert Image.open(BytesIO(image.content)).size == (320, 180)
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert client.get(url.path, params=query | {'at': recent['at'] + 1}).status_code == 403
    client.app.state.store.archive_resident(client.people[0]['id'])
    assert client.get(url.path, params=query).status_code == 403


def test_presence_caps_moments_and_omits_expired_recording(house_client):  # noqa: F811
    client = house_client
    store = client.app.state.store
    end = int(time.time()) - 180
    item = store.create_obligation(None, [{'kind': 'cup', 'quantity': 1}],
                                   at=datetime.fromtimestamp(end + 1, timezone.utc), box=BOX)
    buffer = client.app.state.media.buffer
    with sqlite3.connect(store.root / 'journal.db') as journal:
        for index in range(8):
            at = end - 30 * index
            path = buffer / f'1793747900984577979-{index:06}.ts'
            path.write_bytes(b'footage')
            os.utime(path, (at + 2, at + 2))
            journal.execute('INSERT INTO frames VALUES (?,?)',
                            (at, json.dumps([{'kind': 'person', 'score': .9, 'box': BOX}])))
    route = f"/house/api/dishes/{item['id']}/prior-presence"
    response = client.get(route)
    assert response.status_code == 200, response.text
    assert [m['at'] for m in response.json()['moments']] == [end - 30 * i for i in range(1, 6)]
    with client.app.state.house.footage.index_lock:
        client.app.state.house.footage.scanned = 0
    for path in buffer.iterdir():
        path.unlink()
    assert client.get(route).json()['moments'] == []
