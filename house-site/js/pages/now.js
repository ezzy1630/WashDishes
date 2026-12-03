import { flagSighting, getCleanupPhoto, getProofJPEG, getSightings, reportNotDish, reportWashed } from "../api.js";
import { button, empty, group, h, heading, icon, imageURL, openSheet, row, segmented, when } from "../ui.js";
import { caseDishes, casePath, reviewCases } from "./claims.js";
import { verifiedProof } from "./proof.js";
import { openNamingSuggestion, priorPresence } from "./attribution.js";

/** @typedef {import("../types.js").Week} Week */
/** @typedef {Week["cleanup_items"][number]} Item */
/** @typedef {Week["dishes"][number]} Dish */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {{key:string, name:string, label:string, views?:[string,string,string][], view?:string, load:() => Promise<File>}} Proof */

const CLEARED = new Set(["verified", "confirmed", "washed_verified", "verified_removed"]);
const REPORTED = new Set(["reported", "pending", "wash_reported", "reported_washed"]);

/** Proof JPEGs survive the 60-second refresh, so opening the share sheet never waits. */
/** @type {Map<string, Promise<File>>} */
const files = new Map();
/** @type {Map<string|number, string>} Which layout each dish shows (two or four photos). */
const layouts = new Map();

/** Drop every cached proof, so the next resident never sees the last one's photos. */
export function clearProofs() {
  files.clear();
  layouts.clear();
}

/** Anything that changes what a proof picture shows: a new name, new evidence or new sightings. @param {Item} item @param {Dish|undefined} dish */
function version(item, dish) {
  return JSON.stringify([item.resident_name || "", item.evidence_id || "", dish?.verified_proof || null,
    item.handling_at || "", item.sightings.map((s) => s.id)]);
}

/** @param {string} key @param {() => Promise<Blob>} load @param {string} name */
function cached(key, load, name) {
  let file = files.get(key);
  if (!file) {
    file = load().then((blob) => blob instanceof File ? blob : new File([blob], name, { type: "image/jpeg" }));
    file.catch(() => files.delete(key));
    files.set(key, file);
  }
  return file;
}

/** Every picture the house has for this dish, strongest evidence first. @param {Item} item @param {Dish|undefined} dish @returns {Proof[]} */
function proofsFor(item, dish) {
  const layout = layouts.get(item.id);
  const v = version(item, dish);
  /** @type {Proof[]} */
  const proofs = [];
  if (dish?.verified_proof) {
    const view = layout === "collage" ? "collage" : "pair";
    const name = `dish-${item.id}-${view}.jpg`;
    const key = `proof-${item.id}-${view}-${v}`;
    proofs.push({ key, name, view, label: `${item.title} in use and still out after the deadline`,
      views: [["pair", "2 Photos", "Two photos"], ["collage", "4 Photos", "Four photos"]],
      load: () => cached(key, () => getProofJPEG(item.id, view), name) });
  }
  if (item.handling_at) {
    const view = layout === "sequence" ? "sequence" : "activity";
    const name = `kitchen-${item.id}-${view}.jpg`;
    const key = `handling-${item.id}-${view}-${v}`;
    proofs.push({ key, name, view, label: `${item.title} being handled, then still out later`,
      views: [["activity", "2 Photos", "Two photos"], ["sequence", "4 Photos", "Four photos"]],
      load: () => cached(key, () => getSightings(item.id, new AbortController().signal, view), name) });
  }
  if (item.sightings.length === 2) {
    const name = `kitchen-sightings-${item.id}.jpg`;
    const key = `sightings-${item.id}-${v}`;
    proofs.push({ key, name, label: `${item.title} seen at ${item.location}, then still there after the deadline`,
      load: () => cached(key, () => getSightings(item.id, new AbortController().signal), name) });
  }
  if (item.evidence_id) {
    const evidence = item.evidence_id;
    const name = `kitchen-${item.id}-photo.jpg`;
    const key = `evidence-${item.id}-${v}`;
    proofs.push({ key, name, label: `${item.title} at ${item.location}`,
      load: () => cached(key, () => getCleanupPhoto(item.id, evidence, new AbortController().signal), name) });
  }
  return proofs;
}

/** @param {number} ms */
function span(ms) {
  const minutes = Math.max(1, Math.round(ms / 60000));
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

/** @param {Item} item @returns {{text:string, short:string, tone:'danger'|'warn'|'good'|'quiet', overdue:boolean}} */
function state(item) {
  if (CLEARED.has(item.cleanup_status)) return { text: "Put away", short: "Put away", tone: "good", overdue: false };
  if (REPORTED.has(item.cleanup_status)) return { text: "Wash reported", short: "Reported", tone: "good", overdue: false };
  if (item.cleanup_status === "still_here") {
    const late = Boolean(item.due_at && Date.parse(item.due_at) <= Date.now());
    return { text: "Still here", short: "Still here", tone: late ? "danger" : "warn", overdue: late };
  }
  if (!item.due_at) return { text: "Out", short: "Out", tone: "quiet", overdue: false };
  const left = Date.parse(item.due_at) - Date.now();
  return left <= 0
    ? { text: `Overdue by ${span(-left)}`, short: `${span(-left)} late`, tone: "danger", overdue: true }
    : { text: `Due in ${span(left)}`, short: `${span(left)} left`, tone: "warn", overdue: false };
}

/** @param {Item} item */
const isOut = (item) => !CLEARED.has(item.cleanup_status) && !REPORTED.has(item.cleanup_status);

/** Overdue dishes first, then the ones closest to their deadline. @param {Item} a @param {Item} b */
function byUrgency(a, b) {
  const due = (/** @type {Item} */ item) => item.due_at ? Date.parse(item.due_at) : Infinity;
  return due(a) - due(b) || Number(a.id) - Number(b.id);
}

/** Dishes the camera found that still count against the house, for the tab badge. @param {Week} data */
export function overdueCount(data) {
  return data.cleanup_items.filter((item) => isOut(item) && state(item).overdue).length;
}

/** What the time-dependent text on Dishes says right now; a change means the page is stale. @param {Week} data */
export function clockKey(data) {
  return data.cleanup_items.filter(isOut).map((item) => state(item).short).join("|");
}

/** Called straight from the tap, with the file already loaded, so the share sheet keeps the gesture. @param {File} file @param {HTMLElement} status */
async function send(file, status) {
  status.textContent = "";
  if (typeof navigator.share === "function" && navigator.canShare?.({ files: [file] })) {
    try {
      await navigator.share({ files: [file] });
      return;
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
    }
  }
  const url = URL.createObjectURL(file);
  const link = h("a", { href: url, download: file.name, hidden: true });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  status.textContent = "Saved the JPEG. Attach it in Messages.";
}

/** @param {Week} data @param {string|number} id */
const dishOf = (data, id) => data.dishes.find((d) => String(d.id) === String(id));
/** @param {Item} item @param {Week} data */
function since(item, data) {
  const dish = dishOf(data, item.id);
  const at = item.visibility === "last_seen" ? item.last_seen_at : dish?.out_since || item.last_seen_at;
  return at ? when(at, data.week.timezone).replace(/^Today /, "") : "";
}

/** A dish row: photo, what and where, and how long it has left. @param {ScreenContext} context @param {Week} data @param {Item} item */
function dishRow(context, data, item) {
  const dish = dishOf(data, item.id);
  const now = state(item);
  const out = isOut(item);
  const src = imageURL(dish?.photo_url || null);
  const thumb = src
    ? h("img", { class: "dish-thumb", src: thumbnail(src), alt: "", width: 56, height: 56, loading: "lazy", decoding: "async", referrerpolicy: "no-referrer" })
    : h("span", { class: "dish-thumb dish-thumb-empty", "aria-hidden": "true" }, icon("dish"));
  const hidden = out && item.visibility === "last_seen";
  const where = !out ? item.location : `${item.location} · ${hidden ? "last seen " : ""}${since(item, data)}`;
  const who = hidden ? "Removal unconfirmed"
    : item.resident_name ? `Used by ${item.resident_name}` : out ? "No one named" : "";
  return context.link(`/dish?id=${encodeURIComponent(String(item.id))}`,
    { class: "row dish-row", id: `cleanup-${item.id}`, "data-dish-id": String(item.id) },
    thumb,
    h("span", { class: "row-text" },
      h("span", { class: "row-label" }, item.title),
      h("span", { class: "row-detail" }, where),
      who ? h("span", { class: "row-detail" }, who) : null),
    h("span", { class: `dish-due tone-${now.tone}` }, now.short),
    h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")),
  );
}

/** @param {string} src */
function thumbnail(src) {
  const url = new URL(src, location.origin);
  // The media route serves one thumbnail size and rejects any other width (house.py media()).
  if (url.pathname.startsWith("/house/media/")) url.searchParams.set("w", "640");
  return url.href;
}

/** Dishes still waiting for a name. Clear ones lead; hard-to-see ones stay reachable once nothing clear is left. @param {ScreenContext} context @param {Week} data */
function namingRow(context, data) {
  const { state: app } = context;
  if (data.week.closed) return null;
  const waiting = reviewCases(data).filter((v) => !v.resident && (v.can_name || v.can_split)
    && (!v.verdict || v.verdict.kind === "cant_tell") && !app.skipped.has(v.id) && !app.pending.has(v.id));
  const clear = (/** @type {typeof waiting[number]} */ v) =>
    v.evidence !== "weak" || caseDishes(v, data).some((dish) => dish.verified_proof);
  const dishes = (/** @type {typeof waiting} */ visits) => new Set(visits.flatMap((visit) =>
    caseDishes(visit, data).filter((dish) => dish.can_name).map((dish) => dish.id))).size;
  const count = dishes(waiting.filter(clear));
  const hard = count ? 0 : dishes(waiting.filter((v) => !clear(v)));
  if (!count && !hard) return null;
  const label = count
    ? `${count} ${count === 1 ? "dish needs" : "dishes need"} a name`
    : `${hard} hard-to-see ${hard === 1 ? "dish" : "dishes"} to check`;
  const open = row({
    label, leading: "person", tile: "blue", value: String(count || hard),
    href: context.href("/name"),
    run: (event) => { event.preventDefault(); context.navigate("/name"); },
  });
  open.classList.add("naming-row");
  // The count repeats the label's number; screen readers hear it once.
  open.querySelector(".row-value")?.setAttribute("aria-hidden", "true");
  return group("", open);
}

/** @param {ScreenContext} context */
export function nowPage(context) {
  const data = /** @type {Week} */ (context.state.data);
  const items = [...data.cleanup_items].sort(byUrgency);
  const out = items.filter(isOut);
  const cleared = items.filter((item) => !isOut(item));
  const overdue = out.filter((item) => state(item).overdue).length;
  const subtitle = out.length
    ? `${out.length} out${overdue ? ` · ${overdue} overdue` : ""}`
    : "";
  const paused = !context.state.offline && data.coverage?.state === "paused";
  return h("div", { class: "now-page" },
    heading("Dishes", subtitle),
    paused ? group("", h("div", { class: "row row-static", role: "status" },
      h("span", { class: "row-icon tile-orange" }, icon("alert")),
      h("span", { class: "row-text" },
        h("span", { class: "row-label" }, "Dish detection is paused"),
        h("span", { class: "row-detail" }, data.coverage?.message || "The camera is still recording.")))) : null,
    out.length
      ? group("Left out", out.map((item) => dishRow(context, data, item)))
      : h("section", { class: "unavailable", "aria-label": "Kitchen’s clear" },
          h("span", { class: "unavailable-icon" }, icon("check")),
          h("h2", {}, "Kitchen’s clear"),
          h("p", {}, "The camera doesn’t see any dishes left out.")),
    namingRow(context, data),
    !out.length && data.recent_proof ? h("section", { class: "group" },
      h("h2", { class: "group-title" }, "Latest proof"),
      h("div", { class: "group-rows media-cell" },
        verifiedProof(data.recent_proof),
        h("p", { class: "media-caption" }, `${data.recent_proof.title} · ${data.recent_proof.location}`))) : null,
    cleared.length ? group("Recently cleared", cleared.map((item) => dishRow(context, data, item))) : null,
  );
}

/** One dish, pushed from the list: the proof, the send button, then the details and what you can do. @param {ScreenContext} context */
export function dishPage(context) {
  const data = /** @type {Week} */ (context.state.data);
  const id = new URLSearchParams(location.search).get("id") || "";
  const item = data.cleanup_items.find((i) => String(i.id) === id);
  if (!item) return h("div", { class: "dish-page" },
    heading("Dish"),
    empty("This dish isn’t here anymore.", "It may have been put away or the week moved on."));
  const dish = dishOf(data, item.id);
  const now = state(item);
  const out = isOut(item);
  const [proof, ...others] = proofsFor(item, dish);
  const status = h("p", { class: "dish-status-note", role: "status" });
  const zone = data.week.timezone;

  /** @type {HTMLElement|null} */
  let media = null;
  if (proof) {
    const image = h("img", { alt: proof.label, hidden: true });
    const wait = h("div", { class: "media-wait" }, "Loading photos…");
    const frame = h("button", {
      type: "button", class: "dish-media", "aria-label": `Enlarge: ${proof.label}`,
      onclick: () => void proof.load().then((file) => enlarge(proof.label, file, status)),
    }, image, wait);
    void proof.load().then((file) => {
      const url = URL.createObjectURL(file);
      image.onload = () => URL.revokeObjectURL(url);
      image.src = url;
      image.hidden = false;
      wait.remove();
    }).catch(() => { wait.textContent = "Photos unavailable right now."; });
    media = h("div", { class: "dish-hero" },
      proof.views ? segmented("Number of photos", proof.views.map(([value, label]) => ({ value, label })), proof.view || "", (value) => {
        layouts.set(item.id, value);
        context.render();
      }) : null,
      frame);
  } else if (dish?.photo_url && imageURL(dish.photo_url)) {
    const src = /** @type {string} */ (imageURL(dish.photo_url));
    media = h("div", { class: "dish-hero" }, h("div", { class: "dish-media" },
      h("img", { src, alt: `${item.title} at ${item.location}`, referrerpolicy: "no-referrer" })));
  }

  /** @type {File|null} */
  let ready = null;
  // Send stays off until the JPEG is in hand: awaiting a download inside the tap would cost the share sheet its gesture.
  const share = proof && out ? button("", () => { if (ready) void send(ready, status); }, "primary") : null;
  if (share) {
    share.append(icon("share"), "Send to House Chat");
    share.disabled = true;
    void proof?.load().then((file) => { ready = file; share.disabled = false; })
      .catch(() => { status.textContent = "The photos couldn’t be loaded. Try again."; });
  }

  const naming = reviewCases(data).find((visit) => (!visit.verdict || visit.verdict.kind === "cant_tell")
    && caseDishes(visit, data).some((d) => String(d.id) === String(item.id) && d.can_name));

  const due = item.due_at ? when(item.due_at, zone).replace(/^Today /, "") : "";
  const info = [
    row({ label: "Where", value: item.location, chevron: false, static: true }),
    since(item, data) ? row({ label: item.visibility === "last_seen" ? "Last seen" : "Out since", value: since(item, data), chevron: false, static: true }) : null,
    out && due ? row({ label: "Due", value: due, chevron: false, static: true }) : null,
    row({ label: "Used by", value: item.resident_name || "No one named", chevron: false, static: true }),
  ];

  /** @param {number} at */
  const openRecording = (at) => context.navigate(`/footage?${new URLSearchParams({ at: String(at), from: "cleanup", dish: String(item.id) })}`, "tab");
  /** @param {string} label @param {number} at */
  const watch = (label, at) => row({ label, leading: "film", tile: "gray", run: () => openRecording(at) });
  /** @param {typeof reportWashed} save @param {() => void} after */
  const submit = (save, after) => async () => {
    if (!navigator.onLine || context.state.offline || cleanupActions.some((action) => action.disabled)) return;
    cleanupActions.forEach((action) => { action.disabled = true; });
    try {
      await save(item.id);
      after();
      await context.refresh();
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : "Couldn’t save. Try again.";
      cleanupActions.forEach((action) => { action.disabled = context.state.offline; });
    }
  };
  const wash = row({ label: "I Washed It", leading: "check", tile: "green", chevron: false,
    run: submit(reportWashed, () => { status.textContent = "Wash reported. The camera will check."; }) });
  const notDish = row({ label: "Not a Dish", tone: "danger", chevron: false,
    run: submit(reportNotDish, () => {
      if (status.isConnected) context.navigate("/", "pop", true);
    }) });
  const cleanupActions = [wash, notDish].filter((action) => action instanceof HTMLButtonElement);
  cleanupActions.forEach((action) => { action.disabled = context.state.offline || !navigator.onLine; });
  const actions = [
    out ? wash : null,
    naming && !item.resident_name ? row({ label: "Name Who Used It", leading: "person", tile: "blue",
      // A confident suggestion opens as a one-tap sheet; otherwise the full naming page.
      run: () => void openNamingSuggestion(naming, data, context, () => context.navigate(casePath("name", naming.id, item.id))) }) : null,
    item.handling_at ? watch("Watch Clip", item.handling_at) : null,
    ...item.sightings.map(({ at }, index) => watch(
      `${index ? "Still There" : "When the Camera Noticed It"} · ${when(at, zone).replace(/^Today /, "")}`,
      Date.parse(at) / 1000)),
    // Weaker evidence stays one tap away behind the strongest picture.
    ...others.map((other) => row({ label: other.key.startsWith("evidence-") ? "See Cleanup Photo"
      : other.key.startsWith("sightings-") ? "See Sighting Photos" : "See Kitchen Photos", leading: "expand", tile: "gray",
      run: () => void other.load().then((file) => enlarge(other.label, file, status))
        .catch(() => { status.textContent = "The photos couldn’t be loaded. Try again."; }) })),
  ];

  return h("div", { class: "dish-page", "data-dish-id": String(item.id) },
    media,
    h("header", { class: "dish-head" },
      h("h1", { tabindex: "-1" }, item.title),
      h("p", { class: `dish-status tone-${now.tone}` }, now.text)),
    share ? h("div", { class: "dish-send" }, share) : null,
    status,
    group("", info),
    actions.some(Boolean) ? group("", actions, out ? "Tap I Washed It once it’s clean. The camera checks that it’s gone." : "") : null,
    out ? group("", notDish) : null,
    priorPresence(item.id, item.location, data, openRecording, context.state.offline).section,
    out && item.sightings[1]?.id && !context.state.offline
      ? group("", row({ label: "Report Wrong Object", tone: "danger", chevron: false, run: () => flagWrong(item, status) }))
      : null,
  );
}

/** @param {string} label @param {File} file @param {HTMLElement} status */
function enlarge(label, file, status) {
  const url = URL.createObjectURL(file);
  const picture = h("img", { class: "proof-collage", src: url, alt: label });
  const share = button("", () => void send(file, status), "primary");
  share.append(icon("share"), "Send to House Chat");
  openSheet(label, [h("figure", { class: "proof-sheet" }, picture), h("div", { class: "proof-actions" }, share)],
    { onclose: () => URL.revokeObjectURL(url) });
}

/** @param {Item} item @param {HTMLElement} status */
async function flagWrong(item, status) {
  const evidence = item.sightings[1]?.id;
  if (!evidence) return;
  try {
    await flagSighting(item.id, evidence);
    status.textContent = "Flag saved for camera review.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Couldn’t save. Try again.";
  }
}
