// Run against mock.mjs on loopback. Uses the site, recorded player, API fixtures and real browser controls.
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { inspectLayout } from "./layout.mjs";

const scratch = process.env.DISHWATCH_SCRATCH || "/Volumes/Neural/dishwatch-scratch/houseleague/laneC";
const output = process.env.DISHWATCH_OUTPUT || scratch;
const origin = process.env.MOCK_ORIGIN || "http://127.0.0.1:4317";
const require = createRequire(`${scratch}/tooling/package.json`);
const { chromium } = require("playwright-core");
const { default: AxeBuilder } = await import(`${scratch}/tooling/node_modules/@axe-core/playwright/dist/index.mjs`);
const shots = `${output}/audit-screenshots`;
await mkdir(shots, { recursive: true });
await mkdir(`${output}/tmp`, { recursive: true });
process.env.TMPDIR = `${output}/tmp`;
const browser = await chromium.launch({
  executablePath: process.env.CHROME_EXECUTABLE || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  headless: true,
  args: ["--disable-background-networking"],
});
const checks = [];

/** @param {object} state */
async function control(state) {
  const response = await fetch(`${origin}/dev/control`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auditMode: true, ...state }),
  });
  assert.equal(response.status, 200);
}
async function week(user = "ezzy") {
  const response = await fetch(`${origin}/house/api/week?include_guess=false`, {
    headers: { Authorization: `Bearer mock:${user}` },
  });
  assert.equal(response.status, 200);
  return response.json();
}
async function signIn(page, name) {
  await page.goto(`${origin}/?mock=1`);
  await page.getByLabel("Your name").fill(name);
  await page.getByLabel("Password", { exact: true }).fill("house-demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor();
}
async function audit(page, name, fullPage = true) {
  await page.evaluate(async () => {
    const images = [...document.images].filter((img) => !img.closest("details:not([open])"));
    for (const img of images) img.loading = "eager";
    await Promise.all(images.map((img) => img.decode().catch(() => {})));
    await new Promise(requestAnimationFrame);
    await new Promise(requestAnimationFrame);
  });
  const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
  assert.deepEqual(result.violations.map(({ id, nodes }) => ({ id, targets: nodes.map((n) => n.target) })), [], name);
  const box = await inspectLayout(page);
  assert.equal(box.scrollWidth, box.clientWidth, name);
  assert.deepEqual(box.violations, [], name);
  const path = `${shots}/${name}.png`;
  await page.screenshot({ path, fullPage });
  checks.push({ name, path, axeViolations: 0, layoutViolations: 0 });
}
async function waitForWrite(page, path, click) {
  const returned = page.waitForResponse((response) => response.url().endsWith(path) && response.request().method() === "POST");
  await click();
  const response = await returned;
  assert.ok(response.ok(), `${path} ${response.status()}`);
  return response.request().postDataJSON();
}
try {
  for (const mobile of [true, false]) {
    const size = mobile ? "phone" : "desktop";
    await control({ reset: true });
    const context = await browser.newContext({
      viewport: mobile ? { width: 390, height: 844 } : { width: 1280, height: 860 },
      isMobile: mobile, hasTouch: mobile, reducedMotion: "reduce", colorScheme: mobile ? "light" : "dark",
    });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const guesses = [];
    page.on("request", (request) => {
      if (new URL(request.url()).pathname.endsWith("/guess")) guesses.push(request.url());
    });
    await signIn(page, "ezzy");
    await page.locator(".naming-row").getByText("3 dishes need a name", { exact: true }).waitFor();
    assert.equal(await page.locator("#cleanup-101 .row-label").innerText(), "Pan");
    await page.locator("#cleanup-101").getByText(/^Island sink · last seen /).waitFor();
    await page.locator("#cleanup-101").getByText("Removal unconfirmed", { exact: true }).waitFor();
    await page.locator("#cleanup-102").getByText("Put away", { exact: true }).waitFor();
    assert.equal(await page.getByText("Dish detection is paused", { exact: true }).count(), 0);
    await audit(page, `${size}-01-now`);
    await page.locator("#cleanup-102").click();
    await page.getByRole("button", { name: /^When the Camera Noticed It ·/ }).waitFor();
    await page.getByRole("button", { name: /^Still There ·/ }).waitFor();
    await page.getByText("No one was seen near it in the hour before.", { exact: true }).waitFor();
    await page.locator(".navbar-back").click();
    await page.locator("#cleanup-101").click();
    await page.getByRole("heading", { name: "Pan", exact: true }).waitFor();
    await page.getByRole("button", { name: "Send to House Chat" }).waitFor();
    const presence = page.locator(".prior-presence");
    await presence.getByRole("heading", { name: "Near Kitchen island before this" }).waitFor();
    await presence.locator(".row-thumb").last().waitFor();
    assert.equal(await presence.locator(".row-thumb").count(), 3);
    await presence.getByText("45 sec", { exact: true }).waitFor();
    await audit(page, `${size}-01b-dish`);
    assert.deepEqual(await presence.locator(".row-thumb").evaluateAll((images) =>
      images.map((img) => img.naturalWidth > 0)), [true, true, true]);
    if (mobile) {
      await page.emulateMedia({ colorScheme: "dark" });
      await audit(page, "phone-01b-dish-dark");
      await page.emulateMedia({ colorScheme: "light" });
    }
    const api = `${origin}/house/api/dishes/101/prior-presence`;
    assert.equal((await fetch(api)).status, 401);
    const early = await (await fetch(api, { headers: { Authorization: "Bearer mock:ezzy" } })).json();
    const requestedPresence = page.waitForRequest((r) => r.url().includes("/footage/chunk?"));
    await presence.getByRole("button").nth(1).click();
    assert.equal(Number(new URL((await requestedPresence).url()).searchParams.get("at")), early.moments[1].at);
    assert.equal(new URL(page.url()).searchParams.get("from"), "cleanup");
    await page.locator(".navbar-back").click();
    await page.locator(".dish-media").click();
    const receipt = page.getByRole("dialog", { name: "Pan at Island sink" });
    await receipt.locator("img:visible").waitFor();
    assert.ok(await receipt.locator("img").evaluate((img) => img.naturalWidth > 0));
    await audit(page, `${size}-cleanup-receipt`, false);
    await receipt.getByRole("button", { name: "Close" }).click();
    const washed = page.getByRole("button", { name: "I Washed It", exact: true });
    // A slow week read keeps the confirmation on screen; the write's own refresh must not eat it.
    let delayWeek = true;
    await page.route("**/house/api/week*", async (route) => {
      if (delayWeek) await new Promise((resolve) => setTimeout(resolve, 400));
      await route.continue();
    });
    const weekRead = page.waitForResponse((r) => r.url().includes("/house/api/week"));
    assert.deepEqual(await waitForWrite(page, "/dishes/101/washed", () => washed.click()), {});
    await page.getByText("Wash reported. The camera will check.", { exact: true }).waitFor();
    await weekRead;
    delayWeek = false;
    await page.reload();
    await page.locator(".dish-status").getByText("Wash reported", { exact: true }).waitFor();
    assert.equal((await week()).cleanup_items[0].cleanup_status, "reported_washed");

    // A confident suggestion opens as a one-tap sheet straight from the dish screen.
    await page.getByRole("button", { name: "Name Who Used It", exact: true }).click();
    const quickName = page.getByRole("dialog", { name: "Looks like Wren" });
    await quickName.getByRole("button", { name: "Confirm", exact: true }).waitFor();
    await quickName.getByRole("button", { name: "Someone else", exact: true }).waitFor();
    await page.keyboard.press("Escape");
    await quickName.waitFor({ state: "hidden" });
    await page.goto(`${origin}/name?case=visit-101&dish=101&mock=1`);
    await page.getByRole("heading", { name: "Pan and pot", exact: true }).waitFor();
    await presence.getByText("45 sec", { exact: true }).waitFor();
    const requestedLatest = page.waitForRequest((r) => r.url().includes("/footage/chunk?"));
    await page.getByRole("button", { name: "Watch the Video" }).click();
    assert.equal(Number(new URL((await requestedLatest).url()).searchParams.get("at")), early.moments[0].at);
    await page.getByRole("link", { name: "Back to this case" }).click();
    await presence.getByText("45 sec", { exact: true }).waitFor();
    await page.getByText("See the Case Timeline", { exact: true }).click();
    await page.getByText("Carried toward the sink", { exact: true }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Wren", exact: true }).count(), 0);
    await page.getByRole("heading", { name: "Looks like Wren", exact: true }).waitFor();
    assert(guesses.some((url) => url.includes("/visit-101/guess")));
    assert.equal((await week()).visits.find((v) => v.id === "visit-101").resident, null);
    await audit(page, `${size}-02-case-evidence`);

    const target = (await week()).visits.find((v) => v.id === "visit-101").claims.find((c) => c.kind === "use");
    const chunk = page.waitForRequest((r) => r.url().includes("/footage/chunk?"));
    await page.getByRole("link", { name: "Watch footage before: Possible use at the stove" }).click();
    const start = Number(new URL((await chunk).url()).searchParams.get("at"));
    assert.equal(start, Date.parse(target.footage_at) / 1000);
    const camera = page.locator("video[data-active]");
    await camera.waitFor();
    const investigate = page.getByRole("button", { name: "Find this dish in earlier footage" });
    await page.waitForFunction(() => {
      const video = document.querySelector("video[data-active]");
      return video?.readyState >= 2 && !video.seeking;
    });
    await investigate.click();
    const canvas = page.getByRole("img", { name: "Paused kitchen frame" });
    await canvas.waitFor();
    assert.ok(await camera.evaluate((v) => v.paused));
    const r = await canvas.boundingBox();
    assert.ok(r);
    if (mobile) {
      const cdp = await context.newCDPSession(page);
      await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: r.x + r.width * 0.3, y: r.y + r.height * 0.28 }] });
      await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: r.x + r.width * 0.54, y: r.y + r.height * 0.56 }] });
      await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    } else {
      await page.getByText("Enter box coordinates", { exact: true }).click();
      for (const [label, value] of [["Left", "30"], ["Top", "28"], ["Width", "24"], ["Height", "28"]])
        await page.getByRole("spinbutton", { name: `${label} percent` }).fill(value);
    }
    await page.locator(".dish-selection-outline").waitFor();
    await audit(page, `${size}-03-box-selection`, false);
    const body = await waitForWrite(page, "/investigations", () =>
      page.getByRole("button", { name: "Find earlier sightings" }).click());
    assert.ok(Math.abs(start - body.at) < 0.15, `Expected paused time ${start}, received ${body.at}`);
    [0.30, 0.28, 0.24, 0.28].forEach((value, index) => {
      assert.ok(Math.abs(body.box[index] - value) < 0.025, JSON.stringify(body.box));
    });
    await page.getByText("Parts of the search have gaps in the recording.").waitFor();
    const sighting = page.getByRole("button", { name: /Possible sighting · prep table/ });
    await audit(page, `${size}-04-search-results`);
    const jump = page.waitForRequest((r) => r.url().includes("/footage/chunk?"));
    await sighting.click();
    assert.ok(Math.abs(Number(new URL((await jump).url()).searchParams.get("at")) - (body.at - 20)) < 0.15);
    await page.getByRole("link", { name: "Back to this case", exact: true }).click();
    await page.getByRole("heading", { name: "Pan and pot", exact: true }).waitFor();
    assert.equal(new URL(page.url()).searchParams.get("dish"), "101");

    await page.getByRole("button", { name: "Only some of these" }).click();
    await page.getByLabel("Who used the pan?").selectOption("2");
    if (mobile) await page.getByLabel("Who used the pot?").selectOption("3");
    await audit(page, `${size}-05-split-visit`, false);
    const split = await waitForWrite(page, "/visits/visit-101/split", () =>
      page.getByRole("button", { name: "Save item names" }).click());
    assert.deepEqual(split.items, [
      { dish_id: 101, resident_id: 2, basis: "evidence" },
      { dish_id: 102, resident_id: mobile ? 3 : null, basis: "firsthand" },
    ]);
    await page.locator(".answer-receipt").waitFor({ state: "hidden" });
    const after = await week();
    assert.equal(after.dishes.find((dish) => dish.id === 101).resident.name, "Wren");
    assert.equal(after.dishes.find((dish) => dish.id === 102).resident?.name ?? null, mobile ? "Nico" : null);

    if (mobile) {
      const named = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
      const wren = await named.newPage();
      await signIn(wren, "wren");
      // Me is the header button on phones.
      await wren.locator("a.navbar-me").click();
      const pan = wren.locator('article[data-dish-id="dish-101"]');
      await pan.getByRole("button", { name: "That wasn’t me" }).click();
      await wren.getByLabel("What happened?").fill("I saw Nico move this, but didn’t use it myself.");
      await waitForWrite(wren, "/dishes/101/dispute", () => wren.getByRole("button", { name: "Send dispute" }).click());
      const dispute = await week("wren");
      assert.equal(dispute.dishes.find((dish) => dish.id === 101).dispute.state, "open");
      assert.equal(dispute.dishes.find((dish) => dish.id === 102).dispute, null);
      assert.equal(dispute.standings.find((row) => row.name === "Nico").points,
        after.standings.find((row) => row.name === "Nico").points);
      // The timeline sits behind its own row on a dish case.
      await pan.getByText("See the Case Timeline", { exact: true }).click();
      await pan.getByRole("link", { name: "Watch footage before: Possible use at the stove" }).click();
      await wren.getByRole("link", { name: "Back to this case" }).click();
      await wren.getByRole("heading", { name: "Dish case" }).waitFor();
      await wren.locator('article[data-dish-id="dish-101"]').waitFor();
      await named.close();
    } else {
      const pot = page.locator('article[data-dish-id="dish-102"]');
      await pot.getByRole("button", { name: "I recognize who used it" }).click();
      const name = await waitForWrite(page, "/dishes/102/name", () =>
        page.getByRole("dialog").getByRole("button", { name: "Nico", exact: true }).click());
      assert.deepEqual(name, { resident_id: 3, basis: "firsthand" });
      assert.equal((await week()).dishes.find((dish) => dish.id === 102).resident?.name, "Nico");
    }

    await control({ reset: true });
    await page.goto(`${origin}/name?mock=1`);
    await page.getByRole("button", { name: "I only see who moved it" }).click();
    await page.getByRole("heading", { name: "Help check the last case?" }).waitFor();
    assert.equal((await week()).dishes.find((dish) => dish.id === 101).resident, null);
    const prompt = await waitForWrite(page, "/visits/visit-101/learning-prompt", () =>
      page.getByRole("button", { name: "See the question" }).click());
    assert.deepEqual(prompt, {});
    await page.getByRole("heading", { name: "Do these photos show the same dish?" }).waitFor();
    await audit(page, `${size}-06-case-feedback`);
    const learning = await waitForWrite(page, "/learning/20/answer", () =>
      page.locator(".case-feedback").getByRole("button", { name: "Yes", exact: true }).click());
    assert.deepEqual(learning, { answer: "same", visit_id: "visit-101" });
    await page.getByText("Feedback saved. Your answer doesn’t change points.").waitFor();
    await page.locator(".case-feedback").getByRole("button", { name: "Done", exact: true }).click();
    await page.getByRole("button", { name: "Something’s Off" }).click();
    await waitForWrite(page, "/visits/visit-103/verdict", () =>
      page.getByRole("button", { name: "Not a Dish", exact: true }).click());
    await page.locator(".case-feedback").getByText("Dinner plate", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Skip feedback", exact: true }).click();
    assert.equal(await page.locator(".case-feedback").count(), 0);

    await control({ reset: true, coverage: "paused", empty: true });
    await page.goto(`${origin}/?mock=1`);
    await page.getByText("Dish detection is paused", { exact: true }).waitFor();
    await page.getByRole("heading", { name: "Kitchen’s clear" }).waitFor();
    assert.equal(await page.locator(".naming-row").count(), 0, "nothing to name while the queue is empty");
    await audit(page, `${size}-07-paused-coverage`);
    await control({ coverage: "unknown" });
    await page.reload();
    await page.getByRole("heading", { name: "Kitchen’s clear" }).waitFor();
    assert.equal(
      await page.getByText("Dish detection is paused", { exact: true }).count(),
      0,
      "only a paused camera shows the banner",
    );
    await control({ coverage: "ready" });
    await page.reload();
    await page.getByRole("heading", { name: "Kitchen’s clear" }).waitFor();
    assert.equal(await page.getByText("Dish detection is paused", { exact: true }).count(), 0);

    await control({ reset: true, stillHere: true });
    await page.goto(`${origin}/dish?id=101&mock=1`);
    await page.locator(".dish-status").getByText("Still here", { exact: true }).waitFor();
    const notDish = page.getByRole("button", { name: "Not a Dish", exact: true });
    await context.setOffline(true);
    await page.waitForFunction(() => [...document.querySelectorAll(".dish-page button")]
      .some((button) => button.textContent.trim() === "Not a Dish" && button.disabled));
    await context.setOffline(false);
    assert.deepEqual(await waitForWrite(page, "/dishes/101/verdict", () => notDish.click()), { verdict: "not_dish" });
    await page.waitForURL(`${origin}/?mock=1`);
    assert.ok(!(await week("wren")).cleanup_items.some((card) => card.id === 101));
    assert.deepEqual(errors, []);
    await context.close();
    console.log(`PASS ${size} coverage, cleanup, claims, guess, investigation, split and feedback`);
  }
} catch (error) {
  console.error(error);
  throw error;
} finally {
  await writeFile(`${output}/house-audit-browser-report.json`, JSON.stringify(checks, null, 2) + "\n");
  await browser.close();
}
