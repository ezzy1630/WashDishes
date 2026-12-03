"""Small house-facing API, separate from the private operator/camera dashboard."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from datetime import datetime, timedelta
from functools import lru_cache, wraps
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.routing import APIRoute
from PIL.JpegImagePlugin import JpegImageFile
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.gzip import GZipMiddleware

from . import (
    collage,
    evidence_claims,
    evidence_image,
    house_cleanup,
    house_verdicts,
    house_visits,
    league,
    review_evidence,
    review_objects,
)
from .coverage import coverage
from .house_auth import HouseConfig, JWTVerifier, SupabaseAdmin
from .house_images import Thumbnails
from .house_schema import slug_for
from .store import parse_stamp, stamp, utcnow


@lru_cache(maxsize=2048)
def _jpeg_size(path: Path, modified: int, size: int) -> tuple[int, int]:
    # File identity invalidates replacements; Pillow reads only the JPEG header.
    with JpegImageFile(path) as image:
        return image.size


def _reviewed_use(store, oid: int, data: dict, due_at: str | None) -> bool:
    review = data.get('review')
    if not isinstance(review, dict) or review.get('passed') is not True:
        return False
    scores = review.get('scores')
    linked = scores.get('linked') if isinstance(scores, dict) else None
    if type(linked) is not int or linked < 2:
        return False
    using = data.get('using_at')
    if not due_at or not isinstance(using, list) or len(using) != 2 or not evidence_claims.valid_camera_box(data.get('late_box')):
        return False
    times = [data.get('before_at'), *using, data.get('late_at')]
    return (all(type(at) in (int, float) for at in times)
            and all(a < b for a, b in zip(times, times[1:]))
            and times[-1] >= evidence_claims.personal_deadline(store, oid, using[-1]))


@lru_cache(maxsize=24)
def _resident_jpeg(data: str, title: str, location: str, frames: tuple, pair: bool) -> bytes:
    return collage.render_resident(json.loads(data) | {'dish': title, 'location': location},
                                   {key: path.read_bytes() for key, path, _, _ in frames}, pair=pair)


@lru_cache(maxsize=12)
def _sightings_jpeg(location: str, frames: tuple, resident_name: str | None = None) -> bytes:
    pictures = [path.read_bytes() for path, *_ in frames]
    if pictures[0] == pictures[1]:
        raise ValueError('The two observations have the same picture.')
    boxes = [box for _, _, _, _, box in frames]
    region = evidence_image.region(boxes, pictures[0])
    panels = [{'jpeg': photo, 'label': label, 'time': parse_stamp(at).astimezone(collage.timezone()).strftime('%a, %b %-d · %-I:%M:%S %p'),
               'boxes': [box], 'region': region}
              for (_, _, _, at, box), photo, label in zip(frames, pictures, ('First seen', 'Seen again'), strict=True)]
    subtitle = f'Household attribution: {resident_name} · Washing unconfirmed' if resident_name else 'Use and washing are unconfirmed.'
    return evidence_image.render(collage.place(location), subtitle, panels)


class Write(BaseModel):
    model_config = ConfigDict(extra='forbid')


NamingBasis = Literal['firsthand', 'evidence']


class Name(Write):
    resident_id: int = Field(ge=1, strict=True)
    basis: NamingBasis | None = None


class SplitItem(Write):
    dish_id: int = Field(ge=1, strict=True)
    resident_id: int | None = Field(ge=1, strict=True)
    basis: NamingBasis


class Split(Write):
    items: list[SplitItem] = Field(min_length=1)


class Dispute(Write):
    note: str = Field(default='', max_length=1000)


class Settle(Write):
    decision: str


class Verdict(Write):
    verdict: str
    of_visit_id: str | None = Field(default=None, max_length=200)


class Join(Write):
    token: str = Field(min_length=20, max_length=100)
    password: str = Field(min_length=8, max_length=256)


class Invite(Write):
    token: str = Field(min_length=20, max_length=100)


class HouseJoin(Join):
    resident_id: int = Field(ge=1, strict=True)


class Weights(Write):
    pan: int = Field(default=2, ge=0, le=100, strict=True)
    pot: int = Field(default=2, ge=0, le=100, strict=True)
    default: int = Field(default=1, ge=0, le=100, strict=True)


class Rules(Write):
    enabled: bool = Field(default=True, strict=True)
    weights: Weights = Field(default_factory=Weights)
    min_points: int = Field(default=4, ge=1, le=10000, strict=True)
    min_lead: int = Field(default=2, ge=0, le=10000, strict=True)


class Override(Write):
    resident_id: int | None = Field(default=None, ge=1, strict=True)


class RateLimit:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries: dict[str, list[float]] = {}

    def check(self, key: str, *, count: int = 20, seconds: int = 60) -> None:
        now = time.monotonic()
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if v[-1] > now - 900}
            recent = [t for t in self.entries.get(key, []) if t > now - seconds]
            if len(recent) >= count:
                raise HTTPException(429, 'A little too quick! Wait a minute before trying again.')
            if key not in self.entries and len(self.entries) >= 2048:
                raise HTTPException(429, 'The house is busy. Try again shortly.')
            self.entries[key] = [*recent, now]


class ReadBudget:
    """Bound admitted work and concurrent workers without waiting on Store.lock.

    Ordinary overlap (two housemates opening the link together, or one phone's
    overlapping refreshes) waits briefly for a slot instead of failing. Waiters are
    capped, so a flood still gets 429 without tying up the server's thread pool.
    """
    def __init__(self, *, per_identity: int, total: int, concurrent: int, per_concurrent: int = 1,
                 wait: float = 2.0, max_waiting: int = 8):
        self.rate = RateLimit()
        self.per_identity, self.total = per_identity, total
        self.concurrent, self.per_concurrent = concurrent, per_concurrent
        self.wait, self.max_waiting = wait, max_waiting
        self.ready = threading.Condition()
        self.running = 0
        self.waiting = 0
        self.active: dict[str, int] = {}

    def _free(self, identity: str) -> bool:
        return self.running < self.concurrent and self.active.get(identity, 0) < self.per_concurrent

    @contextmanager
    def admit(self, identity: str):
        self.rate.check(identity, count=self.per_identity)
        self.rate.check('global', count=self.total)
        with self.ready:
            if not self._free(identity):
                if self.waiting >= self.max_waiting:
                    raise HTTPException(429, 'The house is busy. Try again shortly.')
                self.waiting += 1
                try:
                    admitted = self.ready.wait_for(lambda: self._free(identity), timeout=self.wait)
                finally:
                    self.waiting -= 1
                if not admitted:
                    raise HTTPException(429, 'The house is busy. Try again shortly.')
            self.running += 1
            self.active[identity] = self.active.get(identity, 0) + 1
        try:
            yield
        finally:
            with self.ready:
                self.running -= 1
                self.active[identity] -= 1
                if not self.active[identity]:
                    del self.active[identity]
                self.ready.notify_all()


def client_identity(request: Request) -> str:
    # Only the dedicated loopback tunnel socket carries trusted edge metadata.
    value = request.headers.get('cf-connecting-ip')
    if request.scope.get('server', (None, None))[1] == request.app.state.house_tunnel_port and value:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            raise HTTPException(400, 'The client address is invalid.') from None
    return request.client.host if request.client else 'local'


class HouseBoundary:
    """Tunnel headers cannot reach the operator app; CORS is scoped to /house/."""
    def __init__(self, app, site_origin: str, tunnel_port: int):
        self.app, self.site_origin, self.tunnel_port = app, site_origin, tunnel_port
        self.json_app = GZipMiddleware(app, minimum_size=1024, compresslevel=1)
        # Admission happens on the event loop, before auth/handlers can consume
        # sync workers or wait on the camera's Store.lock. Ten housemates fit;
        # excess work is bounded independently of FastAPI's shared thread pool.
        self.workers = asyncio.Semaphore(2)
        self.waiting = 0

    async def __call__(self, scope, receive, send):
        if scope['type'] not in ('http', 'websocket'):
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get('headers', [])}
        house = scope['path'].startswith('/house/')
        tunnel = scope.get('server', (None, None))[1] == self.tunnel_port
        if (tunnel or 'cf-connecting-ip' in headers) and not house:
            if scope['type'] == 'websocket':
                return await send({'type': 'websocket.close', 'code': 1008})
            return await JSONResponse({'detail': 'Only the house app is available here.'}, status_code=404 if tunnel else 403)(scope, receive, send)
        if not house or scope['type'] == 'websocket':
            return await self.app(scope, receive, send)
        origin = headers.get('origin')
        if origin and (not self.site_origin or origin != self.site_origin):
            return await JSONResponse({'detail': 'This house app origin is not allowed.'}, status_code=403)(scope, receive, send)

        worker_held = False

        async def house_send(message):
            nonlocal worker_held
            if message['type'] == 'http.response.start':
                # Bound handler work, not the client's download speed. File I/O
                # streams after this; a slow phone must not occupy an API slot.
                if worker_held:
                    self.workers.release()
                    worker_held = False
                extra = [(b'cache-control', b'private, no-store')]
                if origin:
                    extra += [(b'access-control-allow-origin', origin.encode()), (b'vary', b'Origin'),
                              (b'access-control-expose-headers', b'Accept-Ranges, Content-Range, Content-Length')]
                message['headers'] = [(k, v) for k, v in message.get('headers', []) if k.lower() != b'cache-control'] + extra
            await send(message)

        if scope.get('method') == 'OPTIONS':
            requested = {v.strip().lower() for v in headers.get('access-control-request-headers', '').split(',') if v.strip()}
            if headers.get('access-control-request-method') not in ('GET', 'HEAD', 'POST') or requested - {'authorization', 'content-type', 'range'}:
                return await JSONResponse({'detail': 'That house request is not allowed.'}, status_code=403)(scope, receive, house_send)
            return await Response(status_code=204, headers={'Access-Control-Allow-Methods': 'GET, HEAD, POST, OPTIONS',
                'Access-Control-Allow-Headers': 'Authorization, Content-Type, Range', 'Access-Control-Max-Age': '600'})(scope, receive, house_send)
        # Viewer count must never refuse footage. Clip preparation runs at low
        # priority outside this gate, which only protects the database lock.
        if scope['path'].startswith(('/house/footage/', '/house/api/footage')):
            return await self.app(scope, receive, house_send)
        if self.waiting >= 20:
            return await JSONResponse({'detail': 'The house is busy. Try again shortly.'}, status_code=429)(scope, receive, house_send)
        self.waiting += 1
        try:
            await asyncio.wait_for(self.workers.acquire(), timeout=2)
        except asyncio.TimeoutError:
            return await JSONResponse({'detail': 'The house is busy. Try again shortly.'}, status_code=429)(scope, receive, house_send)
        finally:
            self.waiting -= 1
        worker_held = True
        try:
            compress = scope['method'] == 'GET' and scope['path'] in ('/house/api/week', '/house/api/learning')
            target = self.json_app if compress else self.app
            return await target(scope, receive, house_send)
        finally:
            if worker_held:
                self.workers.release()


class HouseRoute(APIRoute):
    def __init__(self, *args, endpoint, **kwargs):
        @wraps(endpoint)
        def work(*a, **kw):
            try:
                # Linux priorities are per native thread. Camera/inference
                # threads are independent and retain normal priority.
                os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
            except (AttributeError, OSError):
                pass
            return endpoint(*a, **kw)
        super().__init__(*args, endpoint=work, **kwargs)


class House:
    def __init__(self, store, media, config: HouseConfig):
        self.store, self.media, self.config = store, media, config
        self.verifier = JWTVerifier(config)
        self.admin = SupabaseAdmin(config)
        self.limiter = RateLimit()
        self.join_limiter = RateLimit()
        self.week_budget = ReadBudget(per_identity=60, total=240, concurrent=2)
        self.media_budget = ReadBudget(per_identity=120, total=600, concurrent=8, per_concurrent=8)
        self.media_visibility: OrderedDict[str, bool] = OrderedDict()
        self.media_revision = None
        self.thumbnails = Thumbnails()
        self.join_lock = threading.Lock()
        path = store.root / 'house-media.key'
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, 'wb') as secret_file:
                secret_file.write(secrets.token_bytes(32))
        self.media_key = path.read_bytes()
        if len(self.media_key) != 32:
            raise ValueError('The house media signing key must contain exactly 32 bytes.')
        path.chmod(0o600)

    @asynccontextmanager
    async def scheduler(self, enabled: bool):
        async def run():
            from starlette.concurrency import run_in_threadpool
            while True:
                try:
                    await run_in_threadpool(league.close_weeks, self.store)
                    await run_in_threadpool(self.footage.cleanup)
                except (OSError, sqlite3.Error):
                    logging.getLogger(__name__).exception('Weekly close failed; retrying on the next minute.')
                try:
                    # The first full scan of days of segments can outlast the site's
                    # request timeout on a busy start, so no viewer should pay for it.
                    await run_in_threadpool(self.footage.inventory)
                except Exception:
                    logging.getLogger(__name__).exception('Footage index refresh failed; retrying on the next minute.')
                await asyncio.sleep(60)
        task = asyncio.create_task(run()) if enabled else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            self.footage.close()

    def resident(self, request: Request) -> dict:
        if request.app.state.config.demo or request.app.state.config.snapshot:
            raise HTTPException(503, 'House accounts are unavailable in demo and snapshot mode.')
        scheme, _, token = request.headers.get('authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not token:
            raise HTTPException(401, 'Sign in to see the house.')
        subject = self.verifier.subject(token)
        with self.store.lock:
            row = self.store.conn.execute('SELECT * FROM residents WHERE active=1 AND auth_user_id=?', (subject,)).fetchone()
        if not row:
            raise HTTPException(403, 'Your account is not linked to an active housemate. Ask the operator for a sign-in link.')
        resident = dict(row)
        if request.method == 'POST':
            self.limiter.check(f"user:{resident['id']}")
        return resident

    def signed_url(self, evidence: dict, *, now=None) -> str | None:
        now = now or utcnow()
        if not self.config.public_origin or evidence['expired'] or parse_stamp(evidence['expires_at']) <= now:
            return None
        exp = min(int(now.timestamp()) + 1800, int(parse_stamp(evidence['expires_at']).timestamp()))
        signature = hmac.new(self.media_key, f"{evidence['id']}:{exp}".encode(), hashlib.sha256).hexdigest()
        return f"{self.config.public_origin}/house/media/{quote(evidence['id'], safe='')}?exp={exp}&sig={signature}"

    def evidence_for(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        # Resolve ids first: an OR with kind makes SQLite scan every snapshot
        # before checking week membership. The outer lookup uses evidence's key.
        members = json.dumps(ids)
        return [dict(r) for r in self.store.conn.execute(
            """SELECT * FROM evidence WHERE id IN (
                SELECT id FROM evidence WHERE kind IN ('snapshot','filmstrip')
                    AND obligation_id IN (SELECT value FROM json_each(?))
                UNION SELECT v.evidence_id FROM arrival_visits v JOIN arrival_visit_members m ON m.visit_id=v.id
                    WHERE m.obligation_id IN (SELECT value FROM json_each(?))
                UNION SELECT id FROM evidence WHERE kind='filmstrip' AND label='arrival'
                    AND EXISTS (SELECT 1 FROM json_each(evidence.capture,'$.obligation_ids')
                        WHERE value IN (SELECT value FROM json_each(?)))) ORDER BY created_at,id""",
            (members, members, members)) if r['kind'] in ('snapshot', 'filmstrip')]

    def image_size(self, evidence, url) -> dict:
        if not evidence or not url:
            return {'width': None, 'height': None}
        try:
            path = self.store.root / 'media' / evidence['filename']
            info = path.stat()
            width, height = _jpeg_size(path, info.st_mtime_ns, info.st_size)
            return {'width': width, 'height': height}
        except (OSError, ValueError, SyntaxError):
            return {'width': None, 'height': None}

    def dish(self, item: dict, residents: list[dict], settings: dict, *, actor: dict | None, closed: bool,
             evidence: list[dict], proof=None, live_proof=None, claim_ids=None, reviewed=False, dimensions=True) -> dict:
        people = {r['id']: {'id': r['id'], 'name': r['name']} for r in residents}
        owner = people.get(item['resident_id']) if item['confidence'] == 'confirmed' and league.human_named(item) else None
        by = people.get(item.get('named_by'))
        dispute = None
        if item.get('dispute_state'):
            dispute = {'state': item['dispute_state'], 'by': people.get(item['dispute_by']),
                       'note': item['dispute_note'], 'at': item['dispute_at'],
                       'settled_by': people.get(item['dispute_settled_by'])}
        media = [e for e in evidence if e['obligation_id'] == item['id']]
        filmstrip = next((e for e in reversed(media) if e['label'] == 'dish story' and not e['expired']
                          and parse_stamp(e['expires_at']) > utcnow()), None)
        filmstrip = filmstrip or next((e for e in reversed(media) if e['kind'] == 'filmstrip' and e['label'] == 'arrival'), None)
        photos = [e for e in reversed(media) if e['kind'] == 'snapshot' and not e['expired'] and parse_stamp(e['expires_at']) > utcnow()]
        # The site's “later photo” must be the matching deadline observation when retained.
        photo = next((e for e in photos if e['label'] == 'Matching dish still visible after the deadline'), None)
        photo = photo or next((e for e in photos if e['label'] == 'Dish left unattended'), None)
        photo = photo or next(iter(photos), None)
        open_dispute = item.get('dispute_state') == 'open' or item['lifecycle'] == 'disputed'
        operator = actor is None
        actor_id = actor['id'] if actor else None
        eligible_settler = operator or actor_id not in (item.get('dispute_by') or item.get('resident_id'), item.get('named_by'))
        def photo_url(evidence):
            if not evidence or evidence['expired'] or parse_stamp(evidence['expires_at']) <= utcnow():
                return None
            return f"/api/evidence/{evidence['id']}" if operator else self.signed_url(evidence)
        strip_url, still_url = photo_url(filmstrip), photo_url(photo)
        claims = evidence_claims.dish_claims(item, [e for e in evidence if claim_ids is None or e['id'] in claim_ids], proof)
        by_id = {e['id']: e for e in evidence}
        for observation in claims:
            if actor is not None:
                observation.pop('reason', None)
            if eid := observation.get('evidence_id'):
                entry = by_id[eid]
                with suppress(ValueError):
                    if (url := photo_url(entry)) and self.media.safe_path(entry['filename']).is_file():
                        observation['image_url'] = url
            elif ((key := observation.get('panel')) and proof == live_proof
                  and evidence_claims.proof_retained(proof) and evidence_claims.proof_path(self.store.root, item['id'], key)):
                observation['image_url'] = self.proof_frame_url(observation, actor)
        verified = (reviewed and proof == live_proof
                    and {c.get('panel') for c in claims if c['image_url']} >= {'before', 'using1', 'using2', 'late'})
        return {'id': item['id'], 'kind': item['dishes'][0]['kind'],
                'title': self.store.dish_description(item['dishes']), 'location': item['location'],
                'out_since': item['created_at'], 'due_at': item['due_at'], 'gone_at': item['resolved_at'],
                'points': 0 if open_dispute else league.points(item, settings), 'resident': owner,
                'named_by': by, 'named_at': item.get('named_at'), 'named_basis': item.get('named_basis'),
                'dispute': dispute, 'claims': claims, 'verified_proof': verified,
                'filmstrip_url': strip_url, 'photo_url': still_url,
                **({f'filmstrip_{k}': v for k, v in self.image_size(filmstrip, strip_url).items()}
                   | {f'photo_{k}': v for k, v in self.image_size(photo, still_url).items()} if dimensions else {}),
                'can_name': not closed and not open_dispute and (operator or owner is None),
                'can_dispute': not closed and owner is not None and not open_dispute and (operator or owner['id'] == actor_id),
                'can_settle': not closed and open_dispute and eligible_settler}

    def week(self, start: str | None, actor: dict | None, *, _include_hidden=False, include_guess=True,
             dimensions=True) -> dict:
        # Copy a week-scoped snapshot under the camera lock. Signing, formatting,
        # JPEG header I/O and response serialization must never hold that lock.
        with self.store.lock:
            data = league.snapshot(self.store, start)
            closed = data['week']['closed']
            residents = data.get('residents') or self.store.residents()
            evidence = data.get('evidence', []) if closed else self.evidence_for([d['id'] for d in data['dishes']])
            claim_ids = {e['id'] for e in evidence} if closed else None
            if closed:
                # Backfill may add pictures after a week's decisions froze. Read
                # only those independent story images; never rewrite the snapshot
                # or import new membership, names, scores, or arrival metadata.
                known = {e['id'] for e in evidence}
                evidence = [*evidence, *(e for e in self.evidence_for([d['id'] for d in data['dishes']])
                                        if e['label'] == 'dish story' and e['id'] not in known)]
            live = {r['id']: dict(r) for r in self.store.conn.execute(
                'SELECT id,expired,expires_at,filename FROM evidence WHERE id IN (SELECT value FROM json_each(?))',
                (json.dumps([e['id'] for e in evidence]),))}
            evidence = [e | live[e['id']] for e in evidence if e['id'] in live]
            raw = {d['id']: d for d in data['dishes']}
            live_proofs = evidence_claims.proof_records(self.store, list(raw))
            proofs = data.get('proof_claim_records', {}) if closed else live_proofs
            reviewed = {oid for oid, proof_data in self.store.conn.execute(
                """SELECT obligation_id,data FROM proofs
                   WHERE obligation_id IN (SELECT value FROM json_each(?)) AND status='ready'
                   AND json_type(data,'$.review.passed')='true'""",
                (json.dumps(list(raw)),)) if _reviewed_use(self.store, oid, json.loads(proof_data), raw[oid]['due_at'])} if live_proofs else set()
            # A new review can finish after the scores froze. Refresh its evidence
            # for existing members while retaining the week's names and standings.
            proofs = proofs | {str(oid): live_proofs[str(oid)] for oid in reviewed}
            cleanup = house_cleanup.items(self.store, utcnow()) if data['week']['start'] == league.week_bounds()['start'] else []
            samples = {r['obligation_id']: dict(r) for r in self.store.conn.execute(
                'SELECT obligation_id,embedding,tight_embedding FROM dish_samples WHERE id IN (SELECT max(id) FROM dish_samples WHERE obligation_id IN (SELECT value FROM json_each(?)) GROUP BY obligation_id)',
                (json.dumps(list(raw)),))}
            memories = [dict(r) for r in self.store.conn.execute('SELECT m.embedding,m.area_id,m.area_role,r.verdict FROM remembered_objects m JOIN dish_reviews r ON r.event_id=m.event_id')]
            areas = self.store.settings()['areas']
            hidden = set() if _include_hidden else {r[0] for r in self.store.conn.execute('SELECT visit_id FROM house_hidden_visits WHERE resident_id=?', (actor['id'] if actor else 0,))}
            current = league.week_bounds()
            first = league.week_times(current)[0]
            beginning = league.start_week(self.store)
            history = {r['start']: r['pick_name'] for r in self.store.conn.execute(
                "SELECT start,json_extract(snapshot,'$.pick.name') pick_name FROM league_weeks WHERE start>=?", ((first.date() - timedelta(weeks=7)).isoformat(),))}
            recent = (self.recent_proof(actor, current['start'], beginning)
                      if actor and not _include_hidden and data['week']['start'] == current['start'] else None)
        data = league.project(data)
        probe = review_evidence.kitchen_probe(self.store.root)
        object_probe = review_objects.probe(self.store.root)
        for memory in memories:
            memory['embedding'] = json.loads(memory['embedding'])
        non_dish_memories = [m for m in memories if m['verdict'] == 'not_dish']
        # Same configured area geometry as Inventory, without importing inference.
        from .inventory import area_for
        signals = {}
        for oid, item in raw.items():
            box = item.get('box')
            box = json.loads(box) if isinstance(box, str) else box
            sample = samples.get(oid, {})
            area = area_for(box, areas) if box else None
            signals[oid] = review_evidence.signals(sample.get('embedding'), probe, memories,
                                                  area) | review_objects.signals(
                                                      sample.get('tight_embedding'), object_probe)
            # A clean pan can be dirty on its next trip. Only explicit object
            # corrections teach this review demotion; keep the admission guard unchanged.
            signals[oid]['remembered_non_dish'] = review_evidence.signals(
                sample.get('embedding'), None, non_dish_memories, area)['remembered_near_match']
        evidence_by_dish = {}
        for entry in evidence:
            evidence_by_dish.setdefault(entry['obligation_id'], []).append(entry)
        dishes = [self.dish(d, residents, data['rules'], actor=actor, closed=closed,
                            evidence=evidence_by_dish.get(d['id'], []),
                            proof=proofs.get(str(d['id'])), live_proof=live_proofs.get(str(d['id'])), claim_ids=claim_ids,
                            reviewed=d['id'] in reviewed, dimensions=dimensions)
                  for d in data['dishes']]
        skipped_items = {d['id'] for d in dishes if raw[d['id']].get('house_split') and not d['resident']
                         and f"dish-{d['id']}" in hidden and not closed}
        for dish in dishes:
            if dish['id'] in skipped_items:
                dish['can_name'] = False
        visits = self.visits(data['dishes'], dishes, evidence, residents, actor=actor,
                             groups=data.get('visit_groups'), duplicates=data.get('duplicates'),
                             signals=signals, include_guess=include_guess, dimensions=dimensions)
        # A personal skip should never hide a subsequent attribution from its subject.
        if actor:
            hidden.difference_update(v['id'] for v in visits if any(
                (d['resident'] or {}).get('id') == actor['id'] for d in v['dishes']))
        # Keep records/history, but closed weak unnamed visits are no longer pending.
        pending = [v for v in visits if (any(d['id'] not in skipped_items and d['resident'] is None and (d['dispute'] or {}).get('state') != 'open'
                                             for d in v['dishes']))
                   and not (closed and v['evidence'] == 'weak') and v['id'] not in hidden]
        answerable = next((v for v in pending if not closed and v['answerability'] == 3
                           and (v['can_name'] or v['can_split'])), None)
        hidden_dishes = {oid for v in visits if v['id'] in hidden for oid in v['dish_ids']}
        visits = [v for v in visits if v['id'] not in hidden]
        dishes = [d for d in dishes if d['id'] not in hidden_dishes]
        people = {r['id']: {'id': r['id'], 'name': r['name']} for r in residents}
        verdicts = [{'visit_id': v['visit_id'], 'title': v['title'], 'kind': v['verdict'],
                     'by': people.get(v['by_id']), 'at': v['at'], 'of_visit_id': v['of_visit_id']}
                    for v in data.get('verdicts', [])]
        weeks = []
        for offset in range(8):
            start_date = (first.date() - timedelta(weeks=offset)).isoformat()
            if start_date < beginning:
                break
            weeks.append({'start': start_date, 'pick_name': history.get(start_date), 'closed': start_date in history})
        return {k: data[k] for k in ('week', 'rules', 'standings', 'pick', 'on_duty')} | {
            'start_week': beginning,
            'dishes': dishes, 'visits': visits, 'unnamed_count': sum(d['resident'] is None and d['id'] not in skipped_items for d in dishes),
            'unreviewed_count': len(pending),
            'clear_count': sum(v['evidence'] != 'weak' for v in pending),
            'weak_count': sum(v['evidence'] == 'weak' for v in pending),
            'answerable_visit_id': answerable['id'] if answerable else None,
            'cleanup_items': cleanup, 'verdicts': verdicts, 'weeks': weeks, 'recent_proof': recent}

    def visits(self, raw_dishes, dishes, evidence, residents, *, actor, groups=None, duplicates=None, signals=None,
               include_guess=True, dimensions=True):
        raw = {d['id']: d for d in raw_dishes}
        formatted = {d['id']: d for d in dishes}
        people = {r['id']: r for r in residents}
        visits = []
        evidence_by_id = {e['id']: e for e in evidence}
        now = utcnow()
        stories = {e['obligation_id']: e for e in evidence
                   if e['label'] == 'dish story' and not e['expired'] and parse_stamp(e['expires_at']) > now}
        gate = self.store.identity_display_gate() if include_guess else {'active': False}
        for group in house_visits.groups(raw_dishes, evidence, visits=groups, duplicates=duplicates):
            guess = None
            source = house_visits.identity_capture(self.store, group) if gate['active'] else None
            if source:
                identity = source['identity']
                guess_id, score, _, seen = self.store.suggest_identity(identity.get('cues', {}),
                    at=parse_stamp(source['created_at']), context=identity.get('context'),
                    exclude_obligation=source['obligation_id'])
                person = people.get(guess_id)
                if person and score is not None and score >= gate['threshold']:
                    guess = {'resident_id': person['id'], 'name': person['name'],
                             'basis': seen.get('basis') or 'Appearance suggestion; check the arrival photos.'}
            filmstrip = group['filmstrip']
            canonical = [oid for oid in group['dish_ids'] if oid not in group['duplicate_of']]
            if len(canonical) == 1:
                filmstrip = stories.get(canonical[0]) or filmstrip
            # Refresh retention from live evidence; never fall back to a superseded strip.
            filmstrip = evidence_by_id.get(filmstrip['id']) if filmstrip else None
            url = None
            if filmstrip and not filmstrip['expired'] and parse_stamp(filmstrip['expires_at']) > now:
                url = self.signed_url(filmstrip, now=now) if actor else f"/api/evidence/{filmstrip['id']}"
            size = {f'filmstrip_{k}': v for k, v in self.image_size(filmstrip, url).items()} if dimensions else {}
            for oid in group['dish_ids']:
                if len(canonical) > 1 and oid in stories:
                    continue
                formatted[oid]['filmstrip_url'] = url
                formatted[oid].update(size)
            member_signals = [(signals or {}).get(oid, {}) for oid in group['dish_ids']]
            rating_capture = group.get('capture', {})
            if filmstrip and filmstrip['label'] == 'dish story':
                # An identity guess belongs to its original arrival anchor, not
                # different visitors selected by the independent spot story.
                guess = None
                capture = filmstrip['capture']
                capture = json.loads(capture) if isinstance(capture,str) else capture
                # Rate the people actually shown, without rewriting arrival or
                # membership metadata (or claiming that proximity proves use).
                rating_capture = rating_capture | {'frames': capture.get('frames', [])}
            rating = review_evidence.rate(rating_capture, has_filmstrip=bool(url),
                has_photo=any(formatted[oid]['photo_url'] for oid in group['dish_ids']),
                dish_confident=all(s.get('dish_confident', False) for s in member_signals),
                remembered_near_match=any(s.get('remembered_near_match', False) for s in member_signals),
                # A mixed visit stays visible. Missing features cannot vote to hide a member.
                non_dish=bool(member_signals) and all(s.get('non_dish', False) or s.get('remembered_non_dish', False)
                                                     for s in member_signals),
                dish_likely=bool(member_signals) and all(s.get('dish_likely', False) for s in member_signals))
            for oid in group['dish_ids']:
                if group['arrival_seen']:
                    formatted[oid]['claims'].extend(evidence_claims.strip_claims(
                        oid, group.get('capture', {}).get('frames', []), 'arrival'))
                    formatted[oid]['claims'].sort(key=lambda c: c['at'])
            if any(formatted[oid]['verified_proof'] for oid in group['dish_ids']):
                rating = {'evidence': 'strong', 'reason': None}
            visits.append(house_visits.serialize(group, raw, formatted, guess=guess, filmstrip_url=url) | rating)
        # Stable passes preserve newest first within each evidence tier.
        visits.sort(key=lambda v: (parse_stamp(v['at']), v['id']), reverse=True)
        visits.sort(key=lambda v: {'strong': 0, 'fair': 1, 'weak': 2}[v['evidence']])
        visits.sort(key=lambda v: -v['answerability'] if v['answerability'] >= 2 else 0)
        return visits

    def review_members(self, group, aliases) -> list[int]:
        excluded = {row[0] for row in self.store.conn.execute('''SELECT obligation_id
            FROM house_verdicts WHERE verdict='not_dish'
            AND obligation_id IN (SELECT value FROM json_each(?))''', (json.dumps(group['dish_ids']),))}
        return [oid for oid in group['dish_ids'] if oid not in aliases and oid not in excluded]

    def visit_for_dish(self, oid: int) -> dict | None:
        visits = house_visits.catalog(self.store)
        aliases = house_visits.duplicate_map(self.store, visits)
        canonical = aliases.get(oid, oid)
        for group in visits:
            if canonical in group['dish_ids']:
                members = self.review_members(group, aliases)
                if canonical in members:
                    return group | {'dish_ids': members}
        if oid in aliases:
            return {'id': f'dish-{canonical}', 'dish_ids': [canonical]}
        return None

    def review_visit(self, visit_id, actor):
        store = self.store
        league.close_weeks(store)
        group = self.visit_group(visit_id)
        items = [store.obligation(oid) for oid in group['dish_ids']]
        for item in items:
            try:
                league.assert_unfrozen(store, item)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
        if not items[0]['followup_at']:
            raise HTTPException(404, 'That visit is not in the house league.')
        week = league.week_bounds(now=parse_stamp(items[0]['followup_at']))['start']
        current = next((v for v in self.week(week, actor, _include_hidden=True, include_guess=False)['visits']
                        if v['id'] == visit_id), None)
        if current is None or set(current['dish_ids']) != set(group['dish_ids']):
            raise HTTPException(409, 'Some dishes in this visit cannot be reviewed. Refresh the week.')
        return group, week, current

    def split_visit(self, visit_id: str, choices: list[SplitItem], actor: dict) -> dict:
        store = self.store
        with store.lock:
            group, week, current = self.review_visit(visit_id, actor)
            members = {d['id']: d for d in current['dishes']}
            ids = {choice.dish_id for choice in choices}
            if len(ids) != len(choices) or not ids <= members.keys():
                raise HTTPException(400, 'Choose each dish in this visit at most once.')
            if not (current['can_split'] or current['split']):
                raise HTTPException(409, 'There are no dishes available to split in this visit.')
            with store.conn:
                at = utcnow()
                for choice in choices:
                    if choice.resident_id is None:
                        continue
                    dish = members[choice.dish_id]
                    if ((dish['resident'] or {}).get('id') == choice.resident_id
                            and (dish['named_by'] or {}).get('id') == actor['id']
                            and dish['named_basis'] == choice.basis and (dish['dispute'] or {}).get('state') != 'open'):
                        continue
                    self.change(choice.dish_id, 'name', choice.model_dump(), actor, _in_visit=True, _at=at)
                store.conn.executemany('UPDATE obligations SET house_split=1 WHERE id=? AND house_split=0',
                                       [(oid,) for oid in group['dish_ids']])
            return next(v for v in self.week(week, actor, _include_hidden=True, include_guess=False)['visits']
                        if v['id'] == visit_id)

    def change_visit(self, visit_id: str, action: str, body: dict, actor: dict | None) -> dict:
        store = self.store
        with store.lock:
            group, week, current = self.review_visit(visit_id, actor)
            if current['split']:
                raise HTTPException(409, 'This visit was split. Review each dish separately.')
            with store.conn:
                at = utcnow()
                if ((action == 'name' and not body.get('basis'))
                        or (action == 'settle' and body['decision'] == 'them'
                            and not any(d['named_basis'] for d in current['dishes']))):
                    source = house_visits.identity_capture(store, group)
                    # Teach only from the legacy arrival decision that actually links the person's crop.
                    for oid in group['dish_ids']:
                        selected = source if source and source['obligation_id'] == oid else None
                        identity = selected['identity'] if selected else {}
                        store._replace_person_samples_locked(oid, identity.get('cues', {}), selected['id'] if selected else '',
                            at=parse_stamp(selected['created_at']) if selected else at, context=identity.get('context'))
                for oid in group['dish_ids']:
                    self.change(oid, action, body, actor, _in_visit=True, _at=at)
            return next(v for v in self.week(week, actor, _include_hidden=True, include_guess=False)['visits']
                        if v['id'] == visit_id)

    def visit_group(self, visit_id: str, *, allow_member=False) -> dict:
        visits = house_visits.catalog(self.store)
        aliases = house_visits.duplicate_map(self.store, visits)
        for group in visits:
            if group['id'] == visit_id:
                members = self.review_members(group, aliases)
                if not members:
                    raise HTTPException(409, 'This visit has no dishes left to review.')
                return group | {'dish_ids': members}
        if self.store.conn.execute("SELECT 1 FROM arrival_visits WHERE id=?", (visit_id,)).fetchone() or any(
                (group := house_visits.metadata(dict(row))) and group['id'] == visit_id
                for row in self.store.conn.execute("SELECT * FROM evidence WHERE kind='filmstrip' AND label='arrival'")):
            raise HTTPException(409, 'That visit was superseded. Refresh the week before reviewing it.')
        if visit_id.startswith('dish-') and visit_id[5:].isdigit():
            oid = int(visit_id[5:])
            if not allow_member and self.visit_for_dish(oid):
                raise HTTPException(409, 'This dish belongs to a visit. Refresh the week and name the visit together.')
            if oid in aliases:
                oid = aliases[oid]
            return {'id': f'dish-{oid}', 'dish_ids': [oid]}
        raise HTTPException(404, 'That visit was not found.')

    def verdict(self, visit_id: str, body: Verdict, actor: dict | None) -> dict:
        if body.verdict not in ('not_dish', 'clean', 'duplicate', 'cant_tell'):
            raise HTTPException(400, 'Choose not_dish, clean, duplicate, or cant_tell.')
        if body.verdict != 'duplicate' and body.of_visit_id is not None:
            raise HTTPException(400, 'Only duplicate answers need another visit.')
        store = self.store
        with store.lock:
            league.close_weeks(store)
            group = self.visit_group(visit_id)
            items = [store.obligation(oid) for oid in group['dish_ids']]
            for item in items:
                try:
                    league.assert_unfrozen(store, item)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
            if not items[0]['followup_at']:
                raise HTTPException(404, 'That visit is not in the house league.')
            week = league.week_bounds(now=parse_stamp(items[0]['followup_at']))['start']
            # Ignore this user's skip while retaining their signed-media/permission contract.
            current = next((v for v in self.week(week, actor, _include_hidden=True)['visits'] if v['id'] == visit_id), None)
            if current is None or set(current['dish_ids']) != set(group['dish_ids']):
                raise HTTPException(409, 'Some dishes in this visit cannot be reviewed. Refresh the week.')
            actor_id = actor['id'] if actor else None
            reviewer = f'resident:{actor_id}' if actor else 'operator'
            with store.dish_corrections():
                if actor is not None and body.verdict != 'cant_tell':
                    for item in items:
                        named = item['resident_id'] is not None and item['confidence'] == 'confirmed' and league.human_named(item)
                        disputed = item['dispute_state'] == 'open' or item['lifecycle'] == 'disputed'
                        if named or disputed or not current['can_name']:
                            raise HTTPException(409, "Already named — use That wasn't me to dispute it.")
                target = None
                if body.verdict == 'duplicate':
                    if not body.of_visit_id or body.of_visit_id == visit_id:
                        raise HTTPException(400, 'Choose the other visit that shows this dish.')
                    target = self.visit_group(body.of_visit_id, allow_member=True)
                    if set(target['dish_ids']) & set(group['dish_ids']):
                        raise HTTPException(400, 'A visit cannot duplicate itself.')
                    targets = [store.obligation(oid) for oid in target['dish_ids']]
                    for target_item in targets:
                        bounds = league.week_bounds(now=parse_stamp(target_item['followup_at'])) if target_item['followup_at'] else None
                        if not bounds or bounds['start'] < league.start_week(store) or not any(d['id'] == target_item['id'] for d in league.left_out(store, *league.week_times(bounds))):
                            raise HTTPException(400, 'Choose an original visit that is still in the league.')
                if body.verdict == 'cant_tell':
                    store.conn.execute('INSERT OR IGNORE INTO house_hidden_visits VALUES(?,?)', (actor_id or 0, visit_id))
                    # A human cannot tell who is depicted: keep their private skip and points
                    # contract, but stop using this visit as identity ground truth.
                    store.conn.executemany('UPDATE person_samples SET resident_id=NULL,hint_resident_id=NULL WHERE obligation_id=?',
                                           [(oid,) for oid in group['dish_ids']])
                    store._refresh_identity_suggestions()
                else:
                    if body.verdict == 'not_dish':
                        store.mark_not_dish(group['dish_ids'], reviewer)
                    elif body.verdict == 'clean':
                        store.mark_clean(group['dish_ids'], reviewer)
                    else:
                        for item in items:
                            kinds = {d['kind'] for d in item['dishes']}
                            # A person can correct a detector kind error by choosing one exact
                            # original dish. Never require matching detector labels for that.
                            matching = targets if len(targets) == 1 else [t for t in targets if {d['kind'] for d in t['dishes']} == kinds]
                            if len(matching) != 1:
                                raise HTTPException(400, 'Choose the specific original dish from that visit.')
                            store.mark_duplicate(item['id'], matching[0]['id'], reviewer)
                            house_verdicts.mark(store, [item['id']], 'duplicate', actor_id, matching[0]['id'])
                    # Keep resident attribution for the league alongside the correction audit.
                    for item in items:
                        if not store.conn.execute('SELECT 1 FROM house_verdicts WHERE obligation_id=?', (item['id'],)).fetchone():
                            house_verdicts.mark(store, [item['id']], body.verdict, actor_id)
                    store.conn.execute('INSERT OR REPLACE INTO house_visit_verdicts VALUES(?,?,?,?,?,?,?)',
                        (visit_id, body.verdict, actor_id, stamp(), body.of_visit_id, json.dumps(group['dish_ids']), current['title']))
                    store._event(None, 'house_visit_verdict', f"{actor['name'] if actor else 'The operator'} marked {current['title']}: {body.verdict}.",
                        {'visit_id': visit_id, 'obligation_ids': group['dish_ids'], 'verdict': body.verdict, 'by': actor_id, 'of_visit_id': body.of_visit_id})
            answer = current | {'points': 0 if body.verdict != 'cant_tell' else current['points'],
                'hidden': body.verdict == 'cant_tell', 'verdict': None if body.verdict == 'cant_tell' else {
                    'kind': body.verdict, 'by': {'id': actor['id'], 'name': actor['name']} if actor else None,
                    'at': stamp(), 'of_visit_id': body.of_visit_id},
                'can_name': False, 'can_dispute': False, 'can_settle': False}
            answer['aliases'] = [alias | {'verdict': answer['verdict']} for alias in current['aliases']]
            return answer

    def undo_verdict(self, visit_id: str) -> dict:
        store = self.store
        with store.lock:
            row = store.conn.execute('SELECT * FROM house_visit_verdicts WHERE visit_id=?', (visit_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'That verdict was not found.')
            ids = json.loads(row['obligation_ids'])
            league.close_weeks(store)
            for oid in ids:
                try:
                    league.assert_unfrozen(store, store.obligation(oid))
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
            with store.dish_corrections():
                try:
                    for oid in ids:
                        store.undo_dish_correction(oid, 'operator')
                        store.conn.execute("UPDATE learning_labels SET undone_at=? WHERE question_id IN (SELECT id FROM learning_questions WHERE obligation_id=?) AND source='house:verdict' AND undone_at IS NULL", (stamp(), oid))
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from None
                store.conn.executemany('DELETE FROM house_verdicts WHERE obligation_id=?', [(oid,) for oid in ids])
                store.conn.execute('DELETE FROM house_visit_verdicts WHERE visit_id=?', (visit_id,))
                store._event(None, 'house_visit_verdict_undone', 'The operator reversed a visit verdict.', {'visit_id': visit_id, 'obligation_ids': ids})
            return {'ok': True}

    def change(self, oid: int, action: str, body: dict, actor: dict | None, *, _in_visit=False, _at=None) -> dict:
        store, now = self.store, _at or utcnow()
        with store.lock:
            if not _in_visit:
                group = self.visit_for_dish(oid)
                if group and not any(store.obligation(member).get('house_split') for member in group['dish_ids']):
                    visit = self.change_visit(group['id'], action, body, actor)
                    canonical = house_visits.duplicate_map(store).get(oid, oid)
                    result = next(d for d in visit['dishes'] if d['id'] == canonical)
                    return result if canonical == oid else result | {'id': oid, 'duplicate_of': canonical, 'points': 0,
                        'can_name': False, 'can_dispute': False, 'can_settle': False}
                if group and oid not in group['dish_ids']:
                    raise HTTPException(409, 'Review the original dish in this split visit.')
                league.close_weeks(store, now=now)
            item = store.obligation(oid)
            item['due_at'] = item['followup_at']
            try:
                league.assert_unfrozen(store, item)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            week = league.week_bounds(now=parse_stamp(item['due_at'])) if item['due_at'] else None
            beginning = league.start_week(store)
            if week and week['start'] < beginning:
                raise HTTPException(400, f"That week is before the league started ({beginning}).")
            eligible = next((d for d in league.left_out(store, *league.week_times(week)) if d['id'] == oid), None) if week else None
            if not eligible:
                raise HTTPException(404, 'That dish is not in the house league.')
            item['human_named'] = eligible['human_named']
            with nullcontext() if _in_visit else store.conn:
                operator = actor is None
                actor_id = actor['id'] if actor else None
                named = item['resident_id'] is not None and item['confidence'] == 'confirmed' and league.human_named(item)
                disputed = item['dispute_state'] == 'open' or item['lifecycle'] == 'disputed'
                basis = body.get('basis') if action == 'name' else item.get('named_basis')
                teach_identity = basis is None and not item.get('house_split')
                if action == 'name':
                    if disputed:
                        raise HTTPException(409, 'Settle the dispute before naming this dish.')
                    if named and not operator:
                        raise HTTPException(409, 'This dish is already named. The named person can dispute it.')
                    resident = store._resident(body['resident_id'])
                    store._action_locked(oid, 'confirm', resident_id=resident['id'], note=item['reason'], now=now,
                                         teach_identity=teach_identity)
                    store.conn.execute('UPDATE obligations SET named_by=?,named_at=?,named_basis=? WHERE id=?',
                                       (actor_id, stamp(now), basis, oid))
                    store._event(oid, 'house_named', f"Named as {resident['name']} by {actor['name'] if actor else 'the operator'}.",
                                 {'resident_id': resident['id'], 'actor_id': actor_id, 'basis': basis}, at=now)
                elif action == 'dispute':
                    if not named or (not operator and actor_id != item['resident_id']):
                        raise HTTPException(403, 'Only the person named can dispute this dish.')
                    if disputed:
                        raise HTTPException(409, 'That dispute is already open.')
                    store._action_locked(oid, 'dispute', note=body['note'].strip(), now=now)
                    store.conn.execute('UPDATE obligations SET dispute_previous=? WHERE id=?',
                                       (json.dumps({'reason': item['reason']}), oid))
                    store.conn.execute("UPDATE obligations SET dispute_state='open',dispute_by=?,dispute_note=?,dispute_at=?,dispute_settled_by=NULL,dispute_settled_at=NULL WHERE id=?",
                                       (item['resident_id'], body['note'].strip(), stamp(now), oid))
                    store._event(oid, 'house_disputed', "That wasn't me; points paused while the house checks.", {'actor_id': actor_id}, at=now)
                else:
                    if body['decision'] not in ('them', 'not_them'):
                        raise HTTPException(400, 'Choose “them” or “not_them”.')
                    if not disputed:
                        raise HTTPException(409, 'There is no open dispute on this dish.')
                    if not operator and actor_id in (item['dispute_by'] or item['resident_id'], item['named_by']):
                        raise HTTPException(403, 'Another housemate must settle this one: neither the disputer nor the person who named it.')
                    upheld = body['decision'] == 'them'
                    lifecycle = 'resolved' if item['resolved_at'] else 'open'
                    previous = json.loads(item['dispute_previous'] or '{}')
                    store.conn.execute('''UPDATE obligations SET dispute_state=?,dispute_settled_by=?,dispute_settled_at=?,
                        lifecycle=?,review_pending=0,resident_id=?,confidence=?,named_by=?,named_at=?,named_basis=? WHERE id=?''',
                        ('upheld' if upheld else 'overturned', actor_id, stamp(now), lifecycle,
                         item['resident_id'] if upheld else None, 'confirmed' if upheld else 'unknown',
                         item['named_by'] if upheld else None, item['named_at'] if upheld else None, basis if upheld else None, oid))
                    if 'reason' in previous:
                        store.conn.execute('UPDATE obligations SET reason=? WHERE id=?', (previous['reason'], oid))
                    store.conn.execute('UPDATE person_samples SET resident_id=?,hint_resident_id=NULL WHERE obligation_id=?',
                                       (item['resident_id'] if upheld and teach_identity else None, oid))
                    store._refresh_identity_suggestions()
                    store._event(oid, 'house_dispute_settled', 'It was them; points restored.' if upheld else 'Not them; back to unnamed.',
                                 {'actor_id': actor_id, 'decision': body['decision'], 'resident_id': item['resident_id']}, at=now)
                from .learning import capture_action
                if teach_identity:
                    capture_action(store, oid, action, body, actor)
                updated = store.obligation(oid)
                updated['due_at'] = updated['followup_at']
                updated['human_named'] = item['human_named'] or bool(updated['named_at'])
                if league.report_resident_id(updated) is not None:
                    score_input = eligible | {key: updated[key] for key in ('resident_id', 'cleaner_id', 'resolved_at')}
                    updated['graded_points'] = league.graded_points(score_input, league.rules(store), now=now)
                proof = evidence_claims.proof_records(store, [oid]).get(str(oid))
                return self.dish(updated, store.residents(), league.rules(store), actor=actor, closed=False,
                                 evidence=self.evidence_for([oid]), proof=proof, live_proof=proof)

    def join_link(self, resident_id: int) -> dict:
        if not self.config.site_origin:
            raise HTTPException(503, 'Set HOUSE_SITE_ORIGIN before making a sign-in link.')
        token = secrets.token_urlsafe(32)
        expires = stamp(utcnow() + timedelta(days=7))
        with self.join_lock, self.store.lock, self.store.conn:
            resident = self.store._resident(resident_id)
            self.store.conn.execute('DELETE FROM house_join_tokens WHERE resident_id=?', (resident_id,))
            self.store.conn.execute('INSERT INTO house_join_tokens VALUES(?,?,?,NULL)',
                                    (hashlib.sha256(token.encode()).hexdigest(), resident_id, expires))
            self.store._event(None, 'house_join_link_created', f"One-time sign-in link created for {resident['name']}.", {'resident_id': resident_id})
        return {'url': f'{self.config.site_origin}/join#{token}', 'expires_at': expires}

    def house_invite(self) -> dict:
        if not self.config.site_origin:
            raise HTTPException(503, 'Set HOUSE_SITE_ORIGIN before making a house invite.')
        token = 'house-' + secrets.token_urlsafe(32)
        expires = stamp(utcnow() + timedelta(days=30))
        with self.join_lock, self.store.lock, self.store.conn:
            self.store.conn.execute('INSERT OR REPLACE INTO house_invite VALUES(1,?,?)',
                                    (hashlib.sha256(token.encode()).hexdigest(), expires))
            self.store._event(None, 'house_invite_created', 'Shared house sign-up link created.')
        return {'url': f'{self.config.site_origin}/join#{token}', 'expires_at': expires}

    def _check_invite(self, token: str) -> str:
        row = self.store.conn.execute('SELECT * FROM house_invite WHERE id=1').fetchone()
        if (not row or not hmac.compare_digest(row['token_hash'], hashlib.sha256(token.encode()).hexdigest())
                or parse_stamp(row['expires_at']) <= utcnow()):
            raise HTTPException(410, 'This house invite expired or was replaced. Ask Ezzy for a fresh link.')
        return row['expires_at']

    def join_options(self, body: Invite) -> dict:
        # The roster is only available to holders of the private group invite.
        with self.store.lock:
            expires = self._check_invite(body.token)
            residents = [{'id': r['id'], 'name': r['name'], 'has_account': bool(r['auth_user_id'])}
                         for r in self.store.residents() if r['active']]
        return {'residents': residents, 'expires_at': expires}

    def join_house(self, body: HouseJoin) -> dict:
        # A shared invite can only create accounts. Personal reset links retain
        # their separate single-use authority; never pass an existing account to admin.
        with self.join_lock:
            with self.store.lock, self.store.conn:
                self._check_invite(body.token)
                row = self.store.conn.execute('SELECT * FROM residents WHERE id=? AND active=1',
                                              (body.resident_id,)).fetchone()
                if not row:
                    raise HTTPException(400, 'Choose your name from the housemates list.')
                resident = dict(row)
                if resident['auth_user_id']:
                    raise HTTPException(409, 'Your account is already set up. Sign in, or ask Ezzy for a personal reset link.')
                slug = slug_for(self.store, resident)
            auth_id = self.admin.account(resident, slug, body.password)
            with self.store.lock, self.store.conn:
                self.store._resident(resident['id'])
                self.store.conn.execute('UPDATE residents SET auth_user_id=? WHERE id=?', (auth_id, resident['id']))
                # An earlier personal invite must not reset a newly claimed account.
                self.store.conn.execute('DELETE FROM house_join_tokens WHERE resident_id=?', (resident['id'],))
                self.store._event(None, 'house_account_ready', f"House sign-in saved for {resident['name']}.",
                                  {'resident_id': resident['id']})
        return {'login': slug}

    def join(self, body: Join) -> dict:
        # Serialize redemption/revocation in the Jetson's single server process. Network
        # waits never hold Store.lock: camera recording/review must continue during sign-up.
        with self.join_lock:
            with self.store.lock, self.store.conn:
                row = self.store.conn.execute('''SELECT r.*,t.expires_at,t.used_at FROM house_join_tokens t
                    JOIN residents r ON r.id=t.resident_id WHERE t.token_hash=? AND r.active=1''',
                    (hashlib.sha256(body.token.encode()).hexdigest(),)).fetchone()
                if not row or row['used_at'] or parse_stamp(row['expires_at']) <= utcnow():
                    raise HTTPException(400, 'This sign-in link expired or was already used. Ask for a new one.')
                resident = dict(row)
                slug = slug_for(self.store, resident)
            auth_id = self.admin.account(resident, slug, body.password)
            with self.store.lock, self.store.conn:
                self.store._resident(resident['id'])  # Archiving during sign-up must not grant access.
                self.store.conn.execute('UPDATE residents SET auth_user_id=? WHERE id=?', (auth_id, resident['id']))
                self.store.conn.execute('UPDATE house_join_tokens SET used_at=? WHERE token_hash=?',
                                        (stamp(), hashlib.sha256(body.token.encode()).hexdigest()))
                self.store._event(None, 'house_account_ready', f"House sign-in saved for {resident['name']}.", {'resident_id': resident['id']})
        return {'login': slug}

    def proof_frame_url(self, observation, actor):
        oid, key, at = (observation[k] for k in ('dish_id', 'panel', 'at'))
        if actor is None:
            return evidence_claims.operator_proof_url(observation)
        if not self.config.public_origin:
            return None
        exp = int(utcnow().timestamp()) + 1800
        message = f'proof:{oid}:{key}:{at}:{exp}'
        sig = hmac.new(self.media_key, message.encode(), hashlib.sha256).hexdigest()
        return f'{self.config.public_origin}/house/proof-media/{oid}/{key}?at={quote(at, safe="")}&exp={exp}&sig={sig}'

    def proof_membership(self, oid, week):
        """Use the same deadline-week membership as the resident case list."""
        store = self.store
        frozen = store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (week['start'],)).fetchone()
        if frozen:
            snapshot = json.loads(frozen[0])
            items = [d for d in snapshot['dishes'] if d['id'] == oid]
            visits = snapshot.get('visit_groups', [])
        else:
            visits = league.week_catalog(store, week)
            items = league.left_out(store, *league.week_times(week), visits=visits, ids=[oid])
        group = next((v for v in visits if oid in v['dish_ids']), None)
        return (items[0] if items else None), (group['id'] if group else f'dish-{oid}'), snapshot if frozen else None

    def proof_visible(self, oid, week, actor):
        item, visit_id, _ = self.proof_membership(oid, week)
        if not item:
            return None
        if item['resident_id'] == actor['id'] and league.human_named(item):
            return item
        hidden = self.store.conn.execute(
            'SELECT 1 FROM house_hidden_visits WHERE resident_id=? AND visit_id IN (?,?)',
            (actor['id'], visit_id, f'dish-{oid}')).fetchone()
        return None if hidden else item

    def recent_proof(self, actor, current, beginning):
        now = utcnow()
        store = self.store
        for row in store.conn.execute(
            """SELECT p.obligation_id,p.created_at,p.data,o.due_at FROM proofs p
               JOIN obligations o ON o.id=p.obligation_id
               WHERE p.status='ready' AND json_type(p.data,'$.review.passed')='true'
               AND julianday(p.created_at)>julianday(?) AND o.due_at IS NOT NULL
               ORDER BY p.created_at DESC,p.obligation_id DESC""",
            (stamp(now - evidence_claims.PROOF_KEEP),),
        ):
            week = league.week_bounds(now=parse_stamp(row['due_at']))
            if not beginning <= week['start'] < current:
                continue
            data = json.loads(row['data'])
            if not _reviewed_use(store, row['obligation_id'], data, row['due_at']):
                continue
            oid = row['obligation_id']
            if (item := self.proof_visible(oid, week, actor)) and all(
                evidence_claims.proof_path(store.root, oid, key) for key in ('before', 'using1', 'using2', 'late')
            ):
                return {'id': oid, 'title': self.store.dish_description(item['dishes']),
                        'location': item['location'], 'start': week['start']}
        return None

    def proof_frame(self, oid, key, at, *, exp=None, sig=None):
        now = utcnow()
        if sig is not None:
            expected = hmac.new(self.media_key, f'proof:{oid}:{key}:{at}:{exp}'.encode(), hashlib.sha256).hexdigest()
            if not int(now.timestamp()) < exp <= int(now.timestamp()) + 1800 or not hmac.compare_digest(expected, sig):
                raise HTTPException(403, 'Refresh the week to see this picture.')
        store = self.store
        with store.lock:
            proof = evidence_claims.proof_records(store, [oid]).get(str(oid))
            if (not evidence_claims.proof_retained(proof, now)
                    or not any(c.get('panel') == key and c['at'] == at for c in evidence_claims.proof_claims(oid, proof))):
                raise HTTPException(404, 'This proof frame is no longer kept.')
            if sig is not None:
                item = store.obligation(oid)
                if not item or not item['due_at']:
                    raise HTTPException(404, 'This frame is no longer in the house league.')
                week = league.week_bounds(now=parse_stamp(item['due_at']))
                league.close_weeks(store, now=now)
                if week['start'] < league.start_week(store):
                    raise HTTPException(404, 'This frame is no longer in the house league.')
                member, _, snapshot = self.proof_membership(oid, week)
                if member is None:
                    raise HTTPException(404, 'This frame is no longer in the house league.')
                if snapshot is not None and snapshot.get('proof_claim_records', {}).get(str(oid)) != proof:
                    review = store.conn.execute('SELECT data FROM proofs WHERE obligation_id=?', (oid,)).fetchone()
                    if not review or not _reviewed_use(store, oid, json.loads(review[0]), item['due_at']):
                        raise HTTPException(404, 'This frame is no longer in the house league.')
        path = evidence_claims.proof_path(store.root, oid, key)
        if path is None:
            raise HTTPException(404, 'This proof frame is no longer kept.')
        return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, no-store'})

    def resident_proof(self, oid: int, actor: dict, *, pair: bool) -> bytes:
        store, now = self.store, utcnow()
        unavailable = HTTPException(404, 'Verified proof is no longer available.')
        with store.lock:
            row = store.conn.execute(
                """SELECT p.data,p.created_at,o.due_at,o.dishes,o.location FROM proofs p
                   JOIN obligations o ON o.id=p.obligation_id
                   WHERE p.obligation_id=? AND p.status='ready' AND json_type(p.data,'$.review.passed')='true'""",
                (oid,)).fetchone()
            if not row or not row['due_at'] or not evidence_claims.proof_retained(dict(row) | {'status': 'ready'}, now):
                raise unavailable
            data = json.loads(row['data'])
            if not _reviewed_use(store, oid, data, row['due_at']):
                raise unavailable
            week = league.week_bounds(now=parse_stamp(row['due_at']))
            league.close_weeks(store, now=now)
            if week['start'] < league.start_week(store):
                raise unavailable
            item = self.proof_visible(oid, week, actor)
            if not item:
                raise unavailable
            owner = store.conn.execute('SELECT name FROM residents WHERE id=?', (league.report_resident_id(item),)).fetchone()
        frames = []
        try:
            for key in ('before', 'using1', 'using2', 'late'):
                path = evidence_claims.proof_path(store.root, oid, key)
                if path is None:
                    raise unavailable
                info = path.stat()
                if not pair or key in ('using1', 'late'):
                    frames.append((key, path, info.st_mtime_ns, info.st_size))
            title = collage.dish_name(json.loads(row['dishes']), data.get('checks', {}).get('looks_like'))
            if owner:
                data['resident_name'] = owner['name']
            else:
                data.pop('resident_name', None)
            return _resident_jpeg(json.dumps(data, sort_keys=True), title, row['location'], tuple(frames), pair)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            raise unavailable from None

    def media_file(self, evidence_id: str, exp: int, sig: str, *, thumbnail: bool = False):
        now = utcnow()
        expected = hmac.new(self.media_key, f'{evidence_id}:{exp}'.encode(), hashlib.sha256).hexdigest()
        if exp <= int(now.timestamp()) or exp > int(now.timestamp()) + 1800 or not hmac.compare_digest(expected, sig):
            raise HTTPException(403, 'That photo link expired or is invalid. Refresh the week to see it again.')
        store = self.store
        with store.lock:
            evidence = store.evidence(evidence_id)
            if not evidence or evidence['kind'] not in ('snapshot', 'filmstrip') or not evidence['obligation_id']:
                raise HTTPException(404, 'Photo not found.')
            # All local SQL writes (including worker/operator changes and week close)
            # invalidate this bounded predicate cache. data_version covers another connection.
            league.close_weeks(store)
            revision = (store.conn.total_changes, store.conn.execute('PRAGMA data_version').fetchone()[0])
            if revision != self.media_revision:
                self.media_visibility.clear()
                self.media_revision = revision
            if evidence_id not in self.media_visibility:
                groups = house_visits.catalog(store, [evidence['obligation_id']])
                group = next((g for g in groups if g['filmstrip'] and g['filmstrip']['id'] == evidence_id), None)
                # A superseded strip must not regain visibility from its legacy capture.
                group = group or house_visits.metadata(evidence)
                ids = group['dish_ids'] if group else [evidence['obligation_id']]
                visible = False
                for oid in ids:
                    item = store.obligation(oid)
                    if not item['followup_at']:
                        continue
                    week = league.week_bounds(now=parse_stamp(item['followup_at']))
                    if week['start'] < league.start_week(store):
                        continue
                    frozen = store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?', (week['start'],)).fetchone()
                    if frozen:
                        snapshot = json.loads(frozen[0])
                        visible = any(d['id'] == oid for d in snapshot['dishes']) and any(e['id'] == evidence_id for e in snapshot['evidence'])
                    else:
                        visible = bool(league.left_out(store, *league.week_times(week), ids=[oid]))
                    if visible:
                        break
                self.media_visibility[evidence_id] = visible
                if len(self.media_visibility) > 2048:
                    self.media_visibility.popitem(last=False)
            visible = self.media_visibility[evidence_id]
            if not visible:
                raise HTTPException(404, 'Photo not found in the house league.')
            if evidence['expired'] or parse_stamp(evidence['expires_at']) <= now:
                raise HTTPException(404, 'This photo is no longer kept.')
        path = self.media.safe_path(evidence['filename'])
        if not path.is_file():
            raise HTTPException(404, 'This photo is no longer kept.')
        if thumbnail and evidence['kind'] == 'snapshot':
            # Full-resolution arrival panels remain readable; only later-photo
            # previews shrink. Tapping the preview still opens the original.
            try:
                return Response(self.thumbnails.image(path), media_type='image/jpeg',
                                headers={'Cache-Control': 'private, no-store'})
            except (OSError, ValueError):
                pass  # A disposable preview failure must not hide retained evidence.
        return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, no-store'})


def install(app: FastAPI, authenticated, *, config: HouseConfig) -> House:
    house = House(app.state.store, app.state.media, config)
    app.state.house = house
    app.add_middleware(HouseBoundary, site_origin=house.config.site_origin, tunnel_port=app.state.house_tunnel_port)
    router = APIRouter(prefix='/house', route_class=HouseRoute)

    def identity(resident):
        return {'resident': {'id': resident['id'], 'name': resident['name']}, 'house': 'Highest House'}

    @router.get('/api/me')
    def me(resident=Depends(house.resident)):
        return identity(resident)

    @router.get('/api/week')
    def week(start: str | None = None, include_guess: bool = True, compact: bool = False,
             resident=Depends(house.resident)):
        with house.week_budget.admit(f"user:{resident['id']}"):
            # The house projection already contains JSON primitives. Avoid
            # walking/copying this entire nested graph in jsonable_encoder too.
            result = house.week(start, resident, include_guess=include_guess, dimensions=not compact)
            if not result["week"]["closed"] and result["week"]["start"] == league.week_bounds()["start"]:
                result["coverage"] = coverage(house.store)
            if compact:
                result['me'] = identity(resident)
                result.pop('dishes')
                for visit in result['visits']:
                    visit.pop('claims')
            return JSONResponse(result)

    @router.get('/api/dishes/{oid}/proof.jpg')
    def proof_jpeg(oid: int, view: Literal['pair', 'collage'] = 'pair', resident=Depends(house.resident)):
        with house.media_budget.admit(f"proof:{resident['id']}"):
            jpeg = house.resident_proof(oid, resident, pair=view == 'pair')
        return Response(jpeg, media_type='image/jpeg', headers={
            'Content-Disposition': f'inline; filename="dish-{oid}-proof.jpg"',
            'X-Content-Type-Options': 'nosniff',
        })

    @router.get('/api/visits/{visit_id}/guess')
    def visit_guess(visit_id: str, start: str | None = None, resident=Depends(house.resident)):
        with house.week_budget.admit(f"user:{resident['id']}"):
            visit = next((v for v in house.week(start, resident)['visits'] if v['id'] == visit_id), None)
            if visit is None:
                raise HTTPException(404, 'That visit is no longer available.')
            return {'guess': visit['guess']}

    @router.get('/api/dishes/{oid}/sightings.jpg')
    def sightings_photo(oid: int, view: Literal['sightings', 'activity', 'sequence'] = 'sightings', resident=Depends(house.resident)):
        missing = HTTPException(404, 'These sightings are no longer available.')
        with house.media_budget.admit(f"cleanup:{resident['id']}"):
            try:
                with house.store.lock:
                    item = next((r for r in house_cleanup.items(house.store, utcnow()) if r['id'] == oid), None)
                    if not item or not item.get('sightings'):
                        raise missing
                    frames = []
                    for photo in item['sightings']:
                        evidence = house.store.evidence(photo['id'])
                        path = house.media.safe_path(evidence['filename'])
                        stat = path.stat()
                        frames.append((path, stat.st_mtime_ns, stat.st_size, photo['at'], tuple(photo['box'])))
                if view == 'sightings':
                    jpeg = _sightings_jpeg(item['location'], tuple(frames), item.get('resident_name'))
                else:
                    receipt = house_cleanup.activity_receipt(house.store.root, oid, item['sightings'])
                    if not receipt:
                        raise missing
                    folder = house.store.root/'activity-reviews'/str(oid)
                    panels = []
                    def panel(jpeg, label, at, box, person=None, *, expected=False):
                        clock = at.astimezone(collage.timezone()).strftime('%a, %b %-d · %-I:%M:%S %p')
                        context = [box]
                        if person:
                            x, y, w, h = person
                            # Include the cook's head and the working dish without filling the panel with legs.
                            context.append([x, y, w, min(h, w * 1.4)])
                        return {'jpeg': jpeg, 'label': label, 'time': clock, 'boxes': [box], 'expected': expected,
                                'region': evidence_image.region(context, jpeg)}
                    earlier = receipt.get('earlier')
                    if view == 'sequence' and earlier:
                        original = house.store.evidence(earlier['id'])
                        if (original and original['obligation_id'] == oid and not original['expired']
                                and parse_stamp(original['expires_at']) > utcnow()):
                            pic = house.media.safe_path(original['filename']).read_bytes()
                            panels.append(panel(pic, 'Before handling', parse_stamp(earlier['at']), earlier['box'], expected=True))
                    for n, frame in enumerate(receipt['frames'], 1):
                        if n == 2 and view == 'activity':
                            break
                        photo = (folder/f'activity{n}.jpg').read_bytes()
                        panels.append(panel(photo, 'Earlier handling' if n == 1 else 'Handling detail',
                            datetime.fromtimestamp(frame['at'], collage.timezone()), frame['box'],
                            frame['person_box'] if n == 1 else None))
                    if view == 'sequence' and len(panels) == 2:
                        panels.append(panel(frames[0][0].read_bytes(), 'First unattended sighting',
                                            parse_stamp(frames[0][3]), frames[0][4]))
                    late = parse_stamp(frames[1][3])
                    minutes = int((late.timestamp() - receipt['frames'][0]['at']) // 60)
                    hours, minutes = divmod(minutes, 60)
                    elapsed = f'{hours}h {minutes}m later' if hours else f'{minutes}m later'
                    panels.append(panel(frames[1][0].read_bytes(), elapsed, late, frames[1][4]))
                    subtitle = 'Possible match · Washing unconfirmed'
                    if item.get('resident_name'):
                        subtitle = f"Household attribution: {item['resident_name']} · {subtitle}"
                    jpeg = evidence_image.render(collage.place(item['location']), subtitle, panels)
            except (OSError, ValueError):
                raise missing from None
        return Response(jpeg, media_type='image/jpeg', headers={'Cache-Control': 'private, no-store'})

    @router.get('/api/dishes/{oid}/cleanup-photos/{eid}')
    def cleanup_photo(oid: int, eid: str, resident=Depends(house.resident)):
        missing = HTTPException(404, 'This cleanup photo is no longer available.')
        with house.media_budget.admit(f"cleanup:{resident['id']}"), house.store.lock:
            rows = house_cleanup.items(house.store, utcnow())
            if not any(row['id'] == oid and row.get('evidence_id') == eid for row in rows):
                raise missing
            evidence = house.store.evidence(eid)
            if not evidence or evidence['obligation_id'] != oid or evidence['kind'] != 'snapshot':
                raise missing
            try:
                path = house.media.safe_path(evidence['filename'])
            except ValueError:
                raise missing from None
            if not path.is_file():
                raise missing
        return FileResponse(path, media_type='image/jpeg', headers={'Cache-Control': 'private, no-store'})

    @router.post('/api/dishes/{oid}/washed')
    def washed(oid: int, body: Write, resident=Depends(house.resident)):
        return house_cleanup.report(house.store, oid, resident['id'])

    @router.post('/api/dishes/{oid}/verdict')
    def dish_verdict(oid: int, body: Verdict, resident=Depends(house.resident)):
        if body.verdict == 'not_dish' and body.of_visit_id is None:
            return house_cleanup.not_dish(house.store, oid, resident['id'])
        if body.verdict != 'cant_tell' or body.of_visit_id is not None:
            raise HTTPException(400, 'Only an individual skip is available here.')
        with house.store.lock:
            parent = house.visit_for_dish(oid)
            if not parent or oid not in parent['dish_ids']:
                raise HTTPException(404, 'This dish is not part of a split visit.')
            _, _, current = house.review_visit(parent['id'], resident)
            if not current['split'] or not any(d['id'] == oid and d['can_name'] for d in current['dishes']):
                raise HTTPException(409, 'This item is no longer open for individual review.')
            with house.store.conn:
                house.store.conn.execute('INSERT OR IGNORE INTO house_hidden_visits VALUES(?,?)',
                                         (resident['id'], f'dish-{oid}'))
            return {'hidden': True}

    @router.post('/api/visits/{visit_id}/split')
    def split_visit(visit_id: str, body: Split, resident=Depends(house.resident)):
        return house.split_visit(visit_id, body.items, resident)

    @router.post('/api/dishes/{oid}/name')
    def name(oid: int, body: Name, resident=Depends(house.resident)):
        return house.change(oid, 'name', body.model_dump(), resident)

    @router.post('/api/dishes/{oid}/dispute')
    def dispute(oid: int, body: Dispute, resident=Depends(house.resident)):
        return house.change(oid, 'dispute', body.model_dump(), resident)

    @router.post('/api/dishes/{oid}/settle')
    def settle(oid: int, body: Settle, resident=Depends(house.resident)):
        return house.change(oid, 'settle', body.model_dump(), resident)

    @router.post('/api/visits/{visit_id}/name')
    def name_visit(visit_id: str, body: Name, resident=Depends(house.resident)):
        return house.change_visit(visit_id, 'name', body.model_dump(), resident)

    @router.post('/api/visits/{visit_id}/dispute')
    def dispute_visit(visit_id: str, body: Dispute, resident=Depends(house.resident)):
        return house.change_visit(visit_id, 'dispute', body.model_dump(), resident)

    @router.post('/api/visits/{visit_id}/settle')
    def settle_visit(visit_id: str, body: Settle, resident=Depends(house.resident)):
        return house.change_visit(visit_id, 'settle', body.model_dump(), resident)

    @router.post('/api/visits/{visit_id}/verdict')
    def verdict_visit(visit_id: str, body: Verdict, resident=Depends(house.resident)):
        return house.verdict(visit_id, body, resident)

    @router.post('/api/join')
    def join(body: Join, request: Request):
        if app.state.config.demo or app.state.config.snapshot:
            raise HTTPException(403, 'House accounts are unavailable in demo and snapshot mode.')
        house.join_limiter.check('join:' + client_identity(request), count=5, seconds=900)
        return house.join(body)

    @router.post('/api/join-options')
    def join_options(body: Invite, request: Request):
        if app.state.config.demo or app.state.config.snapshot:
            raise HTTPException(403, 'House accounts are unavailable in demo and snapshot mode.')
        house.join_limiter.check('invite:' + client_identity(request), count=60)
        return house.join_options(body)

    @router.post('/api/join-house')
    def join_house(body: HouseJoin, request: Request):
        if app.state.config.demo or app.state.config.snapshot:
            raise HTTPException(403, 'House accounts are unavailable in demo and snapshot mode.')
        # Housemates share a public IP. Allow a full household to join together.
        house.join_limiter.check('house-join:' + client_identity(request), count=60, seconds=900)
        return house.join_house(body)

    @router.get('/media/{evidence_id}')
    def media(evidence_id: str, exp: int, sig: str, request: Request,
              w: int | None = Query(default=None, ge=640, le=640)):
        with house.media_budget.admit('ip:' + client_identity(request)):
            return house.media_file(evidence_id, exp, sig, thumbnail=w is not None)

    @router.get('/proof-media/{oid}/{key}')
    def proof_frame(oid: int, key: str, at: str, exp: int, sig: str, request: Request):
        with house.media_budget.admit('ip:' + client_identity(request)):
            return house.proof_frame(oid, key, at, exp=exp, sig=sig)

    from .house_footage import install as install_footage
    from .house_investigations import install as install_investigations
    from .house_presence import install as install_presence
    install_footage(router, house)
    install_investigations(router, house)
    install_presence(router, house)
    app.include_router(router)
    operator = APIRouter(prefix='/api/league', dependencies=[Depends(authenticated)])

    @operator.get('/week')
    def operator_week(start: str | None = None):
        return house.week(start, None)

    @operator.get('/proof-media/{oid}/{key}')
    def operator_proof_frame(oid: int, key: str, at: str):
        return house.proof_frame(oid, key, at)

    @operator.get('/share')
    def share_week(start: str | None = None):
        from .week_image import render
        with house.store.lock:
            data = league.result(house.store, start)
            if data['week']['closed']:
                # History's duty banner answers who is on duty now. A shared closed result
                # must instead retain the duty assignment made by that week's close.
                snapshot = house.store.conn.execute('SELECT snapshot FROM league_weeks WHERE start=?',
                                                     (data['week']['start'],)).fetchone()
                data['on_duty'] = json.loads(snapshot[0])['on_duty']
        return Response(render(data, demo=app.state.config.demo or app.state.config.snapshot),
                        media_type='image/jpeg', headers={
                            'Content-Disposition': f'attachment; filename="highest-house-{data["week"]["start"]}.jpg"',
                            'Cache-Control': 'no-store'})

    @operator.patch('/rules')
    def configure(body: Rules):
        return league.configure(house.store, body.model_dump())

    @operator.get('/config')
    def league_config():
        with house.store.lock:
            league.close_weeks(house.store)
            return {'rules': league.rules(house.store), 'on_duty': league.duty(house.store),
                    'start_week': league.start_week(house.store)}

    @operator.post('/duty')
    def override(body: Override):
        return {'on_duty': league.override(house.store, body.resident_id)}

    @operator.post('/dishes/{oid}/name')
    def operator_name(oid: int, body: Name):
        return house.change(oid, 'name', body.model_dump(), None)

    @operator.post('/dishes/{oid}/settle')
    def operator_settle(oid: int, body: Settle):
        return house.change(oid, 'settle', body.model_dump(), None)

    @operator.post('/visits/{visit_id}/name')
    def operator_name_visit(visit_id: str, body: Name):
        return house.change_visit(visit_id, 'name', body.model_dump(), None)

    @operator.post('/visits/{visit_id}/settle')
    def operator_settle_visit(visit_id: str, body: Settle):
        return house.change_visit(visit_id, 'settle', body.model_dump(), None)

    @operator.post('/visits/{visit_id}/verdict')
    def operator_verdict_visit(visit_id: str, body: Verdict):
        return house.verdict(visit_id, body, None)

    @operator.post('/visits/{visit_id}/undo-verdict')
    def undo_verdict(visit_id: str):
        return house.undo_verdict(visit_id)

    @operator.get('/accounts')
    def accounts():
        return [{'resident_id': r['id'], 'has_account': bool(r['auth_user_id'])} for r in house.store.residents() if r['active']]

    @operator.post('/residents/{resident_id}/join-link')
    def join_link(resident_id: int):
        return house.join_link(resident_id)

    @operator.post('/house-invite')
    def house_invite():
        return house.house_invite()

    app.include_router(operator)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request, exc):
        if request.url.path.startswith('/house/'):
            return JSONResponse({'detail': 'Check the request fields. Passwords need at least 8 characters; notes allow up to 1,000.'}, status_code=400)
        from fastapi.exception_handlers import request_validation_exception_handler
        return await request_validation_exception_handler(request, exc)

    from .learning_api import install as install_learning
    install_learning(app, house, authenticated)
    return house
