// Real Chrome via CDP; all traffic is restricted to the three loopback origins.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash, createPrivateKey, generateKeyPairSync, sign } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const cfg = JSON.parse(await fs.readFile(process.argv[2], 'utf8'));
const mode = process.argv[3];
const { chromium } = await import(pathToFileURL(path.join(cfg.playwright, 'index.mjs')));
const allowed = new Set([cfg.site, cfg.auth, cfg.api, cfg.privateApi]);
const profile = path.join(cfg.run, `chrome-${mode}`);
await fs.mkdir(profile);
const chrome = spawn(process.env.HOUSE_E2E_CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [
  `--ignore-certificate-errors-spki-list=${cfg.tlsSpki}`,
  '--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--no-first-run',
  '--disable-background-networking', '--disable-component-update', '--disable-sync', '--metrics-recording-only',
  '--disable-default-apps', '--no-default-browser-check', 'about:blank',
], { stdio: ['ignore', 'ignore', 'pipe'] });
let chromeLog = '';
chrome.stderr.on('data', data => { chromeLog += data; });
let browser;
const events = [];
const pages = [];
const blocked = [];
const errors = [];
const checks = [];
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const ui = { join: 'Set password & come in', nameStrip: '\\d+ (dish needs|dishes need) a name|\\d+ hard-to-see dish(es)? to check',
  signOut: 'Sign Out', signIn: 'Sign in', dispute: 'That wasn’t me',
  disputeSubmit: 'Submit dispute|Send dispute|Dispute', settle: 'Settle|Review dispute',
  them: 'Them|It was them|Confirm Theo', notThem: 'Not them|Not Theo',
  ...cfg.ui };
const rx = key => new RegExp(`^(?:${ui[key]})$`, 'i');

async function screenshot(page, name) {
  const filename = `${String(events.length + 1).padStart(2, '0')}-${name}.png`;
  await page.evaluate(async () => {
    window.scrollTo({top: 0, behavior: 'instant'});
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    await Promise.all(document.getAnimations().filter(a => a.effect?.getTiming().iterations === 1)
      .map(a => a.finished.catch(() => {})));
  });
  await page.screenshot({ path: path.join(cfg.run, filename) });
  const full = filename.replace('.png', '-full.png');
  await page.screenshot({ path: path.join(cfg.run, full), fullPage: true });
  events.push({ step: name, screenshot: filename, full_page: full });
  console.log(`PASS ${name}`);
  await fs.writeFile(path.join(cfg.run, `${mode}-steps.json`), JSON.stringify(events, null, 2));
}

async function newPage() {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 1,
    isMobile: true, hasTouch: true, serviceWorkers: 'block' });
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (allowed.has(url.origin)) return route.continue();
    blocked.push(route.request().url());
    return route.abort('blockedbyclient');
  });
  const page = await context.newPage();
  pages.push(page);
  page.on('pageerror', error => errors.push(String(error)));
  page.on('response', response => {
    const route = new URL(response.url());
    if (route.pathname.startsWith('/house/media/') || route.pathname.startsWith('/house/proof-media/')) {
      checks.push({ check: 'browser evidence request', path: route.pathname, status: response.status() });
    }
  });
  page.setDefaultTimeout(12000);
  return page;
}

async function request(url, { token, body, method = 'GET', operator = false, headers = {} } = {}) {
  const target = new URL(url, String(url).startsWith('/api/') && operator ? cfg.privateApi : cfg.api);
  assert(allowed.has(target.origin), `Refusing external URL: ${target}`);
  const response = await fetch(target, { method, headers: {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(operator ? { Cookie: cfg.operatorCookie, 'X-CSRF-Token': cfg.csrf } : {}),
    ...(body ? { 'Content-Type': 'application/json' } : {}), ...headers,
  }, body: body ? JSON.stringify(body) : undefined, redirect: 'error' });
  const text = await response.text();
  let data;
  try { data = JSON.parse(text); } catch { data = text; }
  checks.push({ method, path: target.pathname, status: response.status });
  return { status: response.status, data, headers: response.headers };
}

async function ok(url, options) {
  const result = await request(url, options);
  assert(result.status >= 200 && result.status < 300, `${url}: HTTP ${result.status}: ${JSON.stringify(result.data)}`);
  return result.data;
}

async function refused(url, options, statuses = [401, 403], label = 'refused') {
  const result = await request(url, options);
  assert(statuses.includes(result.status), `${url} should refuse (${statuses}), got ${result.status}: ${JSON.stringify(result.data)}`);
  checks.push({ check: label, path: new URL(url, cfg.api).pathname, status: result.status, expected_statuses: statuses });
}

async function showStandings(actor, theo, wren, pick, label, duty = /Ezzy/) {
  await actor.page.goto(cfg.site + '/league');
  await actor.page.getByRole('heading', { name: 'League', exact: true }).waitFor();
  for (const [name, expected] of [['Theo', theo], ['Wren', wren]]) {
    // Every housemate is listed, so a zero score renders as 0 rather than a missing row.
    const row = actor.page.locator('.rankings li').filter({ has: actor.page.locator('.rank-name > span:first-child', { hasText: new RegExp(`^${name}$`) }) });
    assert.equal(await row.locator('.points-value').innerText(), String(expected || 0), `${name} rendered points`);
  }
  const source = await week(actor);
  const line = await actor.page.locator('.next-week .row-text').innerText();
  // The line is worded on the site, but its numbers and name must be the API's.
  if (pick) assert.equal(line, `Theo\nOn track for next week · ${source.pick.points} pts, ${source.pick.lead} ahead`);
  else {
    assert(!/Theo|Wren/.test(line) && /next week|tie|close/i.test(line), `no pick named: ${line}`);
    assert(source.pick.points === 0 || line.includes(String(source.pick.points)), `the line must state the API's top score: ${line}`);
  }
  assert.equal(source.pick.points, Math.max(theo, wren));
  assert.equal(source.pick.lead, Math.abs(theo - wren));
  assert.equal(source.pick.state === 'pick', Boolean(pick));
  assert(!/Theo|Wren/.test(source.pick.reason), 'pick reason must not repeat a name');
  assert.match(await actor.page.locator('.league-duty .duty-now .row-text').innerText(), duty);
  await screenshot(actor.page, label);
}

async function session(page) {
  await page.waitForFunction(() => Object.values(localStorage).some(value => {
    try { return !!JSON.parse(value)?.access_token; } catch { return false; }
  }));
  return page.evaluate(() => Object.values(localStorage).map(value => {
    try { return JSON.parse(value); } catch { return null; }
  }).find(value => value?.access_token));
}

async function foundation() {
  const page = await newPage();
  await page.goto(cfg.site + '/__e2e__/auth.html');
  await page.getByLabel('Email', { exact: true }).fill('probe@house-e2e.invalid');
  await page.getByLabel('Password', { exact: true }).fill('probe-password');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await page.waitForFunction(() => document.querySelector('#result').textContent.includes('access_token'));
  const signedIn = await session(page);
  assert.equal(signedIn.user.email, 'probe@house-e2e.invalid');
  await screenshot(page, 'sdk-signed-in');
  await page.getByRole('button', { name: 'Get user', exact: true }).click();
  await page.waitForFunction(() => {
    const r = JSON.parse(document.querySelector('#result').textContent);
    return r.data?.user && !r.data.session;
  });
  await screenshot(page, 'sdk-get-user');
  await page.getByRole('button', { name: 'Refresh', exact: true }).click();
  await page.waitForFunction(old => {
    const r = JSON.parse(document.querySelector('#result').textContent);
    return r.data?.session?.refresh_token && r.data.session.refresh_token !== old;
  }, signedIn.refresh_token);
  const refreshed = await session(page);
  await screenshot(page, 'sdk-refreshed');
  await page.getByRole('button', { name: 'Sign out', exact: true }).click();
  await page.waitForFunction(async () => !(await window.authClient.auth.getSession()).data.session);
  await screenshot(page, 'sdk-signed-out');
  await refused(cfg.auth + '/auth/v1/user', { token: refreshed.access_token });
  await page.getByLabel('Password', { exact: true }).fill('wrong-password');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await page.waitForFunction(() => JSON.parse(document.querySelector('#result').textContent).error);
  assert.equal((await page.evaluate(() => window.authClient.auth.getSession())).data.session, null);
  await screenshot(page, 'sdk-wrong-password-refused');
}

async function operatorJoin(name) {
  const residentId = cfg.fixture.residents[name];
  const result = await ok(`/api/league/residents/${residentId}/join-link`, { method: 'POST', operator: true });
  const token = new URL(result.url).hash.slice(1);
  assert.equal(typeof token, 'string', `Operator join response has no token: ${JSON.stringify(result)}`);
  return token;
}

let sharedInvite;
async function join(name, email = `${name}@highest-house.ezzyrappeport.com`) {
  const page = await newPage();
  const shared = name !== 'milo';
  if (shared && !sharedInvite) sharedInvite = new URL((await ok('/api/league/house-invite', { method: 'POST', operator: true })).url).hash.slice(1);
  const token = shared ? sharedInvite : await operatorJoin(name);
  await page.goto(cfg.site + '/join#' + token);
  if (shared) {
    const names = page.getByLabel('Your name', { exact: true });
    await names.selectOption(String(cfg.fixture.residents[name]));
    if (name === 'theo') {
      assert(await names.locator(`option[value="${cfg.fixture.residents.wren}"]`).isDisabled());
      await refused('/house/api/join-house', { method: 'POST', body: {
        token, resident_id: cfg.fixture.residents.wren, password: 'must-not-reset-password',
      } }, [409], 'shared invite cannot reset Wren');
    }
  }
  await screenshot(page, `join-${name}-opened`);
  const passwords = page.locator('input[type=password]');
  await passwords.first().waitFor();
  for (let i = 0; i < await passwords.count(); i++) await passwords.nth(i).fill('house-e2e-password');
  await page.getByRole('button', { name: rx('join') }).click();
  const auth = await session(page);
  assert.equal(auth.user.email, email);
  // Let the site's initial authenticated request finish before this independent
  // probe: a concurrent cold JWKS fetch deliberately returns a fast 503.
  await page.locator('#main h1', { hasText: 'Dishes' }).waitFor();
  const me = await ok('/house/api/me', { token: auth.access_token });
  assert.equal(Number(me.resident?.id ?? me.resident_id ?? me.id), cfg.fixture.residents[name]);
  await screenshot(page, `join-${name}-signed-in`);
  if (shared) assert.equal(new URL(page.url()).hash, '', 'invite cleared after successful signup');
  return { page, token: auth.access_token, name };
}

/** Me is the header button on phones; pushed screens show Back there, so return to Dishes first. */
async function openMe(page) {
  if (!await page.locator('a.navbar-me').count())
    await page.getByRole('link', { name: /^Dishes(, \d+ waiting)?$/ }).click();
  await page.locator('a.navbar-me').click();
  await page.locator('.mine-page').waitFor();
}

/** Naming opens from its row on Dishes, the way a resident reaches it. */
async function openNaming(page) {
  await page.getByRole('link', { name: /^Dishes(, \d+ waiting)?$/ }).click();
  await page.getByRole('link', { name: rx('nameStrip') }).click();
  await page.locator('#main h1').waitFor();
}

async function week(actor, start) {
  return ok('/house/api/week' + (start ? '?start=' + start : ''), { token: actor.token });
}

async function workerSightingsJourney() {
  const item = cfg.workerOutput.sightings;
  const route = `/house/api/dishes/${item.id}/sightings.jpg`;
  await refused(route, undefined, [401], 'signed-out resident');
  const actor = await join('milo', 'milo-phone-acceptance@highest-house.ezzyrappeport.com');
  const page = actor.page;
  const home = await week(actor);
  const row = home.cleanup_items.find(entry => entry.id === item.id);
  assert.deepEqual(row?.sightings.map(s => s.at), item.frames.map(s => s.at));
  // Dishes opens on the list of dishes left out; each row pushes to the dish with its proof.
  await page.locator('#main h1', { hasText: 'Dishes' }).waitFor();
  const listed = page.locator(`.dish-row[data-dish-id="${item.id}"]`);
  await listed.waitFor();
  const card = page.locator(`.dish-page[data-dish-id="${item.id}"]`);
  const openDish = async () => { if (!await card.count()) await listed.click(); await card.waitFor(); };
  const shareStub = (supported) => page.evaluate((supported) => {
    delete document.documentElement.dataset.shareReceipt;
    Object.defineProperty(navigator, 'canShare', {configurable: true, value: ({files}) => supported && files?.length === 1 && files[0].type === 'image/jpeg'});
    Object.defineProperty(navigator, 'share', {configurable: true, value: async ({files}) => {
      const [file] = files;
      const gesture = navigator.userActivation.isActive;
      const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
      document.documentElement.dataset.shareReceipt = JSON.stringify({
        name: file.name, gesture, sha256: Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join(''),
      });
    }});
  }, supported);
  const shared = async (trigger) => {
    await trigger.click();
    await page.waitForFunction(() => document.documentElement.dataset.shareReceipt);
    return page.evaluate(() => JSON.parse(document.documentElement.dataset.shareReceipt));
  };
  // With earlier handling the card leads with the two-photo activity view; otherwise the two sightings.
  const view = item.activity ? 'activity' : 'sightings';
  const expectedName = item.activity ? `kitchen-${item.id}-activity.jpg` : `kitchen-sightings-${item.id}.jpg`;
  const source = await fetch(cfg.api + route + (item.activity ? '?view=activity' : ''), {headers: {Authorization: 'Bearer ' + actor.token}});
  assert.equal(source.status, 200);
  const bytes = Buffer.from(await source.arrayBuffer());
  assert(bytes.length > 1000 && bytes[0] === 255 && bytes[1] === 216);
  const sha256 = createHash('sha256').update(bytes).digest('hex');
  if (item.activity) {
    assert.equal(await page.locator('.now-page .dish-row').first().getAttribute('data-dish-id'), String(item.id), 'the reported dish leads Dishes');
    await screenshot(page, 'home-with-camera-report');
  }
  await openDish();
  await card.locator('.dish-media img').waitFor({state: 'visible'});
  const shown = Buffer.from(await card.locator('.dish-media img').evaluate(async element => Array.from(new Uint8Array(await (await fetch(element.src)).arrayBuffer()))));
  assert.equal(createHash('sha256').update(shown).digest('hex'), sha256, 'the dish screen shows the exact JPEG it will send');
  await card.locator('.dish-media').click();
  const sheet = page.getByRole('dialog');
  await sheet.locator('img').waitFor({state: 'visible'});
  await screenshot(page, 'observed-dish-sightings');
  await shareStub(true);
  const sent = await shared(sheet.getByRole('button', {name: /Send to House Chat/}));
  assert.deepEqual(sent, {name: expectedName, gesture: true, sha256});
  await page.keyboard.press('Escape');
  await shareStub(true);
  assert.deepEqual(await shared(card.getByRole('button', {name: /Send to House Chat/})), sent, 'card button sends the same file');
  checks.push({check: 'exact proof JPEG submitted to a simulated native share sheet from the card and its enlarged view', ...sent});
  await shareStub(false);
  const downloading = page.waitForEvent('download');
  await card.getByRole('button', {name: /Send to House Chat/}).click();
  const saved = await downloading;
  assert.equal(await saved.failure(), null);
  assert.equal(saved.suggestedFilename(), expectedName);
  const filename = path.join(cfg.run, 'downloaded-sightings.jpg');
  await saved.saveAs(filename);
  assert.equal(createHash('sha256').update(await fs.readFile(filename)).digest('hex'), sha256);
  await card.getByText('Saved the JPEG. Attach it in Messages.').waitFor();
  checks.push({check: 'devices without file sharing download the same JPEG'});
  await fs.writeFile(path.join(cfg.run, 'worker-sightings.jpg'), bytes);
  for (const [index, frame] of item.frames.entries()) {
    const at = Date.parse(frame.at) / 1000;
    const response = page.waitForResponse(r => new URL(r.url()).pathname === '/house/api/footage/chunk');
    await card.getByRole('button', {name: index ? /^Still There ·/ : /^When the Camera Noticed It ·/}).click();
    const recording = await response;
    assert.equal(Number(new URL(recording.url()).searchParams.get('at')), at);
    assert.ok(recording.ok(), `Original sighting video returned HTTP ${recording.status()}`);
    const {offset} = await recording.json();
    await page.waitForFunction(second => {
      const video = document.querySelector('.footage-stage video[data-active]');
      return video?.videoWidth > 0 && video.readyState >= 2 && !video.seeking && Math.abs(video.currentTime - second) < 1;
    }, offset);
    await screenshot(page, index ? 'later-sighting-recording' : 'first-sighting-recording');
    await page.locator('.navbar-back').click();
    await card.waitFor();
    checks.push({check: 'original sighting recording decoded', at, offset});
  }
  if (cfg.flagWrongObject) {
    const flag = card.getByRole('button', {name: 'Report Wrong Object'});
    const response = page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/sightings/feedback'));
    await flag.click();
    const flagged = await response;
    assert.equal(flagged.status(), 200);
    const receipt = await flagged.json();
    assert.ok(Number.isInteger(receipt.question_id));
    await page.getByText('Flag saved for camera review.').waitFor();
    await screenshot(page, 'flagged-wrong-object');
    checks.push({check: 'resident flagged the actual marked object', evidence_id: item.frames[1].id,
      question: receipt.question_id});
  }
  assert.deepEqual((await week(actor)).standings, home.standings);
  if (item.activity) {
    for (const [view, name] of [['activity', 'two'], ['sequence', 'four']]) {
      await refused(route + '?view=' + view, undefined, [401], 'signed-out resident');
      if (view === 'sequence') await card.getByRole('radio', {name: '4 Photos'}).click();
      const response = await fetch(cfg.api + route + '?view=' + view, {headers: {Authorization: 'Bearer ' + actor.token}});
      assert.equal(response.status, 200);
      const expected = Buffer.from(await response.arrayBuffer());
      await fs.writeFile(path.join(cfg.run, `worker-${view}.jpg`), expected);
      await card.locator('.dish-media img').waitFor({state: 'visible'});
      await shareStub(true);
      const sentView = await shared(card.getByRole('button', {name: /Send to House Chat/}));
      assert.deepEqual(sentView, {name: `kitchen-${item.id}-${view}.jpg`, gesture: true,
        sha256: createHash('sha256').update(expected).digest('hex')});
      checks.push({check: `${name}-photo file passed to simulated native share`, ...sentView});
      await screenshot(page, name + '-kitchen-activity-photos');
    }
    const at = item.activity.frames[0].at;
    const loaded = page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/footage/chunk') &&
      Math.abs(Number(new URL(r.url()).searchParams.get('at')) - at) < .01);
    await card.getByRole('button', {name: 'Watch Clip'}).click();
    const response = await loaded;
    assert(response.ok());
    const {offset} = await response.json();
    await page.waitForFunction(t => {
      const video = document.querySelector('.footage-stage video[data-active]');
      return video?.videoWidth && !video.seeking && Math.abs(video.currentTime-t) < .5;
    }, offset);
    await screenshot(page, 'original-handling-recording');
    assert.deepEqual((await week(actor)).standings, home.standings);
    checks.push({check:'automatically recovered earlier handling, two authentic share files and source recording', at, offset});
  }
  checks.push({check: 'observations reached the phone', id: item.id, photos: item.frames.map(s => s.sha256),
    resultSha256: sha256, bytes: bytes.length});
}

async function workerWithheldJourney() {
  const item = cfg.workerOutput.negative;
  const jpg = `/house/api/dishes/${item.id}/proof.jpg`;
  await refused(jpg, undefined, [401], 'signed-out resident');
  const actor = await join('milo', 'milo-phone-acceptance@highest-house.ezzyrappeport.com');
  const home = await week(actor);
  assert.notEqual(home.recent_proof?.id, item.id);
  const original = await week(actor, item.start);
  const visit = original.visits.find(row => row.dish_ids.includes(item.id));
  const dish = visit?.dishes.find(row => row.id === item.id);
  if (dish) {
    assert.equal(dish.resident, null);
    assert.equal(dish.named_at, null);
    assert.equal(dish.verified_proof, false);
    assert(!dish.claims.some(claim => claim.kind === 'use' && claim.source === 'proof'));
  }
  for (const layout of ['pair', 'collage'])
    await refused(jpg + '?view=' + layout, { token: actor.token }, [404], 'withheld ' + layout);
  const query = new URLSearchParams({ case: visit?.id || `dish-${item.id}`, dish: String(item.id), start: item.start });
  await actor.page.goto(cfg.site + '/name?' + query);
  await actor.page.getByRole('heading', { name: /^(Dishes|This week’s dishes)$/ }).first().waitFor();
  assert.equal(await actor.page.locator('.verified-proof').count(), 0);
  assert.equal(await actor.page.getByRole('button', { name: 'Preview or share proof' }).count(), 0);
  await screenshot(actor.page, 'withheld-dish-resident-view');
  if (cfg.transfer) {
    const label = cfg.transfer.status === 'possible_sink_transfer' ? 'Possible move to sink' : 'Dish tracked to sink';
    await actor.page.goto(cfg.site + '/footage?at=' + (cfg.transfer.at - 12));
    const marker = actor.page.getByRole('button', {name: new RegExp(label)});
    const archive = await ok('/house/api/footage', {token: actor.token});
    const observed = archive.moments.find(m => m.label === label && Math.abs(m.at - cfg.transfer.at) <= 3.01);
    assert(observed,
      'The authenticated recording index must include the actual transfer');
    await marker.waitFor().catch(async error => { throw new Error(error + '\n' + await actor.page.locator('body').innerText()); });
    const loaded = actor.page.waitForResponse(r => new URL(r.url()).pathname === '/house/api/footage/chunk'
      && Math.abs(Number(new URL(r.url()).searchParams.get('at')) - cfg.transfer.at) <= 3.01);
    await marker.click();
    const response = await loaded;
    assert(response.ok());
    const {offset} = await response.json();
    await actor.page.waitForFunction(second => {
      const v = document.querySelector('.footage-stage video[data-active]');
      return v?.videoWidth > 0 && v.readyState >= 2 && !v.seeking && Math.abs(v.currentTime - second) < 1;
    }, offset);
    await screenshot(actor.page, 'recorded-sink-move');
    const last = observed.track.frames.at(-1);
    assert(last.offset > offset && last.box.length === 4);
    const player = actor.page.locator('.footage-stage video[data-active]');
    await player.evaluate((v, t) => { v.currentTime = t; }, last.offset);
    await actor.page.waitForFunction(({x, w, offset}) => {
      const v = document.querySelector('.footage-stage video[data-active]');
      const rect = document.querySelector('.footage-outline[data-visible] rect');
      return !v.seeking && Math.abs(v.currentTime - offset) < .04 && rect &&
        Math.abs(Number(rect.getAttribute('x')) / v.videoWidth - x) < .001 &&
        Math.abs(Number(rect.getAttribute('width')) / v.videoWidth - w) < .001;
    }, {x: last.box[0], w: last.box[2], offset: last.offset});
    await screenshot(actor.page, 'last-seen-at-sink');
    await player.evaluate((v, t) => { v.currentTime = t; }, last.offset + .7);
    await actor.page.locator('.footage-outline[data-visible]').waitFor({state: 'hidden'});
    checks.push({check: 'transfer marker played original recording', label, source: cfg.transfer, offset});
  }
  assert.deepEqual((await week(actor, item.start)).standings, original.standings);
  checks.push({ check: 'original worker decision withheld', id: item.id, status: item.status,
    visibleInWeek: Boolean(dish), originallyRetainedPhotos: Object.keys(item.frames) });
}

async function workerReadyJourney() {
  const { proof, negative } = cfg.workerOutput;
  const jpeg = `/house/api/dishes/${proof.id}/proof.jpg`;
  const chunk = `/house/api/footage/chunk?at=${proof.at}`;
  const sha256 = data => createHash('sha256').update(data).digest('hex');
  const unsigned = await newPage();
  const pathToCase = `/name?case=dish-${proof.id}&dish=${proof.id}&start=${proof.start}`;
  await unsigned.goto(cfg.site + pathToCase);
  await unsigned.getByRole('button', { name: 'Sign in', exact: true }).waitFor();
  assert.equal(await unsigned.locator('.verified-proof').count(), 0);
  for (const route of ['/house/api/week', jpeg + '?view=pair', jpeg + '?view=collage', chunk])
    await refused(route, undefined, [401], 'signed-out resident');
  await screenshot(unsigned, 'worker-proof-signed-out-blocked');

  const actor = await join('milo', 'milo-phone-acceptance@highest-house.ezzyrappeport.com');
  const { page, token } = actor;
  const current = await week(actor);
  const original = proof.start === current.week.start ? current : await week(actor, proof.start);
  const visit = original.visits.find(row => row.dish_ids.includes(proof.id));
  const dish = visit?.dishes.find(row => row.id === proof.id);
  assert(dish?.verified_proof, 'Worker output did not reach its original deadline week');
  assert.equal(dish.resident, null);
  assert.equal(dish.named_by, null);
  assert.equal(dish.named_at, null);
  if (proof.arrival_members === 0 && visit.id === `dish-${proof.id}`) assert.equal(visit.arrival_seen, false);
  const beforeScores = original.standings;
  const excluded = negative?.id ?? 92233720;
  await refused(`/house/api/dishes/${excluded}/proof.jpg`, { token }, [404],
    negative ? `worker status ${negative.status}` : 'missing proof');
  await refused(jpeg + '?view=invalid', { token }, [422], 'unknown proof layout');
  await refused(jpeg, { token: 'invalid' }, [401], 'invalid identity');
  const panels = dish.claims.filter(claim => claim.source === 'proof');
  assert.deepEqual(panels.map(claim => claim.panel), ['before', 'using1', 'using2', 'late']);
  for (const claim of panels) {
    const frame = await fetch(claim.image_url);
    assert.equal(frame.status, 200);
    const hash = sha256(Buffer.from(await frame.arrayBuffer()));
    assert.equal(hash, proof.frames[claim.panel], `Saved ${claim.panel} was changed`);
    checks.push({ check: 'original worker frame', panel: claim.panel, at: claim.at, status: frame.status, sha256: hash });
  }
  await refused(panels[1].image_url.replace('/using1?', '/using2?'), undefined, [403], 'signature cannot be reused for another panel');
  const openCase = page.getByRole('link', { name: /^(Review this case|See the case)$/ });
  await openCase.waitFor();
  const caseLink = new URL(await openCase.getAttribute('href'), cfg.site);
  assert.equal(caseLink.searchParams.get('dish'), String(proof.id));
  if (proof.start !== current.week.start) assert.equal(caseLink.searchParams.get('start'), proof.start);
  const preview = page.locator('.week-review .verified-proof img');
  await preview.waitFor();
  await preview.evaluate(image => image.decode());
  await screenshot(page, 'worker-proof-resident-home');
  await openNaming(page);
  if (proof.start !== current.week.start)
    await page.getByRole('link', { name: 'See verified proof from an earlier week' }).click();
  const card = page.locator('.naming');
  await card.waitFor();
  assert.equal(await card.getAttribute('data-dish-id'), visit.id);
  await card.locator('.verified-proof img').evaluate(image => image.decode());
  if (original.week.closed) assert.equal(await page.getByRole('region', { name: 'Answer' }).count(), 0);
  await screenshot(page, 'worker-proof-resident-dishes');
  await card.getByRole('button', { name: 'Preview or share proof' }).click();
  const sheet = page.getByRole('dialog');
  const download = sheet.getByRole('link', { name: 'Download JPEG' });
  let pairHeight;
  for (const [view, label] of [['pair', '2 Photos'], ['collage', '4 Photos']]) {
    await sheet.getByRole('radio', { name: label, exact: true }).click();
    const expected = await fetch(cfg.api + jpeg + '?view=' + view, { headers: { Authorization: `Bearer ${token}` } });
    assert.equal(expected.status, 200);
    assert.equal(expected.headers.get('content-type'), 'image/jpeg');
    assert.equal(expected.headers.get('cache-control'), 'private, no-store');
    const image = sheet.locator('img.proof-collage');
    await image.waitFor();
    const dimensions = await image.evaluate(async img => {
      await img.decode();
      return { width: img.naturalWidth, height: img.naturalHeight };
    });
    assert.equal(dimensions.width, 1080);
    if (view === 'pair') pairHeight = dimensions.height;
    else assert(dimensions.height > pairHeight, 'Four-photo JPEG must include the additional row');
    await download.waitFor();
    const saving = page.waitForEvent('download');
    await download.click();
    const saved = await saving;
    assert.equal(await saved.failure(), null);
    assert.equal(saved.suggestedFilename(), `dish-${proof.id}-proof.jpg`);
    const filename = path.join(cfg.run, `worker-ready-${view}.jpg`);
    await saved.saveAs(filename);
    const hash = sha256(await fs.readFile(filename));
    assert.equal(hash, sha256(Buffer.from(await expected.arrayBuffer())));
    checks.push({ check: 'actual browser download', view, sha256: hash, ...dimensions });
    await screenshot(page, `worker-proof-${view}-downloaded`);
  }
  checks.push({ check: 'native file share exposed', available: await sheet.getByRole('button', { name: 'Share JPEG' }).isVisible() });
  await sheet.getByRole('button', { name: 'Close' }).click();
  const earlier = await ok(`/house/api/dishes/${proof.id}/prior-presence`, { token });
  const opening = earlier.moments[0]?.at ?? proof.at;
  const requested = page.waitForResponse(response => new URL(response.url()).pathname === '/house/api/footage/chunk');
  await card.getByRole('button', { name: 'Watch the video' }).click();
  const response = await requested;
  assert(Math.abs(Number(new URL(response.url()).searchParams.get('at')) - opening) < 0.0011);
  assert(response.ok(), `The selected moment must open retained video, got HTTP ${response.status()}`);
  const clip = await response.json();
  const selector = '.footage-stage video[data-active]';
  await page.waitForFunction(({ offset, selector }) => {
    const video = document.querySelector(selector);
    return video?.videoWidth > 0 && video.readyState >= 2 && !video.seeking && Math.abs(video.currentTime - offset) < 1;
  }, { offset: clip.offset, selector });
  checks.push({ check: 'case recording decoded', status: response.status(), at: opening, offset: clip.offset });
  await screenshot(page, 'worker-proof-recording-decoded');
  await page.getByRole('link', { name: 'Back to this case' }).click();
  await card.locator('.verified-proof img').waitFor();
  assert.equal(await card.getAttribute('data-dish-id'), visit.id);
  assert.deepEqual((await week(actor, proof.start)).standings, beforeScores);
}

function residentId(value) {
  const id = value == null ? null : typeof value === 'object'
    ? ('resident_id' in value ? value.resident_id : value.resident?.id ?? value.id) : value;
  return id == null ? null : Number(id);
}

function points(state, name) {
  const row = state.standings.find(row => residentId(row) === cfg.fixture.residents[name]);
  assert(row, `No standings row for ${name}`);
  return row.points;
}

function scores(state, theo, wren, pick) {
  assert.equal(points(state, 'theo'), theo, 'Theo points');
  assert.equal(points(state, 'wren'), wren, 'Wren points');
  for (const name of Object.keys(cfg.fixture.residents).filter(n => !['theo', 'wren'].includes(n))) assert.equal(points(state, name), 0, `${name} points`);
  assert.equal(residentId(state.pick), pick ? cfg.fixture.residents[pick] : null, 'weekly pick');
  checks.push({ check: 'score-and-pick', expected: { theo, wren, pick }, observed: { standings: state.standings, pick: state.pick, on_duty: state.on_duty } });
}

function findVisit(state, fixtureIndex) {
  const expected = cfg.fixture.visits[fixtureIndex].dish_ids;
  const visit = state.visits.find(v => expected.every(id => v.dish_ids.includes(id)));
  assert(visit, `Fixture visit ${fixtureIndex + 1} missing from /week: ${JSON.stringify(state.visits)}`);
  assert.deepEqual([...visit.dish_ids].sort(), [...expected].sort(), 'Arrival grouping must match exactly');
  return visit;
}

async function card(page, visit) {
  const result = page.locator(`[data-dish-id="${visit.id}"]`);
  if (visit.evidence === 'weak' && !await result.count()) {
    await page.getByRole('button', {name: /hard to see/}).click();
  }
  await result.first().waitFor();
  assert.equal(await result.count(), 1, `Need one data-dish-id visit card for ${visit.id}`);
  return result;
}

async function nameVisit(actor, visit, name, guess = false) {
  await openNaming(actor.page);
  const item = await card(actor.page, visit);
  // Names live in the sheet that I Recognize Who Used It opens.
  const button = actor.page.getByRole('dialog').getByRole('button', { name, exact: true });
  assert(!await button.isVisible(), 'Review must start with evidence before naming');
  if (guess) {
    const revealed = actor.page.waitForResponse(r => new URL(r.url()).pathname === `/house/api/visits/${visit.id}/guess`);
    await item.getByText('Show Camera Suggestion', { exact: true }).click();
    assert((await revealed).ok(), 'Suggestion must load on request');
    await item.locator('.camera-guess').getByText(name, { exact: true }).waitFor();
    await screenshot(actor.page, 'camera-suggestion-revealed-before-independent-naming');
  }
  await item.getByRole('button', { name: 'I recognize who used it' }).click();
  const response = actor.page.waitForResponse(r => r.url().endsWith(`/house/api/visits/${visit.id}/name`) && r.request().method() === 'POST');
  const refreshed = actor.page.waitForResponse(r => new URL(r.url()).pathname === '/house/api/week' && r.request().method() === 'GET');
  await button.click();
  const saved = await response;
  assert(saved.ok(), `UI naming failed: ${saved.status()} ${await saved.text()}`);
  const updated = await saved.json();
  assert.equal(residentId(updated.resident), cfg.fixture.residents[name.toLowerCase()]);
  assert.equal(residentId(updated.named_by), cfg.fixture.residents[actor.name]);
  assert.deepEqual(updated.dish_ids, visit.dish_ids);
  checks.push({ check: 'UI visit named atomically', visit: updated });
  const body = saved.request().postDataJSON();
  assert.equal(Number(body.resident_id), cfg.fixture.residents[name.toLowerCase()]);
  assert(['firsthand', 'evidence'].includes(body.basis), 'A naming decision carries a basis');
  assert((await refreshed).ok(), 'Name must refresh the real week');
  await actor.page.locator(`article.naming[data-dish-id="${visit.id}"]`).waitFor({ state: 'detached' });
  await screenshot(actor.page, `named-${visit.id}-${name.toLowerCase()}${guess ? '-camera-guess' : ''}`);
}

async function dispute(actor, visit, label) {
  await actor.page.reload();
  await openMe(actor.page);
  const item = await card(actor.page, visit);
  const response = actor.page.waitForResponse(r => r.url().endsWith(`/visits/${visit.id}/dispute`) && r.request().method() === 'POST');
  await item.getByRole('button', { name: rx('dispute') }).click();
  const note = actor.page.locator('textarea');
  if (await note.count()) await note.fill('Synthetic E2E dispute: please review this visit.');
  const submit = actor.page.getByRole('button', { name: rx('disputeSubmit') });
  // A one-tap dispute may already have saved; otherwise submit its form.
  if (await note.count()) {
    await submit.click();
  }
  assert((await response).ok(), 'Dispute UI failed');
  assert.equal((await week(actor)).visits.find(v => v.id === visit.id).dispute.state, 'open', 'Dispute not persisted');
  await item.getByText('Disputed · open', { exact: true }).waitFor();
  await screenshot(actor.page, label);
}

async function settle(actor, visit, decision) {
  await actor.page.reload();
  await openMe(actor.page);
  const item = await card(actor.page, visit);
  const open = item.getByRole('button', { name: rx('settle') });
  if (await open.count()) await open.click();
  const response = actor.page.waitForResponse(r => r.url().endsWith(`/visits/${visit.id}/settle`) && r.request().method() === 'POST');
  await actor.page.getByRole('button', { name: rx(decision === 'them' ? 'them' : 'notThem') }).click();
  assert((await response).ok(), 'Settlement UI failed');
  const updated = await (await response).json();
  assert.equal(updated.dispute.state, decision === 'them' ? 'upheld' : 'overturned');
  assert.equal(residentId(updated.dispute.settled_by), cfg.fixture.residents.milo);
  assert.equal(residentId(updated.resident), decision === 'them' ? cfg.fixture.residents.theo : null);
  checks.push({ check: 'UI dispute settled', decision, visit: updated });
  await item.waitFor({ state: 'detached' });
  await actor.page.getByText('All settled.', { exact: true }).waitFor();
  await screenshot(actor.page, `settled-${decision}`);
}

function jwtWith(token, key, patch = {}) {
  const [head, payload] = token.split('.').slice(0, 2).map(v => JSON.parse(Buffer.from(v, 'base64url')));
  const data = [head, { ...payload, ...patch }].map(v => Buffer.from(JSON.stringify(v)).toString('base64url')).join('.');
  return data + '.' + sign('sha256', Buffer.from(data), { key, dsaEncoding: 'ieee-p1363' }).toString('base64url');
}

async function clockOffset(seconds) {
  await fs.writeFile(cfg.clockFile + '.next', String(seconds));
  await fs.rename(cfg.clockFile + '.next', cfg.clockFile);
}

async function recordedJourney() {
  const actor = await join('wren');
  const other = await join('milo');
  const initial = await week(actor);
  assert.equal(initial.week.start, cfg.fixture.week, 'Replay belongs to the original house week');
  scores(initial, 0, 0, null);
  const cases = new Map(cfg.fixture.cases.map(test => {
    const visit = initial.visits.find(row => row.dish_ids.includes(test.obligation));
    assert(visit?.can_name, `Reviewed ${test.action} dish did not reach the resident queue`);
    assert.deepEqual(visit.dish_ids, [test.obligation], 'Only the reviewed object may receive points');
    assert.equal(visit.resident, null, 'Recorded worker output must start unnamed');
    if (test.action === 'skip') assert(!visit.guess, 'Unprovable case was given a camera name');
    if (test.action === 'name') assert.equal(visit.points, test.points, 'Recorded dish point value');
    return [visit.id, test];
  }));
  const completed = new Set();
  const page = actor.page;
  await openNaming(page);
  for (let index = 0; index < initial.visits.length && completed.size < cases.size; index++) {
    const item = page.locator('article.naming[data-dish-id]');
    if (!await item.count()) {
      await page.getByRole('button', { name: /^Show .* hard to see$/ }).click();
    }
    await item.waitFor();
    const id = await item.getAttribute('data-dish-id');
    const test = cases.get(id);
    const action = test?.action === 'name' ? 'name' : 'verdict';
    const previous = await week(actor);
    if (test) {
      const visit = previous.visits.find(row => row.id === id);
      assert(visit?.filmstrip_url || visit?.photo_url, 'Recorded media must be served');
      const photo = item.locator('.name-evidence img, .claim-panels img').first();
      await photo.waitFor();
      await photo.evaluate(image => image.decode());
      assert(await photo.evaluate(image => image.naturalWidth > 0));
      await screenshot(page, `recorded-${test.action}-evidence`);
      if (test.basis === 'visible_use') {
        await item.getByRole('button', { name: 'Watch the video' }).click();
        const start = Date.parse(test.replayed_use_at);
        const jump = page.getByLabel('Go to a date and time');
        // datetime-local uses the device's time zone, not the recording overlay.
        const local = await page.evaluate(at => {
          const date = new Date(at);
          return new Date(at - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
        }, start);
        await jump.fill(local);
        const chunk = page.waitForResponse(response => {
          const url = new URL(response.url());
          return url.pathname.endsWith('/footage/chunk') && Number(url.searchParams.get('at')) === Math.floor(start / 1000);
        });
        await page.getByRole('button', { name: 'Go', exact: true }).click();
        const response = await chunk;
        assert(response.ok(), 'The reviewed use time must open a retained clip');
        const clip = await response.json();
        const videoSelector = '.footage-stage video[data-active]';
        const video = page.locator(videoSelector);
        await video.waitFor();
        await page.waitForFunction(({ offset, selector }) => {
          const element = document.querySelector(selector);
          return element?.readyState >= 2 && Math.abs(element.currentTime - offset) < 1 && !element.seeking;
        }, { offset: clip.offset, selector: videoSelector });
        await screenshot(page, 'recorded-use-at-reviewed-frame');
        if (test.use_box) {
          await page.getByRole('button', { name: 'Find this dish in earlier footage' }).click();
          await page.getByText('Enter box coordinates', { exact: true }).click();
          const fields = ['Left', 'Top', 'Width', 'Height'];
          for (const [i, label] of fields.entries())
            await page.getByLabel(label + ' percent').fill(String(100 * test.use_box[i]));
          const started = page.waitForResponse(r => new URL(r.url()).pathname === '/house/api/investigations');
          await page.getByRole('button', { name: 'Find earlier sightings' }).click();
          const job = await started;
          assert.equal(job.status(), 202);
          const anchor = (await job.json()).segments[0];
          assert(Math.abs(anchor.at - start / 1000) < 1 && anchor.box.every((n, i) => Math.abs(n - test.use_box[i]) < 0.001));
          await page.getByText(/^Checked \d+ frames between/).waitFor({ timeout: 110000 });
          await screenshot(page, 'recorded-dish-investigation');
        }
        await page.getByRole('link', { name: 'Back to this case', exact: true }).click();
        await page.locator(`article.naming[data-dish-id="${id}"]`).waitFor();
      }
    }
    const saved = page.waitForResponse(response => new URL(response.url()).pathname === `/house/api/visits/${id}/${action}`
      && response.request().method() === 'POST');
    if (action === 'name') {
      await item.getByRole('button', { name: 'I recognize who used it' }).click();
      await item.page().getByRole('dialog').getByRole('radio', { name: test.basis === 'visible_use' ? /In the (footage|recording)/ : 'I saw it myself' }).click();
      await item.page().getByRole('dialog').getByRole('button', { name: /^Theo$/ }).click();
    } else {
      await item.getByRole('button', { name: 'Can’t Tell', exact: true }).click();
    }
    const response = await saved;
    assert(response.ok(), `Recorded ${action} failed: ${response.status()} ${await response.text()}`);
    await page.locator(`article.naming[data-dish-id="${id}"]`).waitFor({state: 'detached'});
    const updated = await week(actor);
    const residentView = await week(other);
    if (action === 'name') {
      const named = residentView.visits.find(row => row.id === id);
      assert.equal(residentId(named?.resident), cfg.fixture.residents.theo);
      assert.equal(residentId(named?.named_by), cfg.fixture.residents.wren);
      assert.equal(points(updated, 'theo'), points(previous, 'theo') + test.points);
    } else {
      assert(!updated.visits.some(row => row.id === id && row.can_name), 'Skip must hide the case for its actor');
      assert(residentView.visits.some(row => row.id === id && row.can_name && !row.resident), 'Skip must stay private and unnamed');
      assert.deepEqual(updated.standings, previous.standings, 'Abstention must not change points');
    }
    checks.push({ check: 'recorded-' + action, visit: id, reviewed_case: Boolean(test), points: updated.standings });
    if (test) completed.add(id);
  }
  assert.equal(completed.size, cases.size, 'Both reviewed cases must be exercised on the phone');
  const named = cfg.fixture.cases.find(test => test.action === 'name');
  const final = await week(actor);
  scores(final, named.points, 0, null);
  assert.equal(final.on_duty, null, 'A fresh recorded league has no earlier duty assignment');
  await showStandings(actor, named.points, 0, null, 'recorded-final-points', /Nobody’s on kitchen duty yet/);
}

async function journey() {
  const wren = await join('wren');
  const theo = await join('theo');
  const milo = await join('milo');
  await openMe(wren.page);
  await wren.page.getByRole('link',{name:'Help the Camera',exact:true}).click();
  await wren.page.getByRole('heading',{name:'Is this a dish?',exact:true}).waitFor();
  await wren.page.getByRole('button',{name:'Yes',exact:true}).click();
  await wren.page.getByText('Saved. Another housemate will check it.',{exact:true}).waitFor();
  await screenshot(wren.page,'help-answer-pending-consensus');
  await wren.page.getByRole('button',{name:'Undo',exact:true}).click();
  await wren.page.getByRole('heading',{name:'Is this a dish?',exact:true}).waitFor();
  await wren.page.getByRole('link',{name:/^Dishes(, \d+ waiting)?$/}).click();
  let state = await week(wren);
  assert.equal(state.start_week, cfg.fixture.closed_start, 'Persisted first-run week');
  assert.equal(state.weeks.length, 3, 'History includes only weeks since the league started');
  assert(state.weeks.every(w => w.start >= state.start_week), 'No pre-start week in navigation');
  const beforeStart = new Date(state.start_week + 'T12:00:00Z');
  beforeStart.setUTCDate(beforeStart.getUTCDate() - 7);
  const preStart = beforeStart.toISOString().slice(0, 10);
  await refused('/house/api/week?start=' + preStart, { token: wren.token }, [400]);
  await refused('/api/league/week?start=' + preStart, { operator: true }, [400]);
  const operatorPage = await newPage();
  await operatorPage.context().addCookies(cfg.operatorCookie.split('; ').map(cookie => {
    const split = cookie.indexOf('=');
    return { name: cookie.slice(0, split), value: cookie.slice(split + 1), url: cfg.privateApi, secure: true };
  }));
  await operatorPage.goto(cfg.privateApi + '/#/proof');
  const weekSelector = operatorPage.getByLabel('Week of', { exact: true });
  await weekSelector.waitFor();
  assert.deepEqual(await weekSelector.locator('option').evaluateAll(options => options.map(o => o.value)),
    state.weeks.map(w => w.start), 'Operator selector uses the same bounded history');
  await operatorPage.getByText(/^League started /).waitFor();
  await screenshot(operatorPage, 'operator-start-bounded-history');
  await operatorPage.goto(cfg.privateApi+'/#/setup/learning');
  await operatorPage.getByText('No learning runs yet.',{exact:true}).waitFor();
  await screenshot(operatorPage,'operator-learning-panel');
  // Inspect the real authenticated operator routes at the same sizes/themes as the house site.
  for (const [width, height] of [[390,844], [1280,800]]) {
    await operatorPage.setViewportSize({width, height});
    for (const theme of ['light','dark']) {
      await operatorPage.emulateMedia({colorScheme: theme, reducedMotion: 'reduce'});
      for (const [route, label] of [['proof', 'send'], ['setup/learning', 'learning']]) {
        await operatorPage.goto(cfg.privateApi + '/#/' + route);
        await operatorPage.locator(route === 'proof' ? '.operator-home .home-week-overview' : '.learning-panel .card-body').waitFor();
        if (route === 'setup/learning') {
          await operatorPage.getByText('No learning runs yet.', {exact:true}).waitFor();
          await operatorPage.locator('.subnav a.on[data-id="learning"]').waitFor();
        }
        await operatorPage.evaluate(() => document.fonts.ready);
        const layout = await operatorPage.evaluate(() => ({width: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth}));
        assert(layout.scroll <= layout.width, `Operator ${label} ${width} ${theme} overflow`);
        const small = await operatorPage.locator('.operator-home button:not(:disabled), .operator-home select, .learning-panel button, .learning-panel a').evaluateAll(nodes =>
          nodes.filter(n => n.getBoundingClientRect().height > 0 && n.getBoundingClientRect().height < 43.5).map(n => n.textContent));
        assert.deepEqual(small, [], `Operator ${label} 44px targets`);
        await screenshot(operatorPage, `operator-${label}-${width}x${height}-${theme}`);
      }
    }
  }
  await operatorPage.close();
  scores(state, 0, 0, null);
  assert.equal(state.rules.min_points, 4);
  assert.equal(state.rules.min_lead, 2);
  const duty = state.on_duty;
  assert.equal(residentId(duty), cfg.fixture.residents.ezzy, 'Ezzy must be the current duty person');
  const multi = findVisit(state, 0);
  const single = findVisit(state, 1);
  const pot = findVisit(state, 2);
  assert.equal(multi.points, 4);
  assert.equal(single.points, 1);
  assert.equal(residentId(multi.guess), cfg.fixture.residents.theo, 'Camera guess Theo required');
  assert(multi.filmstrip_url, 'Shared arrival filmstrip URL missing');
  // Real verdict response -> production parser -> refreshed review history.
  await openNaming(wren.page);
  const review = await card(wren.page, multi);
  const verdictResponse = wren.page.waitForResponse(r => r.url().endsWith(`/visits/${multi.id}/verdict`) && r.request().method() === 'POST');
  await review.getByRole('button', { name: 'Something’s Off', exact: true }).click();
  await wren.page.getByRole('button', { name: 'Not a Dish', exact: true }).click();
  const savedVerdict = await verdictResponse;
  assert.equal(savedVerdict.status(), 200);
  assert.equal((await savedVerdict.json()).verdict.kind, 'not_dish');
  await wren.page.getByText(/Reviewed this week/i).click();
  await wren.page.getByText('Marked not a dish by Wren', { exact: true }).waitFor();
  for (const actor of [wren, theo, milo]) {
    const excluded = await week(actor);
    assert(!excluded.visits.some(v => v.id === multi.id));
    assert(!excluded.dishes.some(d => multi.dish_ids.includes(d.id)));
    assert.equal(excluded.standings.reduce((n,r) => n+r.points,0), 0);
    assert.equal(excluded.verdicts.find(v => v.visit_id === multi.id).kind, 'not_dish');
    await actor.page.goto(cfg.site + '/name');
    await actor.page.getByText(/Reviewed this week/i).click();
    await actor.page.getByText('Marked not a dish by Wren', { exact: true }).waitFor();
  }
  await screenshot(wren.page, 'global-verdict-history');
  await ok(`/api/league/visits/${multi.id}/undo-verdict`, {method:'POST',operator:true,body:{}});
  state = await week(wren);
  assert(findVisit(state,0));
  assert.equal(state.verdicts.length,0);
  await wren.page.goto(cfg.site + '/');
  await nameVisit(wren, multi, 'Theo', true);
  // The fair pot precedes the weak cup now. Exercise the real private skip,
  // then opt into weak evidence; another resident can still name the pot later.
  await openNaming(wren.page);
  const potReview = await card(wren.page, pot);
  const skippedPot = wren.page.waitForResponse(r => r.url().endsWith(`/visits/${pot.id}/verdict`) && r.request().method() === 'POST');
  await potReview.getByRole('button', {name: 'Can’t Tell', exact: true}).click();
  assert.equal((await skippedPot).status(), 200);
  await potReview.waitFor({state: 'detached'});
  assert(!(await week(wren)).visits.some(v => v.id === pot.id));
  assert((await week(milo)).visits.some(v => v.id === pot.id));
  await nameVisit(wren, single, 'Wren');
  state = await week(wren);
  scores(state, 4, 1, 'theo');
  await refused(`/house/api/visits/${multi.id}/verdict`, {token:theo.token,method:'POST',body:{verdict:'not_dish'}}, [409], 'resident cannot exclude named visit');

  assert.equal(state.unnamed_count, 0, 'The only remaining unnamed visit was privately skipped');
  await showStandings(wren, 4, 1, 'theo', 'standings-theo-four-wren-one');
  const disputePath = `/house/api/visits/${multi.id}/dispute`;
  const settlePath = `/house/api/visits/${multi.id}/settle`;
  await refused(disputePath, { token: wren.token, method: 'POST', body: { note: 'Not my visit' } }, [403], 'only the named person may dispute');
  await dispute(theo, multi, 'theo-disputed');
  state = await week(wren);
  scores(state, 0, 1, null);
  assert.deepEqual(state.on_duty, duty, 'No pick retains the current duty person');
  await showStandings(wren, 0, 1, null, 'disputed-visit-zero-points');
  for (const actor of [wren, theo]) await refused(settlePath, { token: actor.token, method: 'POST', body: { decision: 'them' } }, [403], actor === wren ? 'namer cannot settle' : 'disputer cannot settle');
  await settle(milo, multi, 'them');
  scores(await week(wren), 4, 1, 'theo');
  await showStandings(wren, 4, 1, 'theo', 'upheld-points-restored');
  await dispute(theo, multi, 'theo-disputed-again');
  scores(await week(wren), 0, 1, null);
  await settle(milo, multi, 'not_them');
  state = await week(wren);
  scores(state, 0, 1, null);
  const reset = state.visits.find(v => v.id === multi.id);
  assert.equal(residentId(reset.resident), null, 'Not-them must return visit to unnamed');
  assert.equal(state.unnamed_count, 3);
  assert.equal(state.unreviewed_count, 1);
  await showStandings(wren, 0, 1, null, 'overturned-back-to-unnamed');
  // Exercise the lead threshold independently of the minimum-points threshold.
  await wren.page.reload();
  await nameVisit(wren, multi, 'Theo');
  await milo.page.reload();
  await nameVisit(milo, pot, 'Wren');
  state = await week(wren);
  scores(state, 4, 3, null);
  assert.deepEqual(state.on_duty, duty);
  await showStandings(wren, 4, 3, null, 'lead-one-no-pick');
  const closed = await week(wren, cfg.fixture.closed_start);
  const closedVisit = findVisit(closed, 3);
  assert.equal(closed.week.closed, true);
  await refused(`/house/api/visits/${closedVisit.id}/name`, { token: wren.token, method: 'POST', body: { resident_id: cfg.fixture.residents.wren } }, [409]);
  assert.equal(closedVisit.can_name, false, 'Closed-week visit must not offer naming');
  // Past weeks opens from its row on League.
  await wren.page.getByRole('link', { name: 'League', exact: true }).click();
  await wren.page.getByRole('link', { name: 'Past Weeks' }).click();
  await wren.page.locator('.past-page .row').first().waitFor();
  assert.equal(await wren.page.locator('.past-page .row').count(), 3, 'Past-weeks UI respects the start boundary');
  const closedWeek = wren.page.locator('.past-page .row').filter({ hasText: new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', timeZone: closed.week.timezone }).format(new Date(cfg.fixture.closed_start + 'T12:00:00Z')) });
  const pastResponse = wren.page.waitForResponse(r => {
    const url = new URL(r.url());
    return url.pathname === '/house/api/week' && url.searchParams.get('start') === cfg.fixture.closed_start;
  });
  await closedWeek.click();
  assert((await pastResponse).ok());
  await wren.page.locator('.past-detail').getByText('Final result. Names and points can’t change.', { exact: true }).waitFor();
  assert.equal(await wren.page.locator('.past-detail button').count(), 0, 'Closed history must not offer naming');
  await screenshot(wren.page, 'past-weeks-closed-naming-refused');
  await ok('/house/api/me', { token: theo.token });
  const key = createPrivateKey(await fs.readFile(cfg.privateKey));
  await refused('/house/api/me', { token: jwtWith(theo.token, key, { exp: Math.floor(Date.now() / 1000) - 10 }) }, [401], 'expired JWT');
  await refused('/house/api/me', { token: jwtWith(theo.token, key, { aud: 'wrong-audience' }) }, [401], 'wrong JWT audience');
  await refused('/house/api/me', { token: jwtWith(theo.token, key, { iss: 'http://wrong-issuer.invalid/auth/v1' }) }, [401], 'wrong JWT issuer');
  await refused('/house/api/me', { token: jwtWith(theo.token, generateKeyPairSync('ec', { namedCurve: 'prime256v1' }).privateKey) }, [401], 'forged JWT signature');
  await refused('/house/api/me', {}, [401], 'missing JWT');
  await refused('/api/dashboard', { operator: true, headers: { 'Cf-Connecting-IP': '203.0.113.20' } }, [403, 404], 'tunnel cannot reach operator dashboard');
  await refused(cfg.api + '/api/dashboard', {operator:true}, [404], 'tunnel rejects operator session without CF header');
  await refused(cfg.api + '/api/health', {}, [404], 'tunnel rejects private health');
  await ok('/house/api/me', { token: theo.token, headers: { 'Cf-Connecting-IP': '203.0.113.20' } });
  const freshVisit = findVisit(await week(wren), 0);
  const media = new URL(freshVisit.filmstrip_url, cfg.api);
  assert(allowed.has(media.origin));
  const good = await request(media);
  assert.equal(good.status, 200, 'Signed media must work before expiry');
  assert(good.headers.get('content-type').startsWith('image/'));
  assert.equal(good.headers.get('cache-control'), 'private, no-store');
  const other = new URL(media);
  other.pathname = other.pathname.replace(/[^/]+$/, cfg.fixture.visits[1].evidence_id);
  await refused(other, undefined, [403], 'signed media bound to evidence id');
  const expires = Number(media.searchParams.get('exp'));
  assert(Number.isFinite(expires) && expires > 0, 'Signed media exp missing');
  assert(expires > Date.now() / 1000, 'Fresh signed media URL already expired');
  // The child's real verifier sees a wall clock beyond its own signed exp.
  // Restore and fetch again so refusal cannot pass because media disappeared.
  await clockOffset(expires - Math.floor(Date.now() / 1000) + 2);
  try { await refused(media, undefined, [403], 'signed media expired'); }
  finally { await clockOffset(0); }
  assert.equal((await request(media)).status, 200, 'Media must work again when fixture clock is restored');
  await screenshot(theo.page, 'auth-media-and-tunnel-refusals-checked');
  await openMe(theo.page);
  await theo.page.getByRole('button', { name: rx('signOut') }).click();
  await theo.page.waitForFunction(() => !Object.values(localStorage).some(v => { try { return !!JSON.parse(v)?.access_token; } catch { return false; } }));
  await theo.page.getByRole('button', { name: 'Sign in', exact: true }).waitFor();
  await screenshot(theo.page, 'signed-out');
  assert.equal(await theo.page.getByLabel('Your name').inputValue(), 'theo');
  await theo.page.locator('input[type=password]').fill('house-e2e-password');
  await theo.page.getByRole('button', { name: rx('signIn') }).click();
  assert.equal((await session(theo.page)).user.email, 'theo@highest-house.ezzyrappeport.com');
  await theo.page.getByRole('heading', { name: 'Dishes', exact: true }).waitFor();
  await screenshot(theo.page, 'remembered-name-signed-in-again');
}

try {
  // Chrome announces its ready socket before its profile is necessarily flushed to disk.
  const readyUntil = Date.now() + 45000;
  let endpoint;
  while (!endpoint && Date.now() < readyUntil) {
    if (chrome.exitCode !== null || chrome.signalCode) throw new Error(`Chrome exited: ${chromeLog}`);
    endpoint = chromeLog.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[a-z0-9-]+)/i)?.[1];
    if (!endpoint) await delay(100);
  }
  assert(endpoint, 'Chrome did not announce a loopback CDP endpoint');
  browser = await chromium.connectOverCDP(endpoint);
  console.log(`Chrome ${browser.version()} via CDP, viewport 390x844`);
  if (mode === 'foundation') await foundation();
  else if (mode === 'journey') await journey();
  else if (mode === 'recorded') await recordedJourney();
  else if (mode === 'worker-ready') await workerReadyJourney();
  else if (mode === 'worker-withheld') await workerWithheldJourney();
  else if (mode === 'worker-sightings') await workerSightingsJourney();
  else throw new Error('Unknown browser mode ' + mode);
  assert.deepEqual(blocked, [], 'Product attempted external network requests');
  assert.deepEqual(errors, [], 'Browser page errors');
} catch (error) {
  for (let i = 0; i < pages.length; i++) {
    await pages[i].screenshot({ path: path.join(cfg.run, `${mode}-FAILED-${i + 1}.png`), fullPage: true }).catch(() => {});
  }
  console.error(error.stack || error);
  process.exitCode = 1;
} finally {
  await fs.writeFile(path.join(cfg.run, `${mode}-network.json`), JSON.stringify({ blocked, errors }, null, 2));
  await fs.writeFile(path.join(cfg.run, `${mode}-checks.json`), JSON.stringify(checks, null, 2));
  if (browser) await browser.close().catch(() => {});
  if (chrome.exitCode === null) chrome.kill('SIGTERM');
  await fs.writeFile(path.join(cfg.run, `${mode}-chrome.log`), chromeLog);
  // Chrome's updater can inherit stderr after Chrome exits; do not let that pipe keep the driver alive.
  chrome.stderr.destroy();
}
