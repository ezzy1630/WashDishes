import { avatar, group, h, heading, icon, row } from "../ui.js";
import { byUrgency, dishOf, dishState, isMine, isOut, ownerOf, shortTime, since, stakes, toSettle } from "../dishes.js";
import { caseDishes, reviewCases } from "./claims.js";
import { notMeButton, washButton } from "./dish-actions.js";
import { caseRow, dishPath, dishThumb, dutyOf, placeOf } from "./person.js";
import { pointNumber } from "./league-copy.js";
import { verifiedProof } from "./proof.js";

/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../dishes.js").Item} Item */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */

/** @param {ScreenContext} context @param {Week} data @param {Item} item */
function dishRow(context, data, item) {
  const dish = dishOf(data, item.id);
  const now = dishState(item);
  const out = isOut(item);
  const viewer = context.state.me?.resident.id;
  const owner = ownerOf(data, item);
  const mine = isMine(data, item, viewer);
  const hidden = out && item.visibility === "last_seen";
  const where = !out ? item.location : `${item.location} · ${hidden ? "last seen " : ""}${since(item, data)}`;
  const reporter = item.reported_by != null && data.standings.find((person) => String(person.resident_id) === String(item.reported_by));
  const who = !out ? (reporter ? `${String(reporter.resident_id) === String(viewer) ? "You" : reporter.name} said it’s washed` : "")
    : mine ? (dish?.named_by ? `Named by ${dish.named_by.name}` : "You used this")
    : owner ? `Used by ${owner.name}`
    : dish?.dispute?.state === "open" ? `${dish.dispute.by.name} says it wasn’t them`
    : hidden ? "Might be gone already" : "No one named";
  return context.link(dishPath(context, item.id),
    { class: "row dish-row", id: `cleanup-${item.id}`, "data-dish-id": String(item.id) },
    dishThumb(dish?.photo_url || null),
    h("span", { class: "row-text" },
      h("span", { class: "dish-line" },
        h("span", { class: "row-label" }, item.title),
        h("span", { class: `dish-due tone-${now.tone}` }, now.short)),
      h("span", { class: "row-detail" }, where),
      who ? h("span", { class: "row-detail" }, who) : null),
    h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")),
  );
}

/** @param {Week} data @param {Item} item */
function stakesLine(data, item) {
  const ladder = stakes(data, item);
  if (!ladder) return "Wash it and it comes off your list.";
  const { steps, current, worth } = ladder;
  const step = steps[current];
  const amount = (/** @type {number} */ share) => worth === null ? (share === 1 ? "full points" : "half points")
    : `${pointNumber(worth * share)} ${worth * share <= 1 ? "point" : "points"}`;
  const by = step.until === null ? "" : shortTime(new Date(step.until).toISOString(), data);
  if (!step.share) return `No points if you wash it by ${by}.`;
  if (step.share === 1) return `It’s at ${amount(1)} now and won’t go higher.`;
  return `Only ${amount(0.5)} if you wash it by ${by}. After that it’s ${amount(1)}.`;
}

/** @param {ScreenContext} context @param {Week} data @param {Item} item */
function yourDish(context, data, item) {
  return h("article", { class: "your-dish" },
    dishRow(context, data, item),
    h("p", { class: "your-stakes" }, stakesLine(data, item)),
    h("div", { class: "capsules" }, washButton(context, item, "filled"), notMeButton(context, item.id)));
}

/** @param {ScreenContext} context @param {Week} data */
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
    label, leading: "person", tile: "blue",
    href: context.href("/name"),
    run: (event) => { event.preventDefault(); context.navigate("/name"); },
  });
  open.classList.add("naming-row");
  return open;
}

/** @param {ScreenContext} context @param {Week} data */
function weekRows(context, data) {
  const me = context.state.me?.resident;
  if (!me) return null;
  /** @param {string} path @param {string} name @param {string} label @param {string} detail */
  const line = (path, name, label, detail) => h("a", { class: "row person-link", href: context.href(path),
    onclick: (/** @type {MouseEvent} */ event) => { event.preventDefault(); context.navigate(path, "tab"); } },
    avatar(name),
    h("span", { class: "row-text" },
      h("span", { class: "row-label" }, label),
      detail ? h("span", { class: "row-detail" }, detail) : null),
    h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")));
  const duty = dutyOf(data, me.id);
  const { words, points } = placeOf(data, me.id);
  const other = data.rules.enabled && data.on_duty && String(data.on_duty.resident_id) !== String(me.id) ? data.on_duty : null;
  return group("This week", [
    line("/mine", me.name, duty ? `You’re ${duty[0].toLowerCase()}${duty.slice(1).replace(/ this week$/, "")}`
      : points ? `You have ${words.split(" · ")[0]}` : "You have no points",
      duty ? words : points ? words.split(" · ")[1] : ""),
    other ? line("/league", other.name, `${other.name}’s on kitchen duty`, "") : null,
  ]);
}

/** @param {ScreenContext} context */
export function nowPage(context) {
  const data = /** @type {Week} */ (context.state.data);
  const viewer = context.state.me?.resident.id;
  const items = [...data.cleanup_items].sort(byUrgency);
  const out = items.filter(isOut);
  const cleared = items.filter((item) => !isOut(item));
  const yours = out.filter((item) => isMine(data, item, viewer));
  const others = out.filter((item) => !yours.includes(item));
  const overdue = out.filter((item) => dishState(item).overdue).length;
  const subtitle = out.length
    ? `${out.length} out${overdue ? ` · ${overdue} overdue` : ""}`
    : "";
  const paused = !context.state.offline && data.coverage?.state === "paused";
  const answers = [
    ...toSettle(data).map((visit) => caseRow(context, data, visit, `Did ${visit.resident?.name || "they"} use this?`)),
    namingRow(context, data),
  ].filter(Boolean);
  return h("div", { class: "now-page" },
    heading("Dishes", subtitle),
    paused ? group("", h("div", { class: "row row-static", role: "status" },
      h("span", { class: "row-icon tile-orange" }, icon("alert")),
      h("span", { class: "row-text" },
        h("span", { class: "row-label" }, "Dish detection is paused"),
        h("span", { class: "row-detail" }, data.coverage?.message || "The camera is still recording.")))) : null,
    yours.length ? h("section", { class: "group yours" },
      h("h2", { class: "group-title" }, yours.length === 1 ? "This one’s yours" : "These are yours"),
      h("div", { class: "group-rows" }, yours.map((item) => yourDish(context, data, item)))) : null,
    others.length ? group("Left out", others.map((item) => dishRow(context, data, item))) : null,
    out.length ? null : h("section", { class: "unavailable", "aria-label": "Kitchen’s clear" },
      h("span", { class: "unavailable-icon" }, icon("check")),
      h("h2", {}, "Kitchen’s clear"),
      h("p", {}, "The camera doesn’t see any dishes left out.")),
    answers.length ? group("Needs an answer", answers) : null,
    weekRows(context, data),
    !out.length && data.recent_proof ? h("section", { class: "group" },
      h("h2", { class: "group-title" }, "Latest proof"),
      h("div", { class: "group-rows media-cell" },
        verifiedProof(data.recent_proof),
        h("p", { class: "media-caption" }, `${data.recent_proof.title} · ${data.recent_proof.location}`))) : null,
    cleared.length ? group("Recently cleared", cleared.map((item) => dishRow(context, data, item))) : null,
  );
}
