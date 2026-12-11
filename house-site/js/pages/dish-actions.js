import { reportNotDish, reportWashed } from "../api.js";
import { tick } from "../gestures.js";
import { capsule, notify } from "../ui.js";
import { caseOf } from "../dishes.js";
import { disputeSheet } from "./visit.js";

/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {import("../dishes.js").Item} Item */

/** @type {Set<string>} */
const saving = new Set();

/** @param {ScreenContext} context */
const reachable = (context) => navigator.onLine && !context.state.offline;

/** @param {ScreenContext} context @param {Item} item @param {typeof reportWashed} save @param {string} message */
async function report(context, item, save, message) {
  const id = String(item.id);
  if (saving.has(id) || !reachable(context)) return false;
  saving.add(id);
  try {
    await save(item.id);
    tick();
    notify(message);
    await context.refresh();
    return true;
  } catch (error) {
    notify(error instanceof Error ? error.message : "Couldn’t save. Try again.");
    return false;
  } finally {
    saving.delete(id);
  }
}

/** @param {ScreenContext} context @param {Item} item */
export const washed = (context, item) => report(context, item, reportWashed, "Wash reported. The camera will check.");
/** @param {ScreenContext} context @param {Item} item */
export const notDish = (context, item) => report(context, item, reportNotDish, "Removed from the house’s dish list.");

/** @template {HTMLButtonElement} T @param {ScreenContext} context @param {T} control @returns {T} */
export function liveButton(context, control) {
  control.disabled = !reachable(context);
  return control;
}

/** @param {ScreenContext} context @param {Item} item @param {'filled'|'plain'} tone */
export function washButton(context, item, tone) {
  const control = liveButton(context, capsule("I Washed It", "check", () => {
    control.disabled = true;
    void washed(context, item).then(() => { if (control.isConnected) liveButton(context, control); });
  }, tone));
  return control;
}

/** @param {ScreenContext} context @param {string|number} id */
export function notMeButton(context, id) {
  const data = context.state.data;
  const visit = data && caseOf(data, id);
  if (!visit?.can_dispute) return null;
  return liveButton(context, capsule("That Wasn’t Me", null, () => disputeSheet(visit, context)));
}
