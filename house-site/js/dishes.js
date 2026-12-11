import { reviewCases } from "./pages/claims.js";
import { when } from "./ui.js";

/** @typedef {import("./types.js").Week} Week */
/** @typedef {import("./types.js").Visit} Visit */
/** @typedef {Week["cleanup_items"][number]} Item */
/** @typedef {Week["dishes"][number]} Dish */
/** @typedef {string|number|undefined} PersonId */

const CLEARED = new Set(["verified", "confirmed", "washed_verified", "verified_removed"]);
const REPORTED = new Set(["reported", "pending", "wash_reported", "reported_washed"]);
const HOUR = 3600000;

/** @param {number} ms */
function span(ms) {
  const minutes = Math.max(1, Math.round(ms / 60000));
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours}h ${minutes % 60}m` : `${hours}h`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

/** @param {Item} item @returns {{text:string, short:string, tone:'danger'|'warn'|'good'|'quiet', overdue:boolean}} */
export function dishState(item) {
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
export const isOut = (item) => !CLEARED.has(item.cleanup_status) && !REPORTED.has(item.cleanup_status);

/** @param {Item} a @param {Item} b */
export function byUrgency(a, b) {
  const due = (/** @type {Item} */ item) => item.due_at ? Date.parse(item.due_at) : Infinity;
  return due(a) - due(b) || Number(a.id) - Number(b.id);
}

/** @param {Week} data */
export function clockKey(data) {
  return data.cleanup_items.filter(isOut).map((item) => dishState(item).short).join("|");
}

/** @param {Week} data @param {string|number} id */
export const dishOf = (data, id) => data.dishes.find((dish) => String(dish.id) === String(id));

/** @param {Week} data @param {string|number} id @returns {Visit|null} */
export const caseOf = (data, id) =>
  reviewCases(data).find((visit) => visit.dish_ids.some((dish) => String(dish) === String(id))) || null;

/** @param {Week} data @param {Item} item */
export function ownerOf(data, item) {
  const dish = dishOf(data, item.id);
  if (dish?.dispute?.state === "open") return null;
  if (dish?.resident) return dish.resident;
  const person = item.resident_name && data.standings.find((row) => row.name === item.resident_name);
  return person ? { id: person.resident_id, name: person.name } : null;
}

/** @param {Week} data @param {Item} item @param {PersonId} viewer */
export function isMine(data, item, viewer) {
  const owner = ownerOf(data, item);
  return Boolean(owner) && String(owner?.id) === String(viewer);
}

/** @param {Week} data @param {PersonId} viewer */
export const dishesOf = (data, viewer) => reviewCases(data).filter((visit) =>
  visit.resident && String(visit.resident.id) === String(viewer));

/** @param {Week} data */
export const toSettle = (data) => reviewCases(data).filter((visit) =>
  visit.dispute?.state === "open" && visit.can_settle);

/** @param {Week} data @param {PersonId} viewer */
export function waitingOn(data, viewer) {
  return data.cleanup_items.filter((item) => isOut(item) && isMine(data, item, viewer)).length + toSettle(data).length;
}

/** @param {Item} item @param {Week} data */
export function since(item, data) {
  const dish = dishOf(data, item.id);
  const at = item.visibility === "last_seen" ? item.last_seen_at : dish?.out_since || item.last_seen_at;
  return at ? shortTime(at, data) : "";
}

/** @param {string} at @param {Week} data */
export const shortTime = (at, data) => when(at, data.week.timezone).replace(/^Today /, "");

/** @param {string} src */
export function thumbnail(src) {
  const url = new URL(src, location.origin);
  if (url.pathname.startsWith("/house/media/")) url.searchParams.set("w", "640");
  return url.href;
}

/** @param {number} created @param {string} timezone */
function fullPointsAt(created, timezone) {
  const clock = new Intl.DateTimeFormat("en-US", {
    hour: "numeric", minute: "numeric", hourCycle: "h23", timeZone: timezone,
  }).formatToParts(created);
  const part = (/** @type {string} */ type) => Number(clock.find((p) => p.type === type)?.value);
  const untilSix = ((6 - part("hour") - part("minute") / 60 + 24) % 24 || 24) * HOUR;
  return created + Math.min(6 * HOUR, untilSix);
}

/** @param {Week} data @param {Item} item */
export function stakes(data, item) {
  if (!item.due_at || !isOut(item)) return null;
  const dish = dishOf(data, item.id);
  const due = Date.parse(dish?.due_at || item.due_at);
  const full = dish ? fullPointsAt(Date.parse(dish.out_since), data.week.timezone) : null;
  const { weights } = data.rules;
  const single = dish && !/^\d|,| and /.test(item.title);
  const worth = single ? (dish.kind === "pan" ? weights.pan : dish.kind === "pot" ? weights.pot : weights.default) : null;
  const now = Date.now();
  /** @type {{until:number|null, share:0|0.5|1}[]} */
  const steps = [{ until: due, share: 0 }];
  if (full !== null) {
    if (full > due) steps.push({ until: full, share: 0.5 });
    steps.push({ until: null, share: 1 });
  }
  const current = steps.findIndex((step) => step.until === null || now <= step.until);
  return current < 0 ? null : { steps, current, worth };
}
