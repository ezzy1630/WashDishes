// Run with external tooling; see README. All output and browser profiles live in scratch.
import { createRequire } from "node:module";
import { mkdir, writeFile, readFile } from "node:fs/promises";
import assert from "node:assert/strict";
import { inspectLayout } from "./layout.mjs";
const scratch =
  process.env.DISHWATCH_SCRATCH ||
  "/Volumes/Neural/dishwatch-scratch/houseleague/laneC";
const output = process.env.DISHWATCH_OUTPUT || scratch;
const require = createRequire(`${scratch}/tooling/package.json`);
const { chromium } = require("playwright-core");
const { default: AxeBuilder } = await import(
  `${scratch}/tooling/node_modules/@axe-core/playwright/dist/index.mjs`
);
const origin = process.env.MOCK_ORIGIN || "http://127.0.0.1:4317";
await mkdir(`${output}/screenshots`, { recursive: true });
await mkdir(`${output}/tmp`, { recursive: true });
process.env.TMPDIR = `${output}/tmp`;
const browser = await chromium.launch({
  executablePath:
    process.env.CHROME_EXECUTABLE || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  headless: true,
  args: ["--disable-background-networking"],
});
const issues = [],
  checks = [],
  shots = [],
  layouts = [];
const control = async (body) => {
  const r = await fetch(`${origin}/dev/control`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  assert.equal(r.status, 200);
};
async function check(name, run) {
  await run();
  checks.push(name);
  console.log(`PASS ${name}`);
}
function observe(page) {
  page.on("pageerror", (e) => issues.push(e.message));
  page.on("console", (m) => {
    if (
      m.type() === "error" &&
      !m.text().includes("503") &&
      !m.text().includes("400") &&
      !m.text().includes("409") &&
      // The hiccup and unlinked-account checks provoke these on purpose.
      !m.text().includes("429") &&
      !m.text().includes("403") &&
      !m.location().url.includes("/dev/photos/missing.jpg")
    )
      issues.push(m.text());
  });
}
async function signedIn(page, slug = "ezzy") {
  await page.goto(`${origin}/?mock=1`);
  await page.getByLabel("Your name").fill(slug);
  await page.getByLabel("Password", { exact: true }).fill("house-demo");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor();
}
const wide = (page) => (page.viewportSize()?.width ?? 0) >= 900;
/** Tabs by their label; the Dishes tab may also carry a count badge. */
const tabNamed = (page, label) => page.locator(".tab").filter({ has: page.locator(".tab-label", { hasText: new RegExp(`^${label}$`) }) });
/** The phone header also provides a shortcut to the Me tab. */
async function openMe(page) {
  if (wide(page)) await tabNamed(page, "Me").click();
  else {
    // Pushed screens show Back instead of Me, so return to a tab first like a resident would.
    if (!(await page.locator("a.navbar-me").count())) await tabNamed(page, "Dishes").click();
    await page.locator("a.navbar-me").click();
  }
  await page.locator(".mine-page").waitFor();
}
async function navigation(page, label) {
  // Past weeks is pushed from its row on League; the rest are tabs.
  if (label === "Past weeks") {
    await tabNamed(page, "League").click();
    await page.locator("#main h1").waitFor();
    await page.getByRole("link", { name: "Past Weeks" }).click();
    await page.locator(".past-page").waitFor();
    return;
  }
  if (label === "My dishes" || label === "Me") {
    await openMe(page);
    return;
  }
  // Naming is pushed from its row on Dishes once something needs a name.
  if (label === "Name dishes") {
    await tabNamed(page, "Dishes").click();
    await page.locator("#main h1").waitFor();
    await page.locator(".naming-row").click();
    await page.locator("#main h1").waitFor();
    return;
  }
  const tab = { "This week": "Dishes", Footage: "Camera" }[label] || label;
  await tabNamed(page, tab).click();
  await page.locator("#main h1").waitFor();
}
async function nameResident(page, name) {
  const someoneElse = page.locator("article.naming").getByRole("button", { name: "Someone else", exact: true });
  await someoneElse.waitFor({ timeout: 600 }).catch(() => {});
  const suggested = await someoneElse.count();
  if (suggested) await someoneElse.click();
  await page.locator(suggested ? "dialog[open]" : "article.naming").getByRole("button", { name, exact: true }).click();
}
async function openDish(page, title) {
  await page.locator(".mine-page .dish-row").filter({ hasText: title }).first().click();
  await page.locator(".dish-page").waitFor();
}
async function signOutVia(page) {
  await navigation(page, "My dishes");
  await page.getByRole("button", { name: "Sign Out", exact: true }).click();
  await page.getByLabel("Your name").waitFor();
}
/** The League sheet is the only place the close time is written. */
async function howItWorksText(page) {
  await page.getByRole("button", { name: "How It Works", exact: true }).click();
  const sheet = page.getByRole("dialog", { name: "How it works" });
  await sheet.waitFor();
  const text = await sheet.innerText();
  await page.keyboard.press("Escape");
  await sheet.waitFor({ state: "hidden" });
  return text;
}
/** Not a dish, It's clean and Same as another live in one sheet. */
async function moreAnswer(page, label) {
  await page.getByRole("button", { name: "Something’s Off", exact: true }).click();
  await page.getByRole("button", { name: label, exact: true }).click();
}
async function capture(page, name, size, theme) {
  await page.evaluate(() => document.fonts.ready);
  // Entrances and slides are mid-fade for a moment; check the screen they settle on.
  await page.evaluate(() =>
    Promise.all(
      document
        .getAnimations()
        .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
        .map((a) => a.finished.catch(() => {})),
    ),
  );
  await captureImages(page, name, size, theme);
}
async function captureImages(page, name, size, theme) {
  // Lazy images outside the scroll viewport (inside sheets, behind the photo
  // viewer) never start loading by themselves; screenshots need them complete.
  await page.evaluate(() =>
    document.querySelectorAll('img[loading="lazy"]').forEach((img) => {
      if (!img.closest("details:not([open])")) img.loading = "eager";
    }),
  );
  await page.locator("img").evaluateAll((imgs) =>
    Promise.all(
      imgs
        .filter((img) => !img.closest("details:not([open])"))
        .map((img) =>
          img.complete
            ? null
            : new Promise((resolve) => {
                img.onload = resolve;
                img.onerror = resolve;
              }),
        ),
    ),
  );
  await page
    .locator("img")
    .evaluateAll((imgs) =>
      Promise.all(
        imgs
          .filter((img) => !img.closest("details:not([open])"))
          .map((img) => img.decode().catch(() => {})),
      ),
    );
  await page.evaluate(async () => {
    for (const img of document.querySelectorAll("img")) {
      if (img.closest("details:not([open])")) continue;
      img.scrollIntoView();
      await new Promise(requestAnimationFrame);
    }
    window.scrollTo(0, 0);
    await new Promise(requestAnimationFrame);
    await new Promise(requestAnimationFrame);
  });
  if (name === "filmstrip-zoom") {
    const dialog = await page.locator("dialog[open]").evaluate((el) => ({
      scrollHeight: el.scrollHeight,
      clientHeight: el.clientHeight,
      closeTop: el.querySelector("button").getBoundingClientRect().top,
    }));
    assert.equal(
      dialog.scrollHeight,
      dialog.clientHeight,
      "zoom scroll stays inside its image viewport",
    );
    assert.ok(dialog.closeTop >= 0, "zoom Close stays on screen");
  }
  const layout = await inspectLayout(page);
  assert.ok(
    layout.scrollWidth <= layout.clientWidth,
    `${name} ${size} ${theme}: document width ${JSON.stringify(layout)}`,
  );
  assert.deepEqual(
    layout.violations,
    [],
    `${name} ${size} ${theme}: content overflows its card`,
  );
  layouts.push({ screen: name, size, theme, ...layout });
  const small = await page
    .locator(
      "button:not(:disabled), nav a, a.row, .learning-panel a, input:not([type=range]), select, textarea, summary",
    )
    .evaluateAll((nodes) =>
      nodes
        .filter(
          (n) =>
            n.getBoundingClientRect().height > 0 &&
            n.getBoundingClientRect().height < 43.5,
        )
        .map(
          (n) =>
            `${n.tagName}: ${n.textContent?.slice(0, 50)} (${n.getBoundingClientRect().height})`,
        ),
    );
  assert.deepEqual(small, [], `${name}: touch targets`);
  const audit = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
    .analyze();
  assert.deepEqual(
    audit.violations.map((v) => ({
      id: v.id,
      nodes: v.nodes.map((n) => n.target),
    })),
    [],
    `${name} accessibility`,
  );
  const filename = `${output}/screenshots/${name}-${size}-${theme}.png`;
  await page.screenshot({
    path: filename,
    fullPage: !["filmstrip-zoom", "naming-suggestion-sheet"].includes(name) && !name.startsWith("gestures-"),
    animations: name.startsWith("gestures-") || name === "naming-suggestion-sheet" ? "disabled" : "allow",
  });
  shots.push(filename);
}
try {
  await check("touch gestures follow the finger, navigate, refresh and preview dishes", async () => {
    for (const theme of ["light", "dark"]) {
      await control({ reset: true, auditMode: true, halfPoints: true });
      const context = await browser.newContext({
        viewport: { width: 390, height: 844 },
        colorScheme: theme,
        reducedMotion: theme === "light" ? "no-preference" : "reduce",
        isMobile: true,
        hasTouch: true,
      });
      const page = await context.newPage();
      observe(page);
      try {
        const cdp = await context.newCDPSession(page);
        const touch = (type, x, y) => cdp.send("Input.dispatchTouchEvent", {
          type, touchPoints: x === undefined ? [] : [{ x, y }],
        });
        const drag = async (x, y, toX, toY) => {
          await touch("touchStart", x, y);
          await touch("touchMove", (x + toX) / 2, (y + toY) / 2);
          await touch("touchMove", toX, toY);
          await touch("touchEnd");
        };
        const route = (path) => page.waitForURL((url) => url.pathname === path);
        const main = page.locator("#main");
        const transform = () => main.evaluate((el) => getComputedStyle(el).transform);
        await signedIn(page);
        await capture(page, "gestures-tabs", "390x844", theme);
        assert.equal(await page.locator(".tab:visible").count(), 4);

        // An outward swipe on Dishes follows with resistance, then snaps home.
        await touch("touchStart", 140, 410);
        await touch("touchMove", 268, 412);
        if (theme === "light") {
          const x = await main.evaluate((el) => new DOMMatrix(getComputedStyle(el).transform).m41);
          assert.ok(x > 0 && x < 64, "the first tab rubber-bands");
        }
        await touch("touchEnd");
        await page.waitForFunction(() => getComputedStyle(document.querySelector("#main")).transform === "none");
        assert.equal(new URL(page.url()).pathname, "/");

        await touch("touchStart", 320, 410);
        await touch("touchMove", 165, 412);
        assert.equal(await transform(), theme === "light" ? "matrix(1, 0, 0, 1, -155, 0)" : "none");
        assert.equal(new URL(page.url()).pathname, "/", "route waits for release");
        await touch("touchEnd");
        await route("/league");
        await page.locator(".standing").filter({ hasText: "Wren" }).getByText("3½", { exact: true }).waitFor();
        await capture(page, "league-half-points", "390x844", theme);
        await drag(320, 410, 100, 414);
        await route("/footage");
        await drag(320, 410, 100, 414);
        await route("/mine");
        await drag(75, 410, 303, 414);
        await route("/footage");
        const stage = page.locator(".footage-stage");
        await stage.waitFor();
        const video = await stage.boundingBox();
        await drag(video.x + video.width * 0.8, video.y + 40, video.x + 10, video.y + 40);
        assert.equal(new URL(page.url()).pathname, "/footage", "video gestures stay in the player");

        const bar = await page.locator(".tabbar").boundingBox();
        const barY = bar.y + bar.height / 2;
        await touch("touchStart", bar.x + bar.width * 0.64, barY);
        await touch("touchMove", bar.x + bar.width * 0.37, barY);
        assert.equal(await page.locator(".tab-previewed").innerText(), "League");
        assert.equal(new URL(page.url()).pathname, "/footage", "tab drag waits for release");
        await touch("touchEnd");
        await route("/league");

        await drag(200, 640, 205, 260);
        await page.waitForFunction(() => scrollY > 40);
        assert.equal(new URL(page.url()).pathname, "/league", "vertical scrolling is native");
        await page.getByRole("button", { name: "How It Works", exact: true }).click();
        await capture(page, "gestures-sheet", "390x844", theme);
        await drag(325, 620, 96, 620);
        assert.equal(new URL(page.url()).pathname, "/league", "open sheets block route swipes");
        await page.locator(".sheet-close").click();
        await tabNamed(page, "Dishes").click();

        const refreshed = page.waitForRequest((request) => request.url().includes("/house/api/week"));
        await touch("touchStart", 196, 180);
        await touch("touchMove", 197, 310);
        await page.locator(".refresh-indicator").waitFor();
        await touch("touchEnd");
        await refreshed;
        await page.locator(".refresh-indicator").waitFor({ state: "hidden" });

        const dish = page.locator(".dish-row[data-dish-id='101']");
        const dishPreview = page.getByRole("dialog", { name: "Pan" });
        const box = await dish.boundingBox();
        await touch("touchStart", box.x + 60, box.y + 35);
        await touch("touchMove", box.x + 74, box.y + 35);
        await page.waitForTimeout(500);
        await touch("touchEnd");
        assert.equal(await dishPreview.count(), 0, "moving cancels the long press");
        await page.waitForFunction(() => getComputedStyle(document.querySelector("#main")).transform === "none");
        const holdDish = async () => {
          const box = await dish.boundingBox();
          await touch("touchStart", box.x + box.width / 2, box.y + box.height / 2);
          await dishPreview.waitFor();
          await touch("touchEnd");
        };
        await holdDish();
        assert.equal(new URL(page.url()).pathname, "/", "holding a dish doesn’t also open it");
        await capture(page, "gestures-preview", "390x844", theme);
        await context.setOffline(true);
        const wash = dishPreview.getByRole("button", { name: "I Washed It" });
        const notDish = dishPreview.getByRole("button", { name: "Not a Dish" });
        assert.ok(await wash.isDisabled(), "the preview disables washing offline");
        assert.ok(await notDish.isDisabled(), "the preview disables Not a Dish offline");
        await context.setOffline(false);
        await dishPreview.getByRole("button", { name: "Name Who Used It" }).click();
        const nameSheet = page.getByRole("dialog", { name: "Looks like Wren" });
        await nameSheet.getByRole("button", { name: "Confirm", exact: true }).waitFor();
        await dishPreview.waitFor({ state: "hidden" });
        await page.locator(".sheet-close").click();
        await nameSheet.waitFor({ state: "hidden" });
        await dish.tap();
        await route("/dish");
        await page.waitForFunction(() =>
          document.querySelector(".page-dish") && !document.documentElement.dataset.motion);
        await page.getByRole("button", { name: "Not a Dish", exact: true }).waitFor();
        await capture(page, "dish-cleanup", "390x844", theme);

        await drag(120, 420, 339, 420);
        assert.equal(new URL(page.url()).pathname, "/dish", "a pushed page only swipes back from the edge");
        await drag(10, 420, 233, 423);
        await route("/");
        await holdDish();
        const washed = page.waitForResponse((response) =>
          response.url().includes("/dishes/101/washed") && response.ok());
        await wash.click();
        await washed;
        await dish.getByText("Reported", { exact: true }).waitFor();
        await dishPreview.waitFor({ state: "hidden" });
        await control({ stillHere: true });
        await page.reload();
        await dish.getByText("Still here", { exact: true }).waitFor();
        await holdDish();
        const removed = page.waitForResponse((response) =>
          response.url().includes("/dishes/101/verdict") && response.ok());
        await notDish.click();
        assert.deepEqual((await removed).request().postDataJSON(), { verdict: "not_dish" });
        await dish.waitFor({ state: "detached" });
      } finally {
        await context.close();
      }
    }
  });
  for (const [width, height] of [
    [390, 844],
    [1280, 800],
  ])
    for (const theme of ["light", "dark"]) {
      await control({ reset: true });
      const context = await browser.newContext({
          viewport: { width, height },
          colorScheme: theme,
          reducedMotion: "reduce",
          isMobile: width < 600,
          hasTouch: width < 600,
        }),
        page = await context.newPage();
      observe(page);
      const size = `${width}x${height}`;
      await page.goto(`${origin}/?mock=1`);
      await page.getByLabel("Your name").fill("ezzy");
      await capture(page, "sign-in", size, theme);
      await page.goto(`${origin}/join?mock=1#demo-invite`);
      await capture(page, "join", size, theme);
      await signedIn(page);
      await capture(page, "now", size, theme);
      await navigation(page, "League");
      await capture(page, "league", size, theme);
      assert.equal(await page.locator(".page-heading p").innerText(), "Nov 2 – 8");
      assert.equal(
        await page.locator(".next-week .row-text").innerText(),
        "Wren\nOn track for next week · 7 pts, 4 ahead",
      );
      const tied = await page.evaluate(async () => {
        const { getWeek } = await import("/js/api.js");
        const { pickCopy } = await import("/js/pages/league-copy.js");
        const data = await getWeek();
        return pickCopy({
          ...data,
          rules: { ...data.rules, min_lead: 1 },
          pick: {
            resident_id: null,
            name: null,
            state: "tie",
            points: 4,
            lead: 0,
            needed_points: 0,
            needed_lead: 1,
            reason: "Tied for first · needs a 1-point lead",
          },
        });
      });
      assert.equal(tied.title, "It’s a tie at the top");
      assert.match(tied.detail, /Tied at 4 points\. Someone needs a 1-point lead\./);
      assert.deepEqual(
        await page.evaluate(async () => {
          const { weekRange } = await import("/js/pages/league-copy.js");
          return [
            weekRange("2026-11-02", "2026-11-09", "America/Los_Angeles"),
            weekRange("2026-10-26", "2026-11-02", "America/Los_Angeles"),
            weekRange("2026-12-28", "2027-01-04", "America/Los_Angeles"),
            weekRange("2026-03-02", "2026-03-09", "America/Los_Angeles"),
          ];
        }),
        ["Nov 2 – 8", "Oct 26 – Nov 1", "Dec 28 – Jan 3", "Mar 2 – 8"],
        "exclusive dates across month, year and DST boundaries",
      );
      // Every housemate is listed, including those still at zero points.
      assert.equal(await page.locator(".rankings li").count(), 10);
      assert.ok((await page.locator(".rankings").innerText()).includes("Theo"));
      for (const mode of ["pick", "override", "disabled"]) {
        await control({ dutyMode: mode });
        await page.evaluate(() => window.dispatchEvent(new Event("focus")));
        const paused = mode === "disabled";
        await page
          .locator(".league-duty")
          .getByText(paused ? "Kitchen duty is paused" : "You’re on kitchen duty this week", {
            exact: true,
          })
          .waitFor();
        assert.equal(
          await page.locator(".league-duty.personal-duty").count(),
          paused ? 0 : 1,
          "the viewer's own duty is marked only while duty runs",
        );
        assert.equal(
          paused ? await page.locator(".next-week").count() : await page.locator(".next-week .row-text").innerText(),
          paused ? 0 : "Wren\nOn track for next week · 7 pts, 4 ahead",
        );
        // Each way onto duty explains itself from the API's record.
        assert.equal(
          paused ? await page.locator(".duty-reason").count() : await page.locator(".duty-now .duty-reason").innerText(),
          { pick: "Most points the week of Oct 26", override: "Chosen by the house on Nov 2", disabled: 0 }[mode],
        );
        await capture(page, `duty-${mode}`, size, theme);
      }
      await control({ dutyMode: "carry" });
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page
        .locator(".league-duty")
        .getByText("You’re on kitchen duty this week", { exact: true })
        .waitFor();
      assert.equal(await page.locator(".next-week .row-text").innerText(), "Wren\nOn track for next week · 7 pts, 4 ahead");
      assert.equal(await page.locator(".duty-now .duty-reason").innerText(),
        "Most points the week of Oct 19; no clear lead since, so they stay on");

      assert.equal(
        await page.getByText("You’re on kitchen duty this week", { exact: true }).count(),
        1,
      );
      assert.equal(
        await page.getByText("On kitchen duty this week", { exact: true }).count(),
        0,
      );
      await capture(page, "league-on-duty", size, theme);
      const otherContext = await browser.newContext({
        viewport: { width, height },
        colorScheme: theme,
        reducedMotion: "reduce",
      });
      const otherPage = await otherContext.newPage();
      observe(otherPage);
      await signedIn(otherPage, "wren");
      await navigation(otherPage, "League");
      await otherPage
        .locator(".league-duty .duty-now")
        .getByText("On kitchen duty this week", { exact: true })
        .waitFor();
      assert.match(await otherPage.locator(".league-duty .duty-now .row-text").innerText(), /^Ezzy\n/);
      assert.equal(
        await otherPage.locator(".league-duty.personal-duty").count(),
        0,
        "another resident's view is not personal duty",
      );
      await capture(otherPage, "league-not-on-duty", size, theme);
      await otherContext.close();
      for (const task of ["present", "kind", "same", "identity", "missed"]) {
        await control({ reset: true, learningTask: task });
        await page.goto(`${origin}/help?mock=1`);
        await page.locator(".learning-card .learning-question h2").waitFor();
        await capture(page, `help-${task}`, size, theme);
        if (task === "missed") {
          const photo = page.locator(".learning-draw");
          const rect = await photo.boundingBox();
          await page.mouse.move(
            rect.x + rect.width * 0.2,
            rect.y + rect.height * 0.3,
          );
          await page.mouse.down();
          await page.mouse.move(
            rect.x + rect.width * 0.6,
            rect.y + rect.height * 0.7,
          );
          await page.mouse.up();
          await page
            .getByText("Adjust the box by number", { exact: true })
            .click();
          assert.equal(
            await page.getByLabel("Top percent", { exact: true }).inputValue(),
            "30",
            "coordinate fields reflect the drawn box",
          );
          await page.getByLabel("Left percent", { exact: true }).fill("20");
          await page.getByLabel("Width percent", { exact: true }).fill("30");
          await capture(page, "help-missed-box", size, theme);
          const saved = page.waitForRequest((r) =>
            r.url().endsWith("/learning/3/answer"),
          );
          await page
            .getByRole("button", { name: "Save", exact: true })
            .click();
          const payload = (await saved).postDataJSON();
          assert.equal(payload.answer, "box");
          assert.equal(payload.value.kind, "plate");
          assert.equal(payload.value.box[0], 0.2);
          assert.equal(payload.value.box[2], 0.3);
        } else {
          await page.locator(".learning-choice").first().click();
        }
        await page.getByRole("button", { name: "Undo", exact: true }).waitFor();
        if (task === "present") await capture(page, "help-undo", size, theme);
        await page.getByRole("button", { name: "Undo", exact: true }).click();
        await page
          .getByRole("button", { name: "Undo", exact: true })
          .waitFor({ state: "hidden" });
        assert.equal(
          await page.locator(".learning-question h2").innerText(),
          {
            present: "Is this a dish?",
            kind: "What is it?",
            same: "Is this the same dish?",
            identity: "Is this you?",
            missed: "Did the camera miss a dish?",
          }[task],
        );
      }
      for (const [state, heading] of [
        ["empty", "That’s all for now."],
        ["load-error", "Couldn’t load your questions"],
        ["missing", "Is this a dish?"],
      ]) {
        await control({ reset: true, learningState: state });
        await page.goto(`${origin}/help?mock=1`);
        await page
          .getByRole("heading", { name: heading, exact: true })
          .waitFor();
        if (state === "missing") {
          await page
            .getByText(
              "This photo is gone. Skip to the next question.",
              { exact: true },
            )
            .waitFor();
          assert.equal(
            await page.locator(".learning-choice:disabled").count(),
            2,
          );
          assert.equal(
            await page
              .getByRole("button", { name: "Not sure, skip", exact: true })
              .isEnabled(),
            true,
          );
        }
        await capture(page, `help-${state}`, size, theme);
        if (state === "load-error") {
          await control({ learningState: "cards" });
          await page
            .getByRole("button", { name: "Try again", exact: true })
            .click();
          await page
            .getByRole("heading", { name: "Is this a dish?", exact: true })
            .waitFor();
        }
      }
      await control({ reset: true, learningState: "error" });
      await page.goto(`${origin}/help?mock=1`);
      await page.getByRole("button", { name: "Yes", exact: true }).click();
      await page.getByRole("alert").filter({ hasText: "reach the kitchen" }).waitFor();
      await capture(page, "help-save-error", size, theme);
      assert.equal(
        await page.locator(".learning-question h2").innerText(),
        "Is this a dish?",
      );
      await control({ reset: true });
      await navigation(page, "Name dishes");
      await page
        .getByRole("button", { name: "The yellow box is in the wrong spot", exact: true })
        .click();
      await page
        .getByRole("heading", {
          name: "Did the camera miss a dish?",
          exact: true,
        })
        .waitFor();
      assert.equal(new URL(page.url()).pathname, "/help");
      const operator = await context.newPage();
      observe(operator);
      for (const state of ["cards", "conflict", "empty", "load-error"]) {
        await control({ reset: true, learningState: state });
        await operator.goto(`${origin}/dev/learning-operator.html`);
        await operator
          .getByRole("heading", { name: "Learning", exact: true })
          .waitFor();
        if (state === "load-error")
          await operator
            .getByRole("button", { name: "Retry", exact: true })
            .waitFor();
        else
          await operator
            .locator(".learning-panel .row-actions button")
            .first()
            .waitFor();
        await capture(operator, `operator-learning-${state}`, size, theme);
        if (state === "conflict") {
          await operator
            .getByRole("button", { name: "Use yes · resident 1", exact: true })
            .click();
          await operator
            .getByText("No learning runs yet.", { exact: true })
            .waitFor();
        }
        if (state === "load-error") {
          await control({ learningState: "empty" });
          await operator
            .getByRole("button", { name: "Retry", exact: true })
            .click();
          await operator
            .getByText("No learning runs yet.", { exact: true })
            .waitFor();
        }
      }
      await operator.close();
      await control({ reset: true });
      await navigation(page, "This week");
      await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor();

      await navigation(page, "Name dishes");
      await page
        .getByRole("heading", { name: "Who used these?" })
        .waitFor();
      await capture(page, "name-visits", size, theme);
      await nameResident(page, "Theo");
      await page.locator('article[data-dish-id="visit-103"]').waitFor();
      await capture(page, "naming-undo", size, theme);
      await page.getByRole("button", { name: "Undo", exact: true }).click();
      await page.locator('article[data-dish-id="visit-101"]').waitFor();
      const widths = await page
        .locator(".naming .arrival-photo")
        .evaluate((el) => {
          let container = el.parentElement;
          while (getComputedStyle(container).display === "contents")
            container = container.parentElement;
          return {
            photo: el.getBoundingClientRect().width,
            content: container.getBoundingClientRect().width,
          };
        });
      assert.ok(
        Math.round(widths.photo) >= Math.round(widths.content),
        "arrival grid fills at least the evidence content width",
      );

      // The alternative to confirming still offers every housemate alphabetically.
      await page.getByRole("button", { name: "Someone else", exact: true }).click();
      await page.getByRole("dialog").locator(".person-choice").first().waitFor();
      const offered = await page.getByRole("dialog").locator(".person-choice")
        .evaluateAll((choices) => choices.map((choice) => choice.getAttribute("aria-label")));
      await page.keyboard.press("Escape");
      await page.getByRole("dialog").waitFor({ state: "hidden" });
      assert.deepEqual(
        offered,
        [
          "Ari",
          "Ezzy",
          "Finn",
          "Jules",
          "Leo",
          "Milo",
          "Nico",
          "Remy",
          "Theo",
          "Wren",
        ],
      );
      await page.getByRole("button", { name: /^Open use photo from / }).first().click();
      const suggestionSheet = page.getByRole("dialog", { name: "Looks like Wren" });
      await suggestionSheet.locator("img").first().evaluate((img) => img.decode());
      await capture(page, "naming-suggestion-sheet", size, theme);
      await context.setOffline(true);
      assert(await suggestionSheet.getByRole("button", { name: "Confirm", exact: true }).isDisabled());
      assert(await suggestionSheet.getByRole("button", { name: "Someone else", exact: true }).isDisabled());
      await context.setOffline(false);
      await page.keyboard.press("Escape");
      await suggestionSheet.waitFor({ state: "hidden" });
      async function assertImageRatios() {
        const sizes = await page
          .locator(".naming .photo img")
          .evaluateAll((imgs) =>
            imgs.map((img) => {
              const box = img.closest(".photo").getBoundingClientRect();
              return {
                width: img.naturalWidth,
                height: img.naturalHeight,
                declaredWidth: Number(img.getAttribute("width")),
                declaredHeight: Number(img.getAttribute("height")),
                ratio: box.width / box.height,
              };
            }),
          );
        for (const image of sizes) {
          assert.equal(image.declaredWidth, image.width);
          assert.equal(image.declaredHeight, image.height);
          assert.ok(
            Math.abs(image.ratio - image.width / image.height) < 0.01,
            "box reserves actual JPEG ratio",
          );
        }
        return sizes;
      }
      const dimensions = await assertImageRatios();
      const strip = page.locator(".naming .photo img").first();
      assert.match(await strip.getAttribute("src"), /101-strip\.jpg$/);
      assert.equal(dimensions[0].width, 1080, "production chronological evidence renderer");
      // Font metrics change the height of wrapped captions across platforms.
      assert.ok(dimensions[0].height > dimensions[0].width, "multi-panel portrait filmstrip");
      await page
        .getByRole("button", { name: /Enlarge.*saved case photos/ })
        .click();
      await page.locator("dialog[open]").waitFor();
      assert.equal(
        await page
          .locator(".zoom-scroll img")
          .evaluate((img) => Math.round(img.getBoundingClientRect().width)),
        await page.locator(".zoom-scroll").evaluate((el) => el.clientWidth),
        "photos open fitted to the screen",
      );
      for (const step of [1, 2])
        await page.getByRole("button", { name: "Zoom in", exact: true }).click();
      await page.locator(".zoom-scroll").evaluate((el) => {
        el.scrollTop = 600;
      });
      assert.ok(
        await page.locator(".zoom-scroll").evaluate((el) => el.scrollTop > 0),
      );
      await capture(page, "filmstrip-zoom", size, theme);
      await page.keyboard.press("Escape");

      await moreAnswer(page, "Same as Another");
      await capture(page, "duplicate-picker", size, theme);
      await page.keyboard.press("Escape");
      assert.equal(await page.locator(".reviewed-visits .row-value").first().innerText(), "5");
      await page.getByText("Reviewed This Week", { exact: true }).click();
      await page
        .getByText("Marked not a dish by Milo", { exact: true })
        .waitFor();
      await capture(page, "reviewed-visits", size, theme);
      await nameResident(page, "Theo");
      await page
        .getByRole("heading", { name: "Dinner plate", exact: true })
        .waitFor();
      await page
        .getByText(/^The camera missed the dish being put down\. Use firsthand knowledge if you saw it happen\./)
        .waitFor();
      await capture(page, "arrival-not-recorded", size, theme);
      const short = await assertImageRatios();
      assert.match(await page.locator(".naming .photo img").first().getAttribute("src"), /103-strip\.jpg$/);
      assert.equal(short[0].width, 1080);
      assert.ok(short[0].height < dimensions[0].height, "shorter already-present filmstrip");
      await navigation(page, "My dishes");
      await capture(page, "my-dishes", size, theme);
      await navigation(page, "Past weeks");
      await capture(page, "past-weeks", size, theme);
      assert.deepEqual(
        await page.locator(".past-page .row-label").allTextContents(),
        ["Nov 2 – 8", "Oct 26 – Nov 1", "Oct 19 – 25"],
      );
      await page.getByRole("link", { name: /Oct 26/ }).click();
      await page.getByText("Top score is 2. It takes 4 points and a 2-point lead.").waitFor();
      await page.locator(".past-detail h1").filter({ hasText: "Oct 26 – Nov 1" }).waitFor();
      await capture(page, "no-pick", size, theme);
      await navigation(page, "This week");
      await control({ offline: true });
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page
        .getByText("Can’t reach the kitchen right now", { exact: true })
        .waitFor();
      await capture(page, "offline", size, theme);
      await control({ offline: false });
      await page.getByRole("button", { name: "Try again" }).click();
      await page
        .getByText("Can’t reach the kitchen right now", { exact: true })
        .waitFor({ state: "hidden" });
      await context.close();
      console.log(`PASS screenshots ${size} ${theme}`);
    }
  await control({ reset: true });
  const context = await browser.newContext({
      viewport: { width: 390, height: 844 },
      isMobile: true,
      hasTouch: true,
    }),
    page = await context.newPage();
  observe(page);
  await check(
    "close time follows the API, including a different weekday and minute",
    async () => {
      await control({ closesAt: "2026-11-10T15:30:00-08:00" });
      await signedIn(page);
      await navigation(page, "League");
      assert.match(
        await howItWorksText(page),
        /this one closes Tue 3:30 PM\./,
        "the sheet states the API's close instant",
      );
      await control({ closesAt: null });
      const refreshed = page.waitForResponse((r) =>
        r.url().includes("/house/api/week"),
      );
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await refreshed;
      assert.match(await howItWorksText(page), /this one closes Mon 12 PM\./);
      await signOutVia(page);
    },
  );
  await check(
    "sign-in uses a private name input and generic errors",
    async () => {
      await page.goto(`${origin}/?mock=1`);
      await page.getByLabel("Your name").fill("ezzy");
      assert.equal(await page.locator("select").count(), 0);
      await page.getByLabel("Your name").fill("unknown-person");
      await page.getByLabel("Password", { exact: true }).fill("house-demo");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page
        .getByRole("alert")
        .filter({ hasText: "didn’t match" })
        .waitFor();
      await page.getByLabel("Your name").fill("EZZY");
      await page.getByLabel("Password", { exact: true }).fill("wrong");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page
        .getByRole("alert")
        .filter({ hasText: "didn’t match" })
        .waitFor();
      await page.getByLabel("Password", { exact: true }).fill("house-demo");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page
        .getByRole("heading", { name: "Dishes", exact: true })
        .waitFor();
    },
  );
  await check(
    "Undo sends no name; a refused save restores the visit and explains failure",
    async () => {
      await navigation(page, "Name dishes");
      let writes = 0;
      await page.route("**/house/api/visits/*/name", (route) => {
        writes++;
        return route.fulfill({
          status: 409,
          contentType: "application/json",
          body: JSON.stringify({
            detail: "Already named — refresh before naming again.",
          }),
        });
      });
      await nameResident(page, "Theo");
      await page.getByRole("button", { name: "Undo", exact: true }).click();
      assert.equal(writes, 0);
      await page.locator('article[data-dish-id="visit-101"]').waitFor();
      await nameResident(page, "Theo");
      await page.locator(".answer-error").waitFor();
      assert.equal(writes, 1);
      await page.locator('article[data-dish-id="visit-101"]').waitFor();
      assert.match(
        await page.locator(".answer-error").innerText(),
        /answer not saved.*Already named/,
      );
      await page.getByRole("button", { name: "Dismiss", exact: true }).click();
      await page.unroute("**/house/api/visits/*/name");
    },
  );
  await check(
    "visit guess is unconfirmed; confirm names all dishes; next visit; skip",
    async () => {
      await navigation(page, "Name dishes");
      const before = await page.evaluate(() =>
        fetch("/house/api/week", {
          headers: { Authorization: "Bearer mock:ezzy" },
        }).then((r) => r.json()),
      );
      assert.equal(before.visits[0].resident, null);
      assert.equal(before.unnamed_count, 3);
      await page.getByRole("heading", { name: "Looks like Wren", exact: true }).waitFor();
      const write = page.waitForRequest((request) => request.url().endsWith("/visits/visit-101/name") && request.method() === "POST");
      await page.getByRole("button", { name: "Confirm", exact: true }).click();
      assert.deepEqual((await write).postDataJSON(), { resident_id: 2, basis: "evidence", suggestion_id: 1 });
      await page.locator('article[data-dish-id="visit-103"]').waitFor();
      await page.locator(".answer-receipt").waitFor({ state: "hidden" });
      const after = await page.evaluate(() =>
        fetch("/house/api/week", {
          headers: { Authorization: "Bearer mock:ezzy" },
        }).then((r) => r.json()),
      );
      assert.equal(after.unnamed_count, 1);
      assert.equal(
        after.dishes.filter(
          (d) => [101, 102].includes(d.id) && d.resident?.name === "Wren",
        ).length,
        2,
      );
      await page.getByRole("button", { name: "Can’t Tell" }).click();
      await page.getByRole("heading", { name: "That’s the round" }).waitFor();
      await page
        .locator(".answer-receipt")
        .first()
        .waitFor({ state: "hidden" });
      await page
        .getByRole("button", { name: "Look at the skipped ones again" })
        .click();
      await nameResident(page, "Theo");
      await page
        .getByRole("heading", { name: "You’re all caught up" })
        .waitFor();
      await page
        .locator(".answer-receipt")
        .first()
        .waitFor({ state: "hidden" });
    },
  );
  await check(
    "four verdicts update the visit; duplicate links another; cant-tell stays uncounted",
    async () => {
      await control({ reset: true });
      await page.goto(`${origin}/name?mock=1`);
      await page
        .getByRole("heading", { name: "Who used these?" })
        .waitFor();
      await moreAnswer(page, "Not a Dish");
      await page.locator('article[data-dish-id="visit-103"]').waitFor();
      await moreAnswer(page, "It’s Clean");
      await page
        .getByRole("heading", { name: "You’re all caught up" })
        .waitFor();
      await page
        .locator(".answer-receipt")
        .first()
        .waitFor({ state: "hidden" });
      assert.equal(await page.locator(".reviewed-visits .row-value").first().innerText(), "7");
      await page.getByText("Reviewed This Week", { exact: true }).click();
      await page
        .getByText("Marked not a dish by Ezzy", { exact: true })
        .waitFor();
      await page.getByText("Marked clean by Ezzy", { exact: true }).waitFor();
      let data = await page.evaluate(() =>
        fetch("/house/api/week", {
          headers: { Authorization: "Bearer mock:ezzy" },
        }).then((r) => r.json()),
      );
      assert.equal(data.unreviewed_count, 0);
      assert.equal(
        data.visits.some((v) => v.id === "visit-101"),
        false,
      );
      assert.equal(
        data.verdicts.find((v) => v.visit_id === "visit-101").kind,
        "not_dish",
      );
      await control({ reset: true });
      await page.reload();
      await moreAnswer(page, "Same as Another");
      assert.equal(await page.locator(".duplicate-choice").count(), 5);
      await page.getByRole("button", { name: /Dinner plate/ }).click();
      await page.locator('article[data-dish-id="visit-103"]').waitFor();
      await page
        .getByRole("button", { name: "Can’t Tell", exact: true })
        .click();
      await page.getByRole("heading", { name: "That’s the round" }).waitFor();
      await page
        .locator(".answer-receipt")
        .first()
        .waitFor({ state: "hidden" });
      data = await page.evaluate(() =>
        fetch("/house/api/week", {
          headers: { Authorization: "Bearer mock:ezzy" },
        }).then((r) => r.json()),
      );
      assert.equal(
        data.verdicts.find((v) => v.visit_id === "visit-101").kind,
        "duplicate",
      );
      assert.equal(
        data.visits.find((v) => v.id === "visit-103").verdict.kind,
        "cant_tell",
      );
      assert.equal(data.unreviewed_count, 1);
      assert.equal(data.standings.find((s) => s.name === "Ezzy").points, 2);
      await control({ reset: true });
      await page.reload();
      await navigation(page, "My dishes");
    },
  );
  await check(
    "phone pinch and zoom controls resize and pan the two-column arrival grid",
    async () => {
      await navigation(page, "Name dishes");
      await page
        .getByRole("button", { name: /Enlarge.*saved case photos/ })
        .click();
      const viewport = page.locator(".zoom-scroll"),
        img = page.locator(".zoom-scroll img");
      const fitted = await img.evaluate((el) => el.width);
      await page.getByRole("button", { name: "Zoom in", exact: true }).click();
      assert.equal(await img.evaluate((el) => el.width), Math.round(fitted * 1.5));
      await page.keyboard.press("Escape");
      await page
        .getByRole("button", { name: /Enlarge.*saved case photos/ })
        .click();
      const rect = await viewport.boundingBox(),
        cdp = await context.newCDPSession(page),
        y = rect.y + 50;
      await cdp.send("Input.dispatchTouchEvent", {
        type: "touchStart",
        touchPoints: [
          { x: rect.x + 50, y },
          { x: rect.x + 140, y },
        ],
      });
      await cdp.send("Input.dispatchTouchEvent", {
        type: "touchMove",
        touchPoints: [
          { x: rect.x + 20, y },
          { x: rect.x + 200, y },
        ],
      });
      await cdp.send("Input.dispatchTouchEvent", {
        type: "touchEnd",
        touchPoints: [],
      });
      assert.ok(
        (await img.evaluate((el) => el.width)) > fitted,
        "two-finger pinch enlarges the image",
      );
      await page.keyboard.press("Escape");
      await navigation(page, "My dishes");
    },
  );
  await check("photo zoom and Escape return focus", async () => {
    await navigation(page, "My dishes");
    await page.locator(".mine-dishes .dish-row").first().click();
    await page.getByText("See Arrival Photos", { exact: true }).click();
    const enlarge = page
      .getByRole("button", { name: /Enlarge.*evidence/ })
      .first();
    await enlarge.click();
    await page.locator("dialog[open]").waitFor();
    await page.keyboard.press("Escape");
    await page.locator("dialog[open]").waitFor({ state: "hidden" });
    assert.equal(
      await enlarge.evaluate((el) => document.activeElement === el),
      true,
    );
  });
  await check(
    "dispute persists a typed note; another resident settles it",
    async () => {
      await page.getByRole("button", { name: "That wasn’t me" }).click();
      await page
        .getByLabel("What happened?")
        .fill("I carried it to the sink, but didn’t use it.");
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page.waitForTimeout(150);
      assert.equal(
        await page.getByLabel("What happened?").inputValue(),
        "I carried it to the sink, but didn’t use it.",
      );
      // A deferred background render must not discard a rejected dispute's draft or error.
      await page.route("**/house/api/week*", async (route) => {
        const response = await route.fetch();
        const data = await response.json();
        data.unnamed_count += 1;
        await route.fulfill({ response, json: data });
      });
      const refresh = page.waitForResponse((r) => r.url().includes("/house/api/week"));
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await refresh;
      let attempts = 0;
      await page.route("**/house/api/visits/*/dispute", async (route) => {
        attempts++;
        await new Promise((resolve) => setTimeout(resolve, 100));
        if (attempts <= 2) return route.fulfill({
          status: attempts === 1 ? 409 : 503,
          contentType: "application/json",
          body: JSON.stringify({ detail: "The record changed. Try again." }),
        });
        return route.continue();
      });
      for (let attempt = 0; attempt < 2; attempt++) {
        await page.getByRole("button", { name: "Send dispute" }).click();
        await page.locator("dialog[open] .form-error").filter({ hasText: "Your note is still here" }).waitFor();
        assert.equal(await page.getByLabel("What happened?").inputValue(),
          "I carried it to the sink, but didn’t use it.");
      }
      await capture(page, "dispute-save-error", "390x844", "light");
      await page.unroute("**/house/api/week*");
      await page.getByRole("button", { name: "Send dispute" }).click();
      await page
        .getByText(
          "The points are paused until a housemate who knows settles it.",
        )
        .waitFor();
      await page.getByRole("heading", { name: "You said this wasn’t you" }).waitFor();
      assert.equal(await page.getByRole("button", { name: /^That Wasn’t Me$|^It Was |^Not Ezzy$/ }).count(), 0);
      await navigation(page, "My dishes");
      await openDish(page, "Did Nico use this?");
      await page.getByRole("heading", { name: "Nico says it wasn’t them" }).waitFor();
      const cleared = page.waitForResponse((r) => r.url().endsWith("/settle"));
      await page.getByRole("button", { name: "Not Nico", exact: true }).click();
      assert.deepEqual((await cleared).request().postDataJSON(), { decision: "not_them" });
      await page.locator(".dispute-card").waitFor({ state: "detached" });
      await page.getByText("No one’s named yet", { exact: true }).waitFor();
      await navigation(page, "My dishes");
      assert.equal(await page.locator(".settlement-list").count(), 0);
      await signOutVia(page);
      await signedIn(page, "finn");
      assert.equal(await tabNamed(page, "Dishes").locator(".tab-badge").innerText(), "1");
      await navigation(page, "My dishes");
      await openDish(page, "Did Ezzy use this?");
      const upheld = page.waitForResponse((r) => r.url().endsWith("/settle"));
      await page.getByRole("button", { name: "It Was Ezzy", exact: true }).click();
      assert.deepEqual((await upheld).request().postDataJSON(), { decision: "them" });
      await page.getByText("Settled: Ezzy used it", { exact: true }).waitFor();
      await navigation(page, "My dishes");
      assert.equal(await page.locator(".settlement-list").count(), 0);
    },
  );
  await check(
    "expired and incomplete invite; mismatch; join and reset auto sign-in",
    async () => {
      await signOutVia(page);
      await page.goto(`${origin}/join?mock=1`);
      await page
        .getByRole("heading", { name: "This link is incomplete" })
        .waitFor();
      await page.goto(`${origin}/join?mock=1#expired`);
      await page.getByLabel("New password").fill("new-house-password");
      await page.getByLabel("Confirm password").fill("new-house-password");
      await page
        .getByRole("button", { name: "Set password & come in" })
        .click();
      await page
        .getByText("This house link has expired. Ask Ezzy for a fresh one.")
        .waitFor();
      await page.goto(`${origin}/join?mock=1#demo-invite`);
      await page.getByLabel("New password").fill("new-house-password");
      await page.getByLabel("Confirm password").fill("not-the-same");
      await page
        .getByRole("button", { name: "Set password & come in" })
        .click();
      await page.getByText("Those passwords don’t match yet.").waitFor();
      await page.getByLabel("Confirm password").fill("new-house-password");
      await page
        .getByRole("button", { name: "Set password & come in" })
        .click();
      await page
        .getByRole("heading", { name: "Dishes", exact: true })
        .waitFor();
      assert.equal(new URL(page.url()).hash, "");
      await page.goto(`${origin}/join?mock=1#demo-reset`);
      await page.getByLabel("New password").fill("reset-house-password");
      await page.getByLabel("Confirm password").fill("reset-house-password");
      await page
        .getByRole("button", { name: "Set password & come in" })
        .click();
      await page
        .getByRole("heading", { name: "Dishes", exact: true })
        .waitFor();
    },
  );
  await check(
    "empty visits, mine and settlements; missing photos; malformed and first-load offline",
    async () => {
      await control({ empty: true });
      await page.reload();
      await page
        .getByRole("heading", { name: "Dishes", exact: true })
        .waitFor();
      // Nothing needs a name, so the strip that leads to /name is absent.
      assert.equal(await page.locator(".naming-row").count(), 0);
      await page.goto(`${origin}/name?mock=1`);
      await page
        .getByRole("heading", { name: "You’re all caught up" })
        .waitFor();
      await page
        .locator(".answer-receipt")
        .first()
        .waitFor({ state: "hidden" });
      await navigation(page, "My dishes");
      await page
        .getByRole("heading", { name: "Nothing named as yours." })
        .waitFor();
      assert.equal(await page.locator(".settlement-list").count(), 0);
      await control({ reset: true, missingPhotos: true });
      await page.reload();
      await navigation(page, "Name dishes");
      await page
        .locator("article.naming")
        .getByText("The photo for this one is gone.")
        .waitFor();
      await control({ malformed: true });
      await page.reload();
      await page
        .getByRole("heading", { name: "Can’t reach the kitchen", exact: true })
        .waitFor();
      await control({ reset: true, offline: true });
      await page.reload();
      await page
        .getByRole("heading", { name: "Can’t reach the kitchen", exact: true })
        .waitFor();
      await control({ offline: false });
      await page.getByRole("button", { name: "Try again" }).click();
      await page.getByRole("heading", { name: "Who used these?" }).waitFor();
    },
  );
  await check(
    "refresh every minute while visible, pause while hidden, refresh on focus",
    async () => {
      await page.clock.install();
      await page.reload();
      await page.getByRole("heading", { name: "Who used these?" }).waitFor();
      let requests = 0;
      page.on("request", (r) => {
        if (r.url().includes("/house/api/week")) requests++;
      });
      await page.clock.fastForward(60000);
      await page.waitForTimeout(100);
      assert.ok(requests >= 1);
      const before = requests;
      await page.evaluate(() =>
        Object.defineProperty(document, "hidden", {
          configurable: true,
          value: true,
        }),
      );
      await page.clock.fastForward(120000);
      await page.waitForTimeout(100);
      assert.equal(requests, before);
      await page.evaluate(() => {
        Object.defineProperty(document, "hidden", {
          configurable: true,
          value: false,
        });
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await page.waitForTimeout(200);
      assert.ok(requests > before);
    },
  );
  await check(
    "evidence tiers prioritize clear visits and weak visits require disclosure",
    async () => {
      await control({ reset: true, evidenceQueue: true });
      await page.goto(`${origin}/?mock=1`);
      await page
        .locator(".naming-row")
        // Two clear visits hold three dishes; the weak visit stays behind the reveal.
        .getByText("3 dishes need a name", { exact: true })
        .waitFor();
      await navigation(page, "Name dishes");
      await page
        .getByRole("button", { name: "Show 1 that is hard to see", exact: true })
        .click();
      await page.getByRole("button", { name: "Hide the hard-to-see ones" }).waitFor();
      assert.equal(
        await page.locator("article.naming").getAttribute("data-dish-id"),
        "visit-101",
      );
      await moreAnswer(page, "Not a Dish");
      await page.locator('article[data-dish-id="visit-103"]').waitFor();
      await moreAnswer(page, "It’s Clean");
      await page.locator('article[data-dish-id="visit-113"]').waitFor();
      await page
        .getByText(/^The camera missed it arriving, no one’s in the photos\./)
        .waitFor();
      await page.getByRole("button", { name: "Hide the hard-to-see ones" }).click();
      assert.equal(await page.locator("article.naming").count(), 0);
      await page
        .getByRole("button", { name: "Show 1 that is hard to see", exact: true })
        .waitFor();
    },
  );
  await check(
    "a brief server hiccup never shows the offline screen",
    async () => {
      await control({ reset: true });
      await page.goto(`${origin}/?mock=1`);
      await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor();
      let failures = 0;
      await page.route("**/house/api/week*", (route) => {
        if (failures++ < 2)
          return route.fulfill({ status: failures === 1 ? 503 : 429, contentType: "application/json", body: "{}" });
        return route.continue();
      });
      await page.reload();
      await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor({ timeout: 8000 });
      assert.equal(failures, 3);
      assert.equal(await page.getByText("Can’t reach the kitchen", { exact: false }).count(), 0);
      await page.unroute("**/house/api/week*");
    },
  );
  await check(
    "an unlinked account gets its reason, not an offline message",
    async () => {
      await page.route("**/house/api/week*", (route) =>
        route.fulfill({
          status: 403,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Your account is not linked to an active housemate. Ask the operator for a sign-in link." }),
        }),
      );
      await page.reload();
      await page.getByText(/not linked to an active housemate/).waitFor();
      assert.equal(await page.getByText("Can’t reach the kitchen", { exact: false }).count(), 0);
      await page.unroute("**/house/api/week*");
      await page.reload();
      await page.getByRole("heading", { name: "Dishes", exact: true }).waitFor();
    },
  );
  await check(
    "lowercase account names read as names; tabs keep their place and background reads don't redraw",
    async () => {
      assert.deepEqual(
        await page.evaluate(async () => {
          const { displayName } = await import("/js/contracts.js");
          return ["andrew", "Mary", "mary-jane", "de la cruz"].map(displayName);
        }),
        ["Andrew", "Mary", "Mary-Jane", "De La Cruz"],
      );
      await navigation(page, "League");
      await page.evaluate(() => {
        window.__tab = document.querySelector(".tabbar");
        window.__stat = document.querySelector("#main .week-page");
      });
      await page.evaluate(() => window.dispatchEvent(new Event("focus")));
      await page.waitForTimeout(300);
      assert.ok(
        await page.evaluate(() => window.__stat.isConnected),
        "an unchanged background read leaves the page in place",
      );
      await page.evaluate(() => window.scrollTo(0, 200));
      const scrolled = await page.evaluate(() => window.scrollY);
      assert.ok(scrolled > 0, "the League page is tall enough to scroll");
      await navigation(page, "Camera");
      await navigation(page, "League");
      assert.equal(await page.evaluate(() => window.scrollY), scrolled, "a tab keeps its scroll position");
      assert.ok(await page.evaluate(() => window.__tab.isConnected), "the tab bar persists");
    },
  );
  for (const [width, height] of [[390, 844], [1280, 800]])
    for (const theme of ["light", "dark"])
      await check(`your dish leads Dishes, and every dish and housemate opens ${width} ${theme}`, async () => {
        await control({ reset: true, busy: true });
        const context = await browser.newContext({
          viewport: { width, height }, colorScheme: theme, reducedMotion: "reduce",
          isMobile: width < 600, hasTouch: width < 600,
        });
        const page = await context.newPage();
        observe(page);
        const size = `${width}x${height}`;
        try {
          await signedIn(page, "wren");
          const yours = page.locator(".your-dish");
          await page.getByRole("heading", { name: "This one’s yours" }).waitFor();
          assert.equal(await yours.count(), 1);
          assert.equal(await page.locator(".group-title").first().innerText(), "This one’s yours");
          assert.equal(await yours.locator(".dish-row").getAttribute("data-dish-id"), "120");
          assert.match(await yours.locator(".your-stakes").innerText(), /^(Only 1 point if you wash it by .+\. After that it’s|It’s at) 2 points/);
          assert.equal(await tabNamed(page, "Dishes").locator(".tab-badge").innerText(), "2");
          await page.locator("#cleanup-124").getByText("Finn said it’s washed").waitFor();
          await capture(page, "home-yours", size, theme);

          await yours.locator(".dish-row").click();
          await page.locator(".dish-status").getByText(/^Yours · Overdue by /).waitFor();
          const ladder = await page.locator(".stakes-step strong").allTextContents();
          assert.deepEqual([ladder[0], ladder.at(-1)], ["0", "2"]);
          assert.equal(await page.locator(".stakes-step[aria-current=step]").count(), 1);
          await page.getByRole("button", { name: "That Wasn’t Me", exact: true }).waitFor();
          await capture(page, "dish-yours", size, theme);
          await page.locator(".navbar-back").click();

          await page.locator("#cleanup-124").click();
          await page.locator(".dish-status").getByText("Wash reported").waitFor();
          assert.equal(await page.getByRole("button", { name: "I Washed It" }).count(), 0);
          await capture(page, "dish-reported", size, theme);
          await page.locator(".navbar-back").click();

          await navigation(page, "League");
          await page.locator(".standing").filter({ hasText: "Nico" }).click();
          await page.getByRole("heading", { name: "Nico", exact: true }).waitFor();
          assert.equal(await page.locator(".person-page .dish-row").count(), 2);
          await capture(page, "person", size, theme);
          await page.locator(".person-page .dish-row").filter({ hasText: "Paused" }).click();
          await page.getByRole("heading", { name: "Nico says it wasn’t them" }).waitFor();
          await capture(page, "dish-dispute", size, theme);
          await page.locator(".navbar-back").click();
          await page.getByRole("heading", { name: "Nico", exact: true }).waitFor();

          await navigation(page, "Past weeks");
          await page.getByRole("link", { name: /Oct 19/ }).click();
          await page.locator(".standing").filter({ hasText: "Ezzy" }).click();
          await page.getByText("Dishes that week", { exact: true }).waitFor();
          assert.equal(new URL(page.url()).searchParams.get("start"), "2026-10-19");
          await page.locator(".person-page .dish-row").first().waitFor();
          await capture(page, "person-past", size, theme);

          await page.goto(`${origin}/dish?id=121&mock=1`);
          await page.getByText("No one’s named yet", { exact: true }).waitFor();
          await capture(page, "dish-unnamed", size, theme);
          const named = page.waitForResponse((r) => r.url().endsWith("/name"));
          await page.getByRole("button", { name: "That Was Mine", exact: true }).click();
          assert.deepEqual((await named).request().postDataJSON(), { resident_id: 2, basis: "firsthand" });
          await page.locator(".dish-status").getByText(/^Yours/).waitFor();

          await page.goto(`${origin}/?mock=1`);
          await page.getByRole("heading", { name: "These are yours" }).waitFor();
          assert.equal(await yours.count(), 2);
          const washed = page.waitForResponse((r) => r.url().endsWith("/dishes/120/washed"));
          await yours.filter({ has: page.locator("#cleanup-120") }).getByRole("button", { name: "I Washed It" }).click();
          await washed;
          await page.locator("#notice").getByText("Wash reported. The camera will check.", { exact: true }).waitFor();
          await page.locator("#cleanup-120").getByText("You said it’s washed").waitFor();
          assert.equal(await yours.count(), 1);
        } finally { await context.close(); }
      });
  await check("the points ladder matches the league's clock", async () => {
    const steps = await page.evaluate(async () => {
      const { stakes } = await import("/js/dishes.js");
      const real = Date.now;
      const at = (left, hoursLater, kind = "pan") => {
        const created = Date.parse(left);
        const due = new Date(created + 7200000).toISOString();
        Date.now = () => created + hoursLater * 3600000;
        const data = {
          week: { timezone: "America/Los_Angeles" }, rules: { weights: { pan: 2, pot: 2, default: 1 } },
          dishes: [{ id: 1, kind, out_since: left, due_at: due }],
        };
        const ladder = stakes(data, { id: 1, title: "Dish", due_at: due, cleanup_status: "out" });
        return ladder && [ladder.steps.map((step) => [step.until && (step.until - created) / 3600000, step.share]), ladder.current, ladder.worth];
      };
      try {
        return {
          early: at("2026-11-04T18:00:00-08:00", 1), half: at("2026-11-04T18:00:00-08:00", 5),
          full: at("2026-11-04T18:00:00-08:00", 6.5), night: at("2026-11-05T02:00:00-08:00", 3, "cup"),
          dawn: at("2026-11-05T05:00:00-08:00", 1),
        };
      } finally { Date.now = real; }
    });
    const evening = [[2, 0], [6, 0.5], [null, 1]];
    assert.deepEqual(steps, {
      early: [evening, 0, 2], half: [evening, 1, 2], full: [evening, 2, 2],
      night: [[[2, 0], [4, 0.5], [null, 1]], 1, 1], dawn: [[[2, 0], [null, 1]], 0, 2],
    });
  });
  await check("duplicate originals beyond the nearest twenty remain reachable", async () => {
    await control({ reset: true });
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce" });
    const page = await context.newPage();
    observe(page);
    try {
      await signedIn(page);
      await page.route("**/house/api/week*", async (route) => {
        const response = await route.fetch();
        const data = await response.json();
        const source = data.visits.find((v) => !v.resident && v.can_name);
        data.visits = [source, ...Array.from({ length: 25 }, (_, i) => ({
          ...source, id: `target-${i}`, title: `Target ${i}`,
          at: new Date(Date.parse(source.at) - 1000 * (i + 1)).toISOString(),
          resident: null, photo_url: null, filmstrip_url: null,
        }))];
        await route.fulfill({ response, json: data });
      });
      await page.goto(`${origin}/name?mock=1`);
      await moreAnswer(page, "Same as Another");
      assert.equal(await page.locator("dialog[open] .duplicate-choice").count(), 20);
      await page.getByRole("button", { name: /Show more dishes/ }).click();
      assert.equal(await page.locator("dialog[open] .duplicate-choice").count(), 25);
      assert.equal(await page.locator("dialog[open] .duplicate-choice").filter({ hasText: "Target 24" }).count(), 1);
      assert.equal(await page.getByRole("button", { name: /Show more dishes/ }).count(), 0);
      await capture(page, "duplicate-all-originals", "390x844", "light");
    } finally { await context.close(); }
  });
  await check("every client route is served by the deployed rewrites", async () => {
    const config = JSON.parse(await readFile(new URL("../vercel.json", import.meta.url), "utf8"));
    const sources = config.rewrites.map((r) => r.source);
    for (const route of ["/join", "/name", "/mine", "/past", "/help", "/footage", "/league", "/dish", "/person"])
      assert.ok(sources.includes(route), `${route} survives a refresh`);
  });
  await context.close();
  assert.deepEqual(issues, [], "Browser exceptions/CSP errors");
  await writeFile(
    `${output}/verification.json`,
    JSON.stringify(
      { shots, layouts, checks, browser: await browser.version(), issues },
      null,
      2,
    ),
  );
  console.log(
    `Verified ${shots.length} screenshots and ${checks.length} flow groups.`,
  );
} catch (error) {
  console.error(error);
  throw error;
} finally {
  await control({ reset: true });
  await browser.close();
}
