import { reportNotDish, reportWashed } from "./api.js";
import { announce, button, closeSheet, group, h, notify, openSheet, row } from "./ui.js";

const dishRow = "a.dish-row[data-dish-id]";
const interactive = "input, textarea, select, [contenteditable], .camera-scrub, .footage-stage, video";
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const compact = matchMedia("(width < 900px)");
const slop = 8;
const pullThreshold = 104;
const modalOpen = () => Boolean(document.querySelector("dialog[open]"));

export function tick() {
  if (typeof navigator.vibrate === "function") {
    if (navigator.userActivation?.hasBeenActive !== false) navigator.vibrate(10);
    return;
  }
  // Safari versions that honor a label click can use the native switch taptic.
  // Newer WebKit requires a trusted click. Keep the switch outside hit testing.
  const label = document.getElementById("haptic-label");
  const input = document.getElementById("haptic-switch");
  if (label instanceof HTMLLabelElement && input instanceof HTMLInputElement && "switch" in input) {
    const focused = document.activeElement;
    label.click();
    if (document.activeElement === input) {
      if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
      else input.blur();
    }
  }
}

/** @param {Element} target @param {HTMLElement} main */
function ownsHorizontalPan(target, main) {
  /** @type {Element|null} */
  let node = target;
  for (; node && main.contains(node); node = node.parentElement) {
    if (node.scrollWidth > node.clientWidth + 1 &&
        /^(auto|scroll|overlay)$/.test(getComputedStyle(node).overflowX)) return true;
  }
  return false;
}

/** @typedef {{main:HTMLElement, tabbar:HTMLElement, index:number, pushed:boolean}} Surface */
/** @typedef {'tab'|'back'|'pull'|'bar'|'preview'} Mode */
/** @typedef {{surface:Surface, url:string, id:number, x:number, y:number, fromBar:boolean, atTop:boolean, lastX:number, lastAt:number, velocity:number, timer:number, holdMoved:boolean, offset:number, mode:Mode|null, next:number}} Gesture */
/**
 * @param {HTMLElement} root
 * @param {{
 *   surface:()=>Surface|null,
 *   tabCount:number,
 *   selectTab:(index:number, swiped?:boolean)=>void,
 *   back:()=>void,
 *   refresh:()=>Promise<void>,
 *   openDish:(id:string)=>void,
 *   canWash:(id:string)=>boolean,
 *   idle:()=>void,
 * }} app
 */
export function attachGestures(root, app) {
  /** @type {Gesture|null} */
  let drag = null;
  /** @type {{x:number,y:number,until:number}|null} */
  let handled = null;
  let settling = false;
  let refreshing = false;
  /** @type {(()=>void)|null} */
  let syncPreview = null;
  const indicator = h("div", { class: "refresh-indicator", hidden: true, "aria-hidden": "true" },
    h("span", { class: "refresh-spinner" }));
  const highlight = h("span", { class: "tab-preview", "aria-hidden": "true" });

  /** @param {Gesture} gesture */
  function current(gesture) {
    return gesture.surface.main.isConnected && location.href === gesture.url && !modalOpen();
  }

  /** @param {Gesture} gesture @param {number} offset */
  function movePage(gesture, offset) {
    gesture.offset = offset;
    if (!reduced.matches) {
      gesture.surface.main.style.transform = gesture.mode === "pull"
        ? `translateY(${offset}px)`
        : `translateX(${offset}px)`;
    }
  }

  /** @param {Gesture} gesture @param {number} x */
  function moveHighlight(gesture, x) {
    const bar = gesture.surface.tabbar;
    const bounds = bar.getBoundingClientRect();
    const tabs = [...bar.querySelectorAll(".tab")];
    const next = tabs.findIndex((tab) => x < tab.getBoundingClientRect().right + 1);
    const index = next < 0 ? tabs.length - 1 : next;
    if (gesture.next === index) return;
    gesture.next = index;
    const picked = tabs[index].getBoundingClientRect();
    highlight.style.width = `${picked.width}px`;
    highlight.style.transform = `translateX(${picked.left - bounds.left}px)`;
    bar.classList.add("tabbar-dragging");
    tabs.forEach((tab, i) => tab.classList.toggle("tab-previewed", i === index));
    if (!highlight.isConnected) bar.prepend(highlight);
  }

  /** @param {Gesture} gesture @param {HTMLAnchorElement} anchor */
  function preview(gesture, anchor) {
    if (drag !== gesture || !current(gesture) || !anchor.isConnected) return;
    const id = anchor.dataset.dishId;
    if (!id) return;
    gesture.mode = "preview";
    const title = anchor.querySelector(".row-label")?.textContent || "Dish";
    const details = [...anchor.querySelectorAll(".row-detail")]
      .map((detail) => detail.textContent).filter(Boolean).join(" · ");
    const due = anchor.querySelector(".dish-due");
    const source = anchor.querySelector("img")?.src;
    const status = h("p", { class: "action-error", role: "alert" });
    const open = () => {
      closeSheet();
      app.openDish(id);
    };
    let saving = false;
    /** @param {typeof reportWashed} send @param {string} message */
    const submit = (send, message) => async () => {
      if (saving || !app.canWash(id) || !navigator.onLine) return;
      saving = true;
      syncActions();
      status.textContent = "";
      try {
        await send(id);
        tick();
        if (status.isConnected) closeSheet();
        notify(message);
        await app.refresh();
      } catch (error) {
        status.textContent = error instanceof Error ? error.message : "Couldn’t save. Try again.";
        saving = false;
        syncActions();
      }
    };
    const washed = row({
      label: "I Washed It", leading: "check", tile: "green", chevron: false,
      run: submit(reportWashed, "Wash reported. The camera will check."),
    });
    const notDish = row({
      label: "Not a Dish", tone: "danger", chevron: false,
      run: submit(reportNotDish, "Removed from the house’s dish list."),
    });
    const syncActions = () => {
      for (const action of [washed, notDish]) {
        if (action instanceof HTMLButtonElement) action.disabled = saving || !navigator.onLine || !app.canWash(id);
      }
    };
    syncPreview = syncActions;
    syncActions();
    window.addEventListener("offline", syncActions);
    window.addEventListener("online", syncActions);
    tick();
    anchor.focus({ preventScroll: true });
    openSheet(title, [
      source ? h("img", { class: "dish-preview-photo", alt: `Photo of ${title}`, src: source, referrerpolicy: "no-referrer" }) : null,
      h("div", { class: "dish-preview-summary" },
        details ? h("p", {}, details) : null,
        due ? h("span", { class: due.className }, due.textContent) : null),
      group("", [
        row({ label: "Open", leading: "arrow", tile: "blue", run: open }),
        washed,
        row({ label: "Name Who Used It", leading: "person", tile: "gray", run: open }),
        notDish,
      ]),
      status,
    ], { onclose: () => {
      syncPreview = null;
      window.removeEventListener("offline", syncActions);
      window.removeEventListener("online", syncActions);
    } });
  }

  /** @param {Gesture} gesture @param {number} distance */
  function showPull(gesture, distance) {
    const offset = Math.min(88, distance * 0.56);
    movePage(gesture, offset);
    indicator.style.opacity = String(Math.min(1, offset / (pullThreshold * 0.56)));
    indicator.classList.toggle("refresh-ready", distance >= pullThreshold);
    if (!indicator.isConnected) gesture.surface.main.before(indicator);
    indicator.hidden = false;
  }

  /** @param {Gesture} gesture */
  async function pull(gesture) {
    refreshing = true;
    indicator.classList.add("refresh-ready");
    movePage(gesture, 52);
    announce("Refreshing…");
    try {
      await app.refresh();
    } finally {
      refreshing = false;
      indicator.hidden = true;
      indicator.classList.remove("refresh-ready");
      if (gesture.surface.main.style.transform === "translateY(52px)")
        gesture.surface.main.style.transform = "";
    }
  }

  /** @param {Gesture} gesture @param {number} direction @param {()=>void} [commit] */
  async function snap(gesture, direction, commit) {
    const main = gesture.surface.main;
    const axis = gesture.mode === "pull" ? "Y" : "X";
    if (reduced.matches || !gesture.offset) {
      main.style.transform = "";
      if (current(gesture)) commit?.();
      return;
    }
    settling = true;
    const edge = direction * document.documentElement.clientWidth;
    const animation = main.animate([
      { transform: `translate${axis}(${gesture.offset}px)` },
      { transform: `translate${axis}(${commit ? edge : 0}px)` },
    ], { duration: commit ? 150 : 210, easing: "cubic-bezier(.2,.75,.25,1)", fill: "forwards" });
    await animation.finished.catch(() => {});
    main.style.transform = "";
    animation.cancel();
    settling = false;
    if (current(gesture)) commit?.();
    app.idle();
  }

  /** @param {TouchEvent} event @param {boolean} cancelled */
  function end(event, cancelled) {
    const gesture = drag;
    if (!gesture) return;
    const touch = [...event.changedTouches].find((point) => point.identifier === gesture.id);
    if (!touch && !cancelled) return;

    drag = null;
    clearTimeout(gesture.timer);
    if ((gesture.mode || gesture.holdMoved) && touch && !cancelled) {
      if (event.cancelable) event.preventDefault();
      handled = { x: touch.clientX, y: touch.clientY, until: performance.now() + 450 };
    }
    const dx = (touch?.clientX ?? gesture.x) - gesture.x;
    const dy = (touch?.clientY ?? gesture.y) - gesture.y;
    const direction = Math.sign(dx);
    const width = document.documentElement.clientWidth;
    const recent = event.timeStamp - gesture.lastAt < 90;
    const fling = recent && Math.abs(dx) > 24 && gesture.velocity * direction > 0.45;
    const travel = Math.abs(dx) > Math.min(116, width * 0.26) || fling;
    const eligible = !cancelled && current(gesture);

    if (gesture.mode === "bar") {
      const bar = gesture.surface.tabbar;
      const bounds = bar.getBoundingClientRect();
      // Select while the drag highlight still marks the tab, so the pill doesn't slide there again.
      if (eligible && touch && touch.clientY > bounds.top - 36 && touch.clientY < bounds.bottom + 36)
        app.selectTab(gesture.next);
      bar.classList.remove("tabbar-dragging");
      bar.querySelector(".tab-previewed")?.classList.remove("tab-previewed");
      highlight.remove();
    } else if (gesture.mode === "pull") {
      if (eligible && dy >= pullThreshold) void pull(gesture);
      else {
        indicator.hidden = true;
        indicator.classList.remove("refresh-ready");
        void snap(gesture, 0);
      }
    } else if (gesture.mode === "tab" || gesture.mode === "back") {
      const next = gesture.surface.index - direction;
      const canSwitch = next >= 0 && next < app.tabCount;
      const action = gesture.mode === "back"
        ? direction > 0 ? app.back : undefined
        : canSwitch ? () => app.selectTab(next, true) : undefined;
      void snap(gesture, direction, eligible && travel ? action : undefined);
    }
    // Let a normal tap dispatch its click before replaying a deferred redraw.
    setTimeout(app.idle, 0);
  }

  document.addEventListener("touchstart", (event) => {
    if (drag && event.touches.length !== 1) end(event, true);
    if (event.touches.length !== 1) return;
    handled = null;
    if (settling || refreshing || modalOpen() || !(event.target instanceof Element) || !root.contains(event.target))
      return;
    const surface = app.surface();
    if (!surface) return;
    const target = event.target;
    const touch = event.touches[0];
    const fromBar = compact.matches && surface.tabbar.contains(target);
    const inPage = surface.main.contains(target) || target.closest(".navbar");
    if (!fromBar && (!inPage || target.closest(interactive) || ownsHorizontalPan(target, surface.main))) return;
    if (!fromBar && surface.pushed && (touch.clientX > 20 || touch.clientX < 0)) return;
    const gesture = {
      surface, url: location.href, id: touch.identifier,
      fromBar, atTop: window.scrollY <= 0,
      x: touch.clientX, y: touch.clientY, lastX: touch.clientX, lastAt: event.timeStamp,
      velocity: 0, offset: 0, timer: 0, holdMoved: false, mode: null, next: -1,
    };
    drag = gesture;
    const anchor = surface.index === 0 && !surface.pushed ? target.closest(dishRow) : null;
    if (anchor instanceof HTMLAnchorElement)
      gesture.timer = window.setTimeout(() => {
        gesture.timer = 0;
        preview(gesture, anchor);
      }, 450);
  }, { passive: true });

  // Pointer moves can arrive before the browser reports a touchmove.
  document.addEventListener("pointermove", (event) => {
    if (event.pointerType !== "touch" || !drag?.timer ||
        Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < slop) return;
    clearTimeout(drag.timer);
    drag.timer = 0;
    drag.holdMoved = true;
  }, { passive: true });

  document.addEventListener("touchmove", (event) => {
    const gesture = drag;
    if (!gesture) return;
    if (gesture.mode === "preview") {
      if (event.cancelable) event.preventDefault();
      return;
    }
    if (!current(gesture) || event.touches.length !== 1 || (!gesture.fromBar && !event.cancelable)) {
      end(event, true);
      return;
    }
    const touch = event.touches[0];
    const dx = touch.clientX - gesture.x;
    const dy = touch.clientY - gesture.y;
    const x = Math.abs(dx);
    const y = Math.abs(dy);
    const elapsed = event.timeStamp - gesture.lastAt;
    if (elapsed >= 8) {
      gesture.velocity = (touch.clientX - gesture.lastX) / elapsed;
      gesture.lastX = touch.clientX;
      gesture.lastAt = event.timeStamp;
    }

    if (!gesture.mode) {
      if (Math.hypot(dx, dy) < slop) return;
      clearTimeout(gesture.timer);
      if (x >= 1.35 * y && x >= slop) {
        if (gesture.fromBar) gesture.mode = "bar";
        else if (!gesture.surface.pushed) gesture.mode = "tab";
        else if (dx > 0) gesture.mode = "back";
      } else if (!gesture.fromBar && !gesture.surface.pushed && gesture.atTop && window.scrollY <= 0 && dy >= slop && y >= x * 1.35) {
        gesture.mode = "pull";
      }
      if (!gesture.mode) {
        end(event, true);
        return;
      }
    }

    if (event.cancelable) event.preventDefault();
    if (gesture.mode === "bar") moveHighlight(gesture, touch.clientX);
    else if (gesture.mode === "pull") showPull(gesture, Math.max(0, dy));
    else if (gesture.mode === "back") movePage(gesture, Math.max(0, dx));
    else {
      const next = gesture.surface.index - Math.sign(dx);
      const offset = next < 0 || next >= app.tabCount
        ? Math.sign(dx) * 65 * (1 - Math.exp(-x / 160))
        : dx;
      movePage(gesture, offset);
    }
  }, { passive: false });
  document.addEventListener("touchend", (event) => end(event, false), { passive: false });
  document.addEventListener("touchcancel", (event) => end(event, true), { passive: true });
  root.addEventListener("contextmenu", (event) => {
    if (drag && event.target instanceof Element && event.target.closest(dishRow))
      event.preventDefault();
  });
  // A released hold must not also activate the row or a newly revealed button.
  document.addEventListener("click", (event) => {
    if (handled && event.detail && performance.now() < handled.until &&
        Math.hypot(event.clientX - handled.x, event.clientY - handled.y) < 24) {
      handled = null;
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);
  return {
    active: () => Boolean(drag || settling),
    syncPreview: () => syncPreview?.(),
  };
}
