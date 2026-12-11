import { capsule, empty, group, h, heading, icon, avatar, imageURL, mediaSize, photo, row, segmented, when } from "../ui.js";
import { caseOf, dishOf, dishState, isOut, ownerOf, shortTime, since, stakes } from "../dishes.js";
import { casePath, claimPanels, claimsFor, disclosure, write } from "./claims.js";
import { liveButton, notDish, notMeButton, washButton } from "./dish-actions.js";
import { enlarge, flagWrong, layouts, proofsFor, putDownProofs, send } from "./dish-proof.js";
import { openNamingSuggestion, priorPresence } from "./attribution.js";
import { personPath, pointWords } from "./person.js";
import { pointNumber } from "./league-copy.js";
import { verifiedProof } from "./proof.js";
import { footageRow } from "./visit.js";

/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../dishes.js").Item} Item */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {{id:string|number,name:string}} Person */

/** @param {Week} data @param {Item} item @param {Person|null} owner @param {boolean} mine */
function stakesCard(data, item, owner, mine) {
  const ladder = stakes(data, item);
  if (!ladder) return null;
  const { steps, current, worth } = ladder;
  if (steps.length === 1)
    return h("p", { class: "stakes-note" }, `No points if it’s washed by ${shortTime(item.due_at || "", data)}.`);
  const value = (/** @type {number} */ share) =>
    !share ? "0" : worth !== null ? pointNumber(worth * share) : share === 1 ? "Full" : "Half";
  const unit = (/** @type {number} */ share) => share && worth !== null && worth * share <= 1 ? "point" : "points";
  const late = steps[current].share > 0;
  const note = late
    ? mine ? "If someone else washes it, you get full points."
      : owner ? `If you wash it, ${owner.name} gets full points.`
      : "The points go to whoever used it, once they’re named."
    : "";
  return h("section", { class: "group stakes" },
    h("h2", { class: "group-title" }, mine ? "If you wash it" : owner ? `If ${owner.name} washes it` : "Once it’s washed"),
    h("ol", { class: "stakes-steps" }, steps.map((step, i) =>
      h("li", { class: `stakes-step${i < current ? " is-past" : ""}`, "aria-current": i === current ? "step" : null },
        h("span", { class: "stakes-when" }, step.until === null ? "After that" : `By ${shortTime(new Date(step.until).toISOString(), data)}`),
        h("strong", {}, value(step.share)),
        h("span", { class: "stakes-unit" }, unit(step.share))))),
    note ? h("p", { class: "group-note" }, note) : null);
}

/** @param {Visit} visit @param {ScreenContext} context @param {Week} data */
function disputeCard(visit, context, data) {
  const { dispute, resident } = visit;
  if (!dispute) return null;
  const viewer = context.state.me?.resident.id;
  const name = resident?.name || dispute.by.name;
  if (dispute.state !== "open")
    return dispute.state === "upheld"
      ? group("", row({ label: `Settled: ${name} used it`, detail: dispute.settled_by ? `${dispute.settled_by.name} settled it` : "", leading: "check", tile: "gray", static: true }))
      : null;
  const said = String(dispute.by.id) === String(viewer);
  const choices = visit.can_settle
    ? /** @type {const} */ ([["them", `It Was ${name}`], ["not_them", `Not ${name}`]]).map(([decision, label]) =>
        liveButton(context, capsule(label, null, () =>
          void context.mutate(visit, "settle", { decision }, "Settled. The house record is updated."))))
    : [];
  return h("section", { class: "group dispute-card", "data-dish-id": String(visit.id) },
    h("div", { class: "group-rows dispute-cell" },
      h("h2", {}, said ? "You said this wasn’t you" : `${dispute.by.name} says it wasn’t them`),
      h("blockquote", {}, dispute.note),
      h("p", {}, visit.can_settle
        ? "The points are paused. Settle it only if you know."
        : "The points are paused until a housemate who knows settles it."),
      choices.length ? h("div", { class: "capsules" }, choices) : null,
      h("p", { class: "action-error", role: "alert" })),
    dispute.at ? h("p", { class: "group-note" }, `Disputed ${when(dispute.at, data.week.timezone)}`) : null);
}

/** @param {ScreenContext} context @param {Week} data @param {Visit|null} visit @param {Person|null} owner @param {boolean} out */
function peopleRows(context, data, visit, owner, out) {
  const viewer = context.state.me?.resident.id;
  const pending = Boolean(visit && context.state.pending.has(visit.id));
  const naming = visit && !owner && !pending && visit.dispute?.state !== "open" && (visit.can_name || visit.can_split)
    && (!visit.verdict || visit.verdict.kind === "cant_tell") ? visit : null;
  const together = visit && visit.dish_ids.length > 1 ? visit.dish_ids.length : 0;
  const named = [visit?.named_by ? `Named by ${visit.named_by.name}` : "", together ? `${together} dishes together` : ""]
    .filter(Boolean).join(" · ");
  const me = owner && String(owner.id) === String(viewer);
  return [
    owner
      ? context.link(personPath(context, owner.id), { class: "row person-link" },
          avatar(owner.name),
          h("span", { class: "row-text" },
            h("span", { class: "row-label" }, me ? "You used this" : `${owner.name} used this`),
            named ? h("span", { class: "row-detail" }, named) : null),
          h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")))
      : row({ label: pending ? "Saving the name…" : "No one’s named yet", leading: "person", tile: "gray", static: true,
          detail: pending ? "" : naming ? "It counts for nobody until someone is." : out && !visit ? "You can name someone once it’s overdue." : "" }),
    naming && naming.can_name && !together ? write(context, row({ label: "That Was Mine", leading: "check", tile: "green", chevron: false,
      run: () => void context.mutate(naming, "name", { resident_id: viewer, basis: "firsthand" }, "Named you") })) : null,
    naming ? write(context, row({ label: "Name Who Used It", leading: "spark", tile: "blue",
      run: () => void openNamingSuggestion(naming, data, context,
        naming.can_name ? undefined : () => context.navigate(casePath("name", naming.id, naming.dish_ids[0]))) })) : null,
  ];
}

/** @param {ScreenContext} context */
export function dishPage(context) {
  const data = /** @type {Week} */ (context.state.data);
  const id = new URLSearchParams(location.search).get("id") || "";
  const item = data.cleanup_items.find((entry) => String(entry.id) === id) || null;
  const visit = caseOf(data, id);
  if (!item && !visit) return h("div", { class: "dish-page" },
    heading("Dish"),
    empty("This dish isn’t here anymore.", "It may have been put away or the week moved on."));
  const dish = dishOf(data, id);
  const viewer = context.state.me?.resident.id;
  const borrowed = visit && visit.dish_ids.length > 1 && (item || String(visit.dish_ids[0]) !== id);
  const title = item?.title || (borrowed ? dish?.title : visit?.title) || "Dish";
  const place = item?.location || visit?.area || "";
  const paused = visit?.dispute?.state === "open";
  const owner = item && !paused ? ownerOf(data, item) : visit?.resident || null;
  const mine = Boolean(owner) && !paused && String(owner?.id) === String(viewer);
  const out = Boolean(item && isOut(item));
  const state = item ? dishState(item) : null;
  const status = h("p", { class: "dish-status-note", role: "status" });
  const shareText = `${title} · ${place}\n${location.origin}${context.href(`/dish?id=${encodeURIComponent(id)}`)}`;
  const [proof, ...others] = item ? proofsFor(item, dish) : dish && !dish.verified_proof ? putDownProofs(dish) : [];

  /** @type {HTMLElement|null} */
  let media = null;
  if (proof) {
    const image = h("img", { alt: proof.label, hidden: true });
    const wait = h("div", { class: "media-wait" }, "Loading photos…");
    const frame = h("button", {
      type: "button", class: "dish-media", "aria-label": `Enlarge: ${proof.label}`,
      onclick: () => void proof.load().then((file) => enlarge(proof.label, file, status, shareText)),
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
        layouts.set(item?.id ?? id, value);
        context.render();
      }) : null,
      frame);
  } else if (!item && dish?.verified_proof) {
    media = h("div", { class: "dish-hero" }, verifiedProof(dish));
  } else {
    const src = dish?.photo_url || (borrowed ? null : visit?.photo_url) || null;
    const strip = visit?.filmstrip_url || null;
    if (src && imageURL(src)) media = h("div", { class: "dish-hero" }, photo(src, `${title} at ${place}`));
    else if (strip && visit && !borrowed) media = h("div", { class: "dish-hero" }, photo(strip, `${title} at ${place}`, true, false, mediaSize(visit, true)));
  }

  /** @type {File|null} */
  let ready = null;
  const share = item && proof && out ? capsule("Send to House Chat", "share", () => { if (ready) void send(ready, status, shareText); }, "filled") : null;
  if (share) {
    share.disabled = true;
    void proof.load().then((file) => { ready = file; share.disabled = false; })
      .catch(() => { status.textContent = "The photos couldn’t be loaded. Try again."; });
  }
  const notMe = mine ? notMeButton(context, id) : null;
  const buttons = !out || !item ? [notMe]
    : mine ? [washButton(context, item, "filled"), notMe]
    : [share, washButton(context, item, share ? "plain" : "filled")];
  const reporter = item?.reported_by != null && data.standings.find((person) => String(person.resident_id) === String(item.reported_by));
  const points = visit && !paused && (visit.resident || !item) ? (visit.resident ? pointWords(visit.points) : "No points") : "";
  const headline = state
    ? `${mine && out ? "Yours · " : ""}${state.text}`
    : paused ? "Points paused" : points;
  const note = item?.cleanup_status === "still_here" ? "Someone said it was washed, but the camera still sees it."
    : state && !out && reporter ? `${reporter.name} said so ${item?.reported_at ? when(item.reported_at, data.week.timezone).replace(/^Today /, "at ") : ""}`.trim()
    : "";
  const where = item
    ? `${place} · ${!out ? "last seen " : item.visibility === "last_seen" ? "last seen " : "out since "}${since(item, data)}`.replace(/ · $/, "")
    : `${place} · ${when(visit?.at || "", data.week.timezone)}`;

  /** @param {number} at */
  const openRecording = (at) => {
    const query = new URLSearchParams({ at: String(at), from: "cleanup", dish: id });
    if (context.state.selected) query.set("start", context.state.selected);
    context.navigate(`/footage?${query}`, "tab");
  };
  /** @param {string} label @param {number} at */
  const watch = (label, at) => row({ label, leading: "film", tile: "gray", run: () => openRecording(at) });
  const claims = visit ? claimsFor(visit, data) : [];
  const strip = visit?.filmstrip_url || null;
  const clips = item ? [
    item.handling_at ? watch("Watch Clip", item.handling_at) : null,
    ...item.sightings.map(({ at }, index) => watch(
      `${index ? "Still There" : "When the Camera Noticed It"} · ${shortTime(at, data)}`, Date.parse(at) / 1000)),
  ].filter(Boolean) : [];
  const evidence = [
    ...clips,
    !clips.length && visit ? footageRow(visit, context, "cleanup", undefined, { dish: id, latest: Promise.resolve(null) }) : null,
    ...others.map((other) => row({ label: other.key.startsWith("evidence-") ? "See Cleanup Photo"
      : other.key.startsWith("sightings-") ? "See Sighting Photos" : "See Kitchen Photos", leading: "expand", tile: "gray",
      run: () => void other.load().then((file) => enlarge(other.label, file, status, shareText))
        .catch(() => { status.textContent = "The photos couldn’t be loaded. Try again."; }) })),
    visit && claims.length ? disclosure("See the Case Timeline", () => claimPanels(visit, data, context, "cleanup"), { leading: "clock", tile: "gray" }) : null,
    visit && strip && imageURL(strip) && (proof || dish?.photo_url || visit.photo_url)
      ? disclosure("See Arrival Photos", () => photo(strip, `${visit.title} evidence`, true, true, mediaSize(visit, true)),
          { leading: "expand", tile: "gray", className: "record-photos" }) : null,
    mine && share ? row({ label: "Send to House Chat", leading: "share", tile: "blue", chevron: false,
      run: () => { if (ready) void send(ready, status, shareText); } }) : null,
  ];
  const remove = item && out ? row({ label: "Not a Dish", tone: "danger", chevron: false, run: async (event) => {
    const control = /** @type {HTMLButtonElement} */ (event.currentTarget);
    control.disabled = true;
    if (!await notDish(context, item)) liveButton(context, control);
    else if (location.pathname.startsWith("/dish")) context.navigate("/", "pop", true);
  } }) : null;
  if (remove instanceof HTMLButtonElement) liveButton(context, remove);

  return h("div", { class: "dish-page", "data-dish-id": id },
    media,
    h("header", { class: "dish-head" },
      h("h1", { tabindex: "-1" }, title),
      h("p", { class: "dish-where" }, where),
      headline ? h("p", { class: `dish-status tone-${state ? state.tone : paused ? "warn" : "quiet"}` }, headline) : null,
      note ? h("p", { class: "dish-where" }, note) : null),
    visit ? disputeCard(visit, context, data) : null,
    buttons.some(Boolean) ? h("div", { class: "capsules" }, buttons) : null,
    status,
    item && out ? stakesCard(data, item, owner, mine) : null,
    paused ? null : group("", peopleRows(context, data, visit, owner, out)),
    evidence.some(Boolean) ? group("", evidence) : null,
    item ? priorPresence(item.id, item.location, data, openRecording, context.state.offline).section : null,
    remove ? group("", remove) : null,
    item && out && item.sightings[1]?.id && !context.state.offline
      ? group("", row({ label: "Report Wrong Object", tone: "danger", chevron: false, run: () => flagWrong(item, status) }))
      : null,
  );
}
