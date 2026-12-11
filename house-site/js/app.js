import { pendingAnswers } from "./answers.js";
import { HouseError, act, getMe, getWeek } from "./api.js";
import { accessToken, mock, onSignedOut, signOut } from "./auth.js";
import { attachGestures, tick } from "./gestures.js";
import { createAuthScreens } from "./pages/auth.js";
import { minePage } from "./pages/mine.js";
import { namePage } from "./pages/name.js";
import { pastPage } from "./pages/past.js";
import { helpPage } from "./pages/help.js";
import { weekPage } from "./pages/week.js";
import { clockKey, waitingOn } from "./dishes.js";
import { dishPage } from "./pages/dish.js";
import { clearProofs } from "./pages/dish-proof.js";
import { nowPage } from "./pages/now.js";
import { peekDish, syncPeek } from "./pages/peek.js";
import { personPage } from "./pages/person.js";
import { footagePage, stopFootage } from "./pages/footage.js";
import { announce, avatar, button, closePeek, closeSheet, fill, h, heading, icon, setRoster, tabGlyph } from "./ui.js";

/** @typedef {import('./types.js').Visit} Visit */
/** @typedef {'now'|'dish'|'person'|'league'|'name'|'mine'|'past'|'help'|'footage'} Page */
/** @typedef {'push'|'pop'|'tab'|'advance'|'retreat'} Motion */
const root = /** @type {HTMLDivElement} */ (document.getElementById("app"));
history.scrollRestoration = "manual";
/** @type {import('./types.js').State} */
const state = {
  me: null,
  data: null,
  offline: false,
  lastLoaded: 0,
  selected: "",
  skipped: new Set(),
  showWeak: false,
  pending: new Set(),
  feedbackVisit: null,
  working: false,
  loading: false,
};
let answerError = "",
  // A readable refusal (for example an account that isn't linked yet), which is
  // a different thing from the kitchen computer being unreachable.
  problem = "",
  badge = 0,
  fingerprint = "",
  lastClock = "",
  renderedAt = 0,
  renderOwed = false;
/** @type {Motion|null} */
let motion = null;
const stillMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
// What the tab bar last showed, so a change can animate from it.
let tabShown = -1,
  badgeShown = 0;
/** @type {{lens:HTMLElement,run:Animation}|null} */
let sliding = null;
/** @type {ReturnType<typeof setTimeout>|undefined} */
let enterTimer;
/** @type {IntersectionObserver|null} */
let titleWatch = null;
/** @type {Map<string, number>} */
const scrolls = new Map();
// Save continuously: by the time popstate fires, location already names the
// destination, so the page being left can no longer be identified from it.
window.addEventListener("scroll", () => {
  scrolls.set(location.pathname + location.search, window.scrollY);
}, { passive: true });

const answers = pendingAnswers({
  send: async (entry) => {
    const updated = await act(entry.visit, entry.action, entry.body);
    if (updated?.hidden || updated?.verdict?.kind === "cant_tell")
      state.skipped.add(entry.visit.id);
  },
  changed: () => {
    const pending = new Set(answers.entries.keys());
    const sameCases = pending.size === state.pending.size && [...pending].every((id) => state.pending.has(id));
    state.pending = pending;
    renderReceipts();
    if (!sameCases) render();
  },
  saved: async (entry) => {
    if (entry.action === "verdict" && page() === "name")
      state.feedbackVisit = entry.visit;
    if (page() === "name") {
      const current = new URL(location.href);
      if (current.searchParams.get("case") === String(entry.visit.id)) {
        current.searchParams.delete("case");
        current.searchParams.delete("dish");
        history.replaceState(history.state, "", current);
      }
    }
    tick();
    announce(`${entry.visit.title}: saved.`);
    await refresh();
  },
  failed: (entry, error) => {
    answerError = `${entry.visit.title}: answer not saved. ${error instanceof Error ? error.message : "Try again."}`;
    announce(answerError);
  },
});
let epoch = 0,
  refreshing = false,
  refreshAgain = false;
const mockQuery = mock ? "?mock=1" : "";
/** @param {string} path */
function href(path) {
  return path + (mock ? (path.includes("?") ? "&mock=1" : mockQuery) : "");
}
/** This screen's path, without the mock flag, so it compares with a parent path. */
function here() {
  const query = new URLSearchParams(location.search);
  query.delete("mock");
  const search = query.toString();
  return location.pathname + (search ? `?${search}` : "");
}
/** @returns {Page} */
function page() {
  const path = location.pathname;
  return path.startsWith("/footage")
    ? "footage"
    : path.startsWith("/help")
      ? "help"
      : path.startsWith("/name")
        ? "name"
        : path.startsWith("/mine")
          ? "mine"
          : path.startsWith("/past")
            ? "past"
            : path.startsWith("/league")
              ? "league"
              : path.startsWith("/dish")
                ? "dish"
                : path.startsWith("/person")
                  ? "person"
                  : "now";
}
/** @param {Page} current @returns {{parent:string,label:string}|null} Pushed screens go back to their parent. */
function parentOf(current) {
  if (current === "help") return { parent: "/mine", label: "Me" };
  if (current === "dish")
    return cameFrom(["/", "/mine", "/person"])
      || (state.selected ? { parent: pastPath(), label: "Week results" } : { parent: "/", label: "Dishes" });
  if (current === "person")
    return cameFrom(["/league", "/dish", "/past"])
      || (state.selected ? { parent: pastPath(), label: "Week results" } : { parent: "/league", label: "League" });
  if (current === "footage") {
    const query = new URLSearchParams(location.search);
    const dish = query.get("dish");
    const start = query.get("start");
    if (query.get("from") === "cleanup" && dish)
      return { parent: `/dish?id=${encodeURIComponent(dish)}${start ? `&start=${encodeURIComponent(start)}` : ""}`, label: "Dish" };
  }
  if (current === "name")
    return state.selected
      ? { parent: pastPath(), label: "Week results" }
      : { parent: "/", label: "Dishes" };
  if (current === "past")
    return state.selected
      ? { parent: "/past", label: "Past weeks" }
      : { parent: "/league", label: "League" };
  return null;
}
const pastPath = () => `/past?start=${encodeURIComponent(state.selected)}`;
/** @param {string[]} screens */
function cameFrom(screens) {
  const from = history.state?.from;
  if (typeof from !== "string" || !screens.includes(from.split("?")[0])) return null;
  /** @type {Record<string,string>} */
  const labels = { "/": "Dishes", "/mine": "Me", "/person": "Housemate", "/league": "League", "/dish": "Dish", "/past": "Week results" };
  return { parent: from, label: labels[from.split("?")[0]] };
}
/** @returns {Page} */
function activeTab() {
  const current = page();
  if (tabs.some(([key]) => key === current)) return current;
  const home = history.state?.tab;
  if (tabs.some(([key]) => key === home)) return home;
  return current === "past" || current === "person" || state.selected ? "league" : current === "help" ? "mine" : "now";
}
const depth = () => Number(history.state?.depth) || 0;
let lastDepth = depth();
let swipedBack = false;
/** @param {string} path @param {'push'|'pop'|'tab'} [direction] @param {boolean} [replace] Swap this entry instead of adding one. @param {boolean} [interactive] The gesture already moved the old page. */
function navigate(path, direction = "push", replace = false, interactive = false) {
  if (direction === "tab" && path !== here() && tabs.some((tab) => tab[2] === path)) tick();
  const fromFootage = page() === "footage";
  scrolls.set(location.pathname + location.search, window.scrollY);
  stopFootage();
  root.querySelector(".footage-page")?.remove();
  void answers.flush();
  const tab = activeTab();
  if (replace) {
    lastDepth = depth();
    history.replaceState({ depth: lastDepth, from: history.state?.from, tab }, "", href(path));
  } else {
    const from = here();
    lastDepth = depth() + 1;
    history.pushState({ depth: lastDepth, from, tab }, "", href(path));
  }
  if (!fromFootage && !path.startsWith("/footage?")) {
    state.skipped.clear();
    state.showWeak = false;
    state.feedbackVisit = null;
  }
  syncSelection();
  motion = interactive ? null : direction;
  render(true);
  const saved = direction === "tab" ? scrolls.get(location.pathname + location.search) : 0;
  window.scrollTo(0, saved || 0);
  focusHeading();
  if (state.me && !state.data) void refresh();
}
/** @param {boolean} [interactive] */
function goBack(interactive = false) {
  const parent = parentOf(page());
  if (!parent) return;
  // Deep links replace themselves with their parent. A push from the parent can pop.
  if (depth() > 0 && history.state?.from === parent.parent) {
    swipedBack = interactive;
    history.back();
  } else {
    navigate(parent.parent, "pop", true, interactive);
  }
}
function syncSelection() {
  const selected =
    ["past", "name", "person", "dish"].includes(page())
      ? new URLSearchParams(location.search).get("start") || ""
      : "";
  if (selected !== state.selected) {
    state.selected = selected;
    state.data = null;
    fingerprint = "";
  }
}
function focusHeading() {
  requestAnimationFrame(() =>
    document
      .querySelector("#main")
      ?.querySelector("h1")
      ?.focus({ preventScroll: true }),
  );
}
/** @type {import("./types.js").ScreenContext["link"]} */
function link(path, attrs, ...children) {
  return h(
    "a",
    {
      ...attrs,
      href: href(path),
      onclick: (/** @type {MouseEvent} */ e) => {
        e.preventDefault();
        navigate(path);
      },
    },
    ...children,
  );
}
async function leave() {
  try {
    await answers.flush();
    await signOut();
    clearSession();
  } catch (error) {
    announce(error instanceof Error ? error.message : "Couldn’t sign out.");
  }
}
function clearSession() {
  stopFootage();
  clearProofs();
  closeSheet();
  closePeek();
  const photo = document.getElementById("photo-dialog");
  if (photo instanceof HTMLDialogElement) photo.close();
  answers.cancel();
  state.pending.clear();
  answerError = "";
  problem = "";
  badge = 0;
  fingerprint = "";
  epoch++;
  state.me = null;
  state.data = null;
  state.lastLoaded = 0;
  state.offline = false;
  state.loading = false;
  state.skipped.clear();
  state.feedbackVisit = null;
  state.showWeak = false;
  state.selected = "";
  scrolls.clear();
  history.replaceState({}, "", href("/"));
  renderAuth();
}
onSignedOut(clearSession);

/** Tabs keep their place in the DOM across pages so nothing flashes on navigation. */
const tabs = /** @type {const} */ ([
  ["now", "Dishes", "/", "dishes"],
  ["league", "League", "/league", "league"],
  ["footage", "Camera", "/footage", "camera"],
  ["mine", "Me", "/mine", "me"],
]);
/** @param {number} index @param {boolean} [swiped] The page already moved with the finger. */
function selectTab(index, swiped = false) {
  const [key, , path] = tabs[index];
  if (key === page() && !parentOf(page()) && !state.selected) {
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    window.scrollTo({ top: 0, behavior: reduced ? "instant" : "smooth" });
  } else navigate(path, "tab", false, swiped);
}
/** @type {{title:HTMLElement,back:HTMLElement,bar:HTMLElement,main:HTMLElement,tabbar:HTMLElement,receipts:HTMLElement,me:HTMLElement}|null} */
let frame = null;
function mountFrame() {
  if (frame && root.contains(frame.main)) return frame;
  document.documentElement.classList.toggle("demo", mock);
  const title = h("p", { class: "navbar-title", "aria-hidden": "true" }),
    back = h("div", { class: "navbar-leading" }),
    me = h("div", { class: "navbar-trailing" }),
    bar = h("header", { class: "navbar" }, back, title, me),
    main = h("main", { id: "main", class: "main" }),
    receipts = h("div", { class: "receipts" }),
    tabbar = h("nav", { class: "tabbar", "aria-label": "Main navigation" });
  fill(
    root,
    bar,
    mock
      ? h("div", { class: "demo-banner" }, "Demo · Made-up names and results")
      : null,
    main,
    h(
      "div",
      { class: "floating" },
      receipts,
      h("p", { id: "notice", class: "notice", hidden: true }),
    ),
    tabbar,
  );
  frame = { title, back, bar, main, tabbar, receipts, me };
  return frame;
}
function paintTabs() {
  if (!frame) return;
  const current = page();
  const active = activeTab();
  fill(
    frame.tabbar,
    h(
      "a",
      {
        class: "tabbar-brand",
        href: href("/"),
        onclick: (/** @type {MouseEvent} */ e) => {
          e.preventDefault();
          navigate("/", "tab");
        },
      },
      h("span", { class: "brand-mark" }, icon("house")),
      "Highest House",
    ),
    tabs.map(([key, label, path, glyph], index) =>
      h(
        "a",
        {
          class: "tab",
          href: href(path),
          "aria-current": active === key ? "page" : null,
          "aria-label": key === "now" && badge ? `${label}, ${badge} waiting` : null,
          onclick: (/** @type {MouseEvent} */ e) => {
            e.preventDefault();
            if (active === key && current !== key) navigate(path, "pop");
            else selectTab(index);
          },
        },
        h(
          "span",
          { class: "tab-icon" },
          tabGlyph(glyph),
          key === "now" && badge
            ? h("span", { class: "tab-badge", "aria-hidden": "true" }, badge > 99 ? "99+" : badge)
            : null,
        ),
        h("span", { class: "tab-label" }, label),
      ),
    ),
  );
  animateTabs(active);
}
/** The selection pill slides to a newly chosen tab, its icon bounces, and a rising badge pops. @param {string} active */
function animateTabs(active) {
  if (!frame) return;
  const bar = frame.tabbar;
  const links = /** @type {HTMLElement[]} */ ([...bar.querySelectorAll(".tab")]);
  const index = tabs.findIndex(([key]) => key === active);
  const calm = stillMotion() || document.hidden;
  if (sliding) bar.prepend(sliding.lens);
  const from = links[tabShown],
    to = links[index];
  if (from && to && tabShown !== index && !calm && !bar.classList.contains("tabbar-dragging") &&
    !matchMedia("(min-width: 900px)").matches) {
    sliding?.run.cancel();
    const lens = h("span", { class: "tab-lens", "aria-hidden": "true" });
    const box = (/** @type {HTMLElement} */ el) => ({
      transform: `translate(${el.offsetLeft}px, ${el.offsetTop}px)`,
      width: `${el.offsetWidth}px`,
      height: `${el.offsetHeight}px`,
    });
    bar.prepend(lens);
    bar.classList.add("tabbar-sliding");
    const run = lens.animate([box(from), box(to)], {
      duration: 420,
      easing: "cubic-bezier(0.3, 1.3, 0.5, 1)",
      fill: "forwards",
    });
    sliding = { lens, run };
    const done = () => {
      if (sliding?.run !== run) return;
      sliding = null;
      // The tab takes its own pill back in the same frame the lens leaves.
      const current = /** @type {HTMLElement|null} */ (bar.querySelector('.tab[aria-current="page"]'));
      if (current) current.style.transition = "none";
      bar.classList.remove("tabbar-sliding");
      lens.remove();
      if (current) {
        void current.offsetWidth;
        current.style.transition = "";
      }
    };
    run.finished.then(done, done);
    to.querySelector(".tab-icon")?.animate(
      [{ transform: "scale(1)" }, { transform: "scale(1.18)", offset: 0.4 }, { transform: "scale(1)" }],
      { duration: 380, easing: "ease-out" },
    );
  }
  tabShown = index;
  const pip = bar.querySelector(".tab-badge");
  if (pip && badge > badgeShown && !calm)
    pip.animate(
      [{ transform: "scale(0.3)", opacity: 0 }, { transform: "scale(1.2)", opacity: 1, offset: 0.6 }, { transform: "scale(1)" }],
      { duration: 420, easing: "ease-out" },
    );
  badgeShown = badge;
}
function paintBar() {
  if (!frame) return;
  const current = page();
  const parent = parentOf(current);
  frame.bar.classList.toggle("navbar-pushed", Boolean(parent));
  document.documentElement.classList.toggle("pushed", Boolean(parent));
  frame.back.replaceChildren(
    ...(parent
      ? [
          button(
            "",
            () => goBack(),
            "navbar-back",
          ),
        ]
      : []),
  );
  const back = frame.back.querySelector("button");
  if (back && parent) {
    back.append(icon("back"));
    back.setAttribute("aria-label", parent.label);
  }
  // The header monogram is also a shortcut to Me on phones.
  frame.me.replaceChildren(
    ...(state.me && !parent && current !== "mine"
      ? [h("a", {
          class: "navbar-me",
          href: href("/mine"),
          "aria-label": "Me",
          onclick: (/** @type {MouseEvent} */ e) => { e.preventDefault(); navigate("/mine", "tab"); },
        }, avatar(state.me.resident.name || "Me"))]
      : []),
  );
}
/** Compact title fades in once the large title scrolls under the bar. */
function watchTitle() {
  titleWatch?.disconnect();
  if (!frame) return;
  const heading = frame.main.querySelector("h1");
  const bar = frame.bar;
  frame.title.textContent = heading?.textContent || "";
  if (!heading) {
    bar.classList.add("navbar-scrolled");
    return;
  }
  bar.classList.remove("navbar-scrolled");
  titleWatch = new IntersectionObserver(
    ([entry]) => bar.classList.toggle("navbar-scrolled", !entry.isIntersecting),
    { rootMargin: `-${bar.getBoundingClientRect().bottom}px 0px 0px 0px` },
  );
  titleWatch.observe(heading);
}
function receiptNodes() {
  /** @type {HTMLElement[]} */
  const nodes = [];
  if (answerError)
    nodes.push(
      h(
        "div",
        { class: "answer-error", role: "alert" },
        h("p", {}, answerError),
        button(
          "Dismiss",
          () => {
            answerError = "";
            renderReceipts();
          },
          "receipt-action",
        ),
      ),
    );
  const entries = [...answers.entries.values()];
  // Quick answers stack in the same pill: the newest stays undoable, others show as a count.
  entries.slice(-2).forEach((entry) =>
    nodes.push(
      h(
        "div",
        { class: "answer-receipt", role: "status" },
        h(
          "p",
          {},
          h("strong", {}, entry.saving ? "Saving…" : entry.message),
          h("span", {}, entry.visit.title),
        ),
        button(
          entry.saving ? "Saving…" : "Undo",
          () => {
            const naming = page() === "name";
            if (naming) motion = "retreat";
            answers.undo(entry.visit.id);
            if (!naming) return;
            window.scrollTo(0, 0);
            focusHeading();
          },
          "receipt-action",
        ),
      ),
    ),
  );
  nodes.forEach((node) => {
    const action = node.querySelector("button");
    if (action && action.textContent === "Saving…") action.disabled = true;
  });
  return nodes;
}
function renderReceipts() {
  frame?.receipts.replaceChildren(...receiptNodes());
}
function offlineBanner() {
  return h(
    "aside",
    { class: "offline", role: "status" },
    h(
      "div",
      {},
      h("strong", {}, "Can’t reach the kitchen right now"),
      h(
        "p",
        {},
        state.lastLoaded
          ? `You’re seeing what loaded at ${new Date(state.lastLoaded).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })}.`
          : "It usually comes back on its own in a minute or two.",
      ),
    ),
    button("Try again", () => void refresh(), "secondary"),
  );
}
/** @param {()=>void} update */
function transition(update) {
  const kind = motion;
  motion = null;
  // Tab switches and the first real content after the loading shapes fade up.
  // Background refreshes redraw in place, without motion.
  const enter =
    (kind === "tab" || Boolean(frame?.main.querySelector(":scope > .skeleton"))) &&
    !document.hidden &&
    !stillMotion();
  const animate =
    kind &&
    kind !== "tab" &&
    "startViewTransition" in document &&
    !document.hidden &&
    !matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!animate) {
    update();
    if (enter) enterContent();
    return;
  }
  const html = document.documentElement;
  html.dataset.motion = kind;
  document
    .startViewTransition(update)
    .finished.finally(() => delete html.dataset.motion);
}
function enterContent() {
  const main = frame?.main;
  if (!main) return;
  main.classList.add("enter");
  clearTimeout(enterTimer);
  enterTimer = setTimeout(() => main.classList.remove("enter"), 700);
}
/** @param {Node} content */
function shell(content) {
  const current = page();
  mountFrame();
  if (!frame) return;
  const main = frame.main;
  main.className = `main page-${current}`;
  main.replaceChildren(
    ...(state.offline && state.data ? [offlineBanner()] : []),
    content,
  );
  paintBar();
  paintTabs();
  renderReceipts();
  watchTitle();
  const label = main.querySelector("h1")?.textContent;
  document.title = label ? `${label} · Highest House` : "Highest House";
}
/** Placeholder shapes keep the layout still while the first read arrives. */
function skeleton() {
  return h(
    "div",
    { class: "skeleton", role: "status", "aria-label": "Loading" },
    h("div", { class: "skeleton-title" }),
    h("div", { class: "skeleton-card" }),
    h("div", { class: "skeleton-card short" }),
  );
}
async function enter() {
  state.loading = true;
  motion = null;
  shell(skeleton());
  await refresh();
  focusHeading();
}
/** Signed photo links change on every read; they shouldn't cause a redraw by themselves. */
function contentKey(/** @type {import("./types.js").Week} */ data) {
  return JSON.stringify(data, (key, value) =>
    key.endsWith("_url") ? Boolean(value) : value,
  );
}
async function refresh() {
  if (state.working) return;
  if (refreshing) {
    refreshAgain = true;
    return;
  }
  refreshing = true;
  const requestEpoch = epoch,
    selected = state.selected;
  let changed = true;
  try {
    const data = await getWeek(selected);
    const identity = data.me || state.me || await getMe();
    if (requestEpoch !== epoch || selected !== state.selected) return;
    // Deadlines count down between loads, so a new minute on Dishes is a change too.
    const key = contentKey(data);
    const clock = clockKey(data);
    const counting = page() === "now" || page() === "dish";
    const nextBadge = selected ? badge : waitingOn(data, identity.resident.id);
    changed =
      key !== fingerprint ||
      nextBadge !== badge ||
      (counting && clock !== lastClock) ||
      !state.me ||
      state.offline ||
      Boolean(problem) ||
      // Photo links last 30 minutes, so a long-open page still gets fresh ones.
      Date.now() - renderedAt > 15 * 60000;
    fingerprint = key;
    lastClock = clock;
    state.me = identity;
    state.data = data;
    state.offline = false;
    problem = "";
    badge = nextBadge;
    setRoster(data.standings.map((person) => person.name));
    state.lastLoaded = Date.now();
  } catch (error) {
    if (requestEpoch !== epoch) return;
    if (error instanceof HouseError && error.status === 401) {
      await signOut().catch(() => {});
      clearSession();
      announce("Please sign in again.");
      return;
    }
    if (error instanceof HouseError && error.status >= 400 && error.status < 429)
      problem = error.message;
    else state.offline = true;
  } finally {
    refreshing = false;
    state.loading = false;
    syncPeek();
    if (requestEpoch === epoch && changed) render();
    if (refreshAgain) {
      refreshAgain = false;
      if (state.me || state.offline) void refresh();
    }
  }
}
/** Never replace a note someone is typing or a sheet or photo they have open. */
function busy() {
  return (
    gestures.active() ||
    document.activeElement?.matches("input,textarea,select") ||
    document.querySelector("dialog[open]")
  );
}
for (const id of ["sheet", "peek", "photo-dialog"])
  document.getElementById(id)?.addEventListener("close", () => {
    if (renderOwed && !busy()) render();
  });
/** @param {boolean} [force] */
function render(force = false) {
  if (!force && busy()) {
    renderOwed = true;
    return;
  }
  renderOwed = false;
  renderedAt = Date.now();
  if (problem) {
    transition(() =>
      shell(
        h(
          "div",
          { class: "page-message" },
          heading("We can’t show this yet", problem),
          button("Sign out", () => void leave(), "secondary"),
        ),
      ),
    );
    return;
  }
  if (!state.me && !state.offline && !state.loading) {
    renderAuth();
    return;
  }
  if (state.me && page() === "footage") {
    // Weekly background reads must not replace or interrupt the active video.
    if (!root.querySelector(".footage-page"))
      transition(() => shell(footagePage(context)));
    else {
      paintBar();
      paintTabs();
      renderReceipts();
    }
    return;
  }
  if (!state.data) {
    transition(() =>
      shell(
        state.offline
          ? h(
              "div",
              { class: "page-message" },
              heading(
                "Can’t reach the kitchen",
                "The computer in the kitchen isn’t answering. Nothing’s lost, and it usually comes back in a minute or two.",
              ),
              button("Try again", () => void refresh(), "secondary"),
            )
          : skeleton(),
      ),
    );
    return;
  }
  transition(() =>
    shell(
      page() === "help"
        ? helpPage(context)
        : page() === "name"
          ? namePage(context)
          : page() === "mine"
            ? minePage(context)
            : page() === "past"
              ? pastPage(context)
              : page() === "league"
                ? weekPage(context)
                : page() === "dish"
                  ? dishPage(context)
                  : page() === "person"
                  ? personPage(context)
                  : nowPage(context),
    ),
  );
}
/** @param {Visit} dish @param {'name'|'split'|'dispute'|'settle'|'verdict'} action @param {unknown} body @param {string} message */
async function mutate(dish, action, body, message) {
  if (state.working || state.offline) {
    announce("Reconnect to the kitchen before changing a dish.");
    return false;
  }
  if (action === "name" || action === "verdict" || action === "split") {
    answerError = "";
    const naming = page() === "name";
    if (naming) motion = "advance";
    answers.add(dish, action, body, message);
    if (!naming) return true;
    window.scrollTo(0, 0);
    focusHeading();
    return true;
  }
  state.working = true;
  epoch++;
  const scope = [...document.querySelectorAll("[data-dish-id]")].find(
    (el) => el.getAttribute("data-dish-id") === String(dish.id),
  );
  scope?.querySelectorAll("button").forEach((b) => (b.disabled = true));
  const error = scope?.querySelector(".action-error");
  if (error) error.textContent = "";
  try {
    const updated = await act(dish, action, body);
    if (state.data && updated) {
      state.data.visits = state.data.visits.map((d) =>
        d.id === dish.id ? updated : d,
      );
      state.data.unnamed_count = state.data.visits
        .filter((d) => !d.resident)
        .reduce((n, v) => n + v.dish_ids.length, 0);
    }
    tick();
    announce(message);
    if (updated && !updated.resident && updated.verdict?.kind === "cant_tell")
      state.skipped.add(dish.id);
    else state.skipped.delete(dish.id);
    state.working = false;
    await refresh();
    render();
    focusHeading();
    return true;
  } catch (e) {
    if (e instanceof HouseError && e.status === 401) {
      await signOut().catch(() => {});
      clearSession();
    } else {
      const message =
        e instanceof Error ? e.message : "That didn’t save. Please try again.";
      if (error) error.textContent = message;
      if (e instanceof HouseError && (e.status === 0 || e.status >= 500)) {
        state.offline = true;
        announce(`${message} Your change wasn’t confirmed.`);
      }
    }
    return false;
  } finally {
    state.working = false;
    scope?.querySelectorAll("button").forEach((b) => (b.disabled = false));
  }
}
/** @type {import("./types.js").ScreenContext} */
const context = {
  root,
  state,
  href,
  navigate,
  link,
  signOut: leave,
  render,
  refresh,
  focusHeading,
  mutate,
  enter,
};
const { renderAuth, renderJoin } = createAuthScreens(context);
const gestures = attachGestures(root, {
  surface: () => frame && state.me && !state.loading && !state.working
    ? { main: frame.main, tabbar: frame.tabbar, index: tabs.findIndex(([key]) => key === page()), pushed: Boolean(parentOf(page())) }
    : null,
  tabCount: tabs.length,
  selectTab,
  back: () => goBack(true),
  refresh,
  previewDish: (anchor) => peekDish(context, anchor),
  idle: () => { if (renderOwed && !busy()) render(); },
});
window.addEventListener("offline", () => {
  if (page() === "dish" || page() === "now") render();
});
window.addEventListener("online", () => {
  if (page() !== "dish" && page() !== "now") return;
  render();
  void refresh();
});
window.addEventListener("popstate", (event) => {
  stopFootage();
  root.querySelector(".footage-page")?.remove();
  const before = lastDepth;
  lastDepth = Number(event.state?.depth) || 0;
  syncSelection();
  motion = swipedBack ? null : lastDepth < before ? "pop" : "push";
  if (swipedBack) focusHeading();
  swipedBack = false;
  render(true);
  window.scrollTo(0, scrolls.get(location.pathname + location.search) || 0);
  if (state.me) void refresh();
});
// Photos that had to download fade in. A redraw reloads cached photos within a
// few milliseconds, and those appear at once so refreshes don't flicker.
document.addEventListener("load", (event) => {
  const img = event.target;
  if (img instanceof HTMLImageElement && Date.now() - renderedAt > 90 && root.contains(img))
    img.classList.add("img-in");
}, true);
window.addEventListener("focus", () => {
  if (state.me && !document.hidden) void refresh();
});
window.addEventListener("online", () => {
  if (state.me && !document.hidden) void refresh();
});
window.addEventListener("pagehide", () => {
  void answers.flush();
});
/** When this copy of the site was deployed. A home-screen app can stay open for days, so it
 * reloads itself once a newer deploy is live and nothing is in progress. */
let build = "";
async function checkForUpdate() {
  try {
    const response = await fetch(href("/"), { method: "HEAD", cache: "no-store" });
    const stamp = response.headers.get("last-modified") || "";
    if (!stamp || !build) {
      build ||= stamp;
      return;
    }
    if (stamp === build || busy()) return;
    await answers.flush();
    if (!answers.entries.size && !busy()) location.reload();
  } catch {
    // Offline or blocked: the next check tries again.
  }
}
void checkForUpdate();
document.addEventListener("visibilitychange", () => {
  if (document.hidden) void answers.flush();
  if (!document.hidden) void checkForUpdate();
  if (!document.hidden && state.me) void refresh();
});
setInterval(() => {
  if (document.hidden) return;
  void checkForUpdate();
  if (state.me) void refresh();
}, 60000);
syncSelection();
if (location.pathname.replace(/\/$/, "") === "/join") renderJoin();
else
  accessToken()
    .then((token) => (token ? enter() : renderAuth()))
    .catch(renderAuth);
