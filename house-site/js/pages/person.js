import { avatar, empty, group, h, icon, imageURL, previewURL, when } from "../ui.js";
import { dishesOf } from "../dishes.js";
import { pointNumber } from "./league-copy.js";

/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */

const places = new Intl.PluralRules("en-US", { type: "ordinal" });
/** @param {number} n */
function ordinal(n) {
  /** @type {Record<string,string>} */
  const suffix = { one: "st", two: "nd", few: "rd", other: "th" };
  return `${n}${suffix[places.select(n)]}`;
}
/** @param {number} n */
export const pointWords = (n) => `${pointNumber(n)} ${n === 1 || n === 0.5 ? "point" : "points"}`;

/** @param {Week} data @param {string|number|undefined} id */
export function placeOf(data, id) {
  const me = data.standings.find((row) => String(row.resident_id) === String(id));
  const points = me?.points ?? 0;
  const ahead = data.standings.filter((row) => row.points > points).length;
  const tied = data.standings.filter((row) => row.points === points).length > 1;
  return {
    points,
    words: points ? `${pointWords(points)} · ${tied ? "tied for " : ""}${ordinal(ahead + 1)} of ${data.standings.length}` : "No points",
  };
}

/** @param {Week} data @param {string|number|undefined} id */
export function dutyOf(data, id) {
  if (!data.rules.enabled) return "";
  if (!data.week.closed && data.on_duty && String(data.on_duty.resident_id) === String(id)) return "On kitchen duty this week";
  if (data.pick.state === "pick" && String(data.pick.resident_id) === String(id))
    return data.week.closed ? "Picked for kitchen duty" : "On track for kitchen duty next week";
  return "";
}

/** @param {ScreenContext} context @param {string|number} id */
export function dishPath(context, id) {
  const query = new URLSearchParams({ id: String(id) });
  if (context.state.selected) query.set("start", context.state.selected);
  return `/dish?${query}`;
}
/** @param {ScreenContext} context @param {string|number} id */
export function personPath(context, id) {
  const query = new URLSearchParams({ id: String(id) });
  if (context.state.selected) query.set("start", context.state.selected);
  return `/person?${query}`;
}

/** @param {string|null} photo */
export function dishThumb(photo) {
  const src = imageURL(photo);
  return src
    ? h("img", { class: "dish-thumb", src: previewURL(src), alt: "", width: 56, height: 56, loading: "lazy", decoding: "async", referrerpolicy: "no-referrer" })
    : h("span", { class: "dish-thumb dish-thumb-empty", "aria-hidden": "true" }, icon("dish"));
}

/** @param {ScreenContext} context @param {Week} data @param {Visit} visit @param {string} [label] */
export function caseRow(context, data, visit, label = visit.title) {
  const { dispute } = visit;
  const open = dispute?.state === "open";
  const note = label !== visit.title ? ""
    : open ? `Disputed: ${dispute.by.name} says no`
    : dispute?.state === "upheld" ? "Disputed, and it was theirs"
    : visit.named_by ? `Named by ${visit.named_by.name}` : "";
  return context.link(dishPath(context, visit.dish_ids[0]), { class: "row dish-row", "data-case-id": String(visit.id) },
    dishThumb(visit.photo_url),
    h("span", { class: "row-text" },
      h("span", { class: "dish-line" },
        h("span", { class: "row-label" }, label),
        h("span", { class: `dish-due${open ? " tone-warn" : ""}` }, open ? "Paused" : `${pointNumber(visit.points)} ${visit.points === 1 ? "pt" : "pts"}`)),
      h("span", { class: "row-detail" }, label !== visit.title ? visit.title : `${visit.area} · ${when(visit.at, data.week.timezone)}`),
      note ? h("span", { class: "row-detail" }, note) : null),
    h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")));
}

/** @param {Week} data @param {string|number|undefined} id @param {string} name */
export function profile(data, id, name) {
  const duty = dutyOf(data, id);
  return h("header", { class: "profile" },
    avatar(name),
    h("h1", { tabindex: "-1" }, name),
    h("p", {}, `${placeOf(data, id).words} ${data.week.closed ? "that week" : "this week"}`),
    duty ? h("p", { class: "profile-duty" }, duty) : null);
}

/** @param {ScreenContext} context */
export function personPage(context) {
  const data = /** @type {Week} */ (context.state.data);
  const id = new URLSearchParams(location.search).get("id") || "";
  const person = data.standings.find((row) => String(row.resident_id) === id);
  if (!person) return h("div", { class: "person-page" }, empty("No housemate here.", "Go back to League and pick someone."));
  const dishes = dishesOf(data, id);
  return h("div", { class: "person-page" },
    profile(data, id, person.name),
    dishes.length
      ? group(data.week.closed ? "Dishes that week" : "Dishes this week", dishes.map((visit) => caseRow(context, data, visit)))
      : empty(data.week.closed ? "Nothing that week." : "Nothing this week.", `No dishes are in ${person.name}’s name.`));
}
