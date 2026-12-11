import { closePeek, h, icon, openPeek } from "../ui.js";
import { caseOf, dishOf, dishState, isMine, isOut, ownerOf } from "../dishes.js";
import { openNamingSuggestion } from "./attribution.js";
import { notDish, washed } from "./dish-actions.js";
import { dishPath } from "./person.js";
import { disputeSheet } from "./visit.js";

/** @typedef {import("../types.js").ScreenContext} ScreenContext */

/** @type {(()=>void)|null} */
let sync = null;
export const syncPeek = () => sync?.();

/** @param {ScreenContext} context @param {HTMLAnchorElement} anchor */
export function peekDish(context, anchor) {
  const data = context.state.data;
  const item = data?.cleanup_items.find((entry) => String(entry.id) === anchor.dataset.dishId);
  if (!data || !item) return;
  const viewer = context.state.me?.resident.id;
  const visit = caseOf(data, item.id);
  const naming = visit?.can_name && !ownerOf(data, item) && !context.state.pending.has(visit.id) ? visit : null;
  const dispute = isMine(data, item, viewer) && visit?.can_dispute ? visit : null;
  /** @param {string} label @param {import("../ui.js").IconName} glyph @param {()=>void} run @param {string} [tone] */
  const action = (label, glyph, run, tone = "") =>
    h("button", { type: "button", class: `peek-action ${tone}`.trim(), onclick: run }, h("span", {}, label), icon(glyph));
  /** @param {typeof washed} save */
  const submit = (save) => async () => {
    writes.forEach((control) => { control.disabled = true; });
    if (await save(context, item)) closePeek();
    else sync?.();
  };
  /** @param {()=>void} next */
  const then = (next) => () => {
    closePeek();
    anchor.focus({ preventScroll: true });
    next();
  };
  const wash = isOut(item) ? action("I Washed It", "check", submit(washed)) : null;
  const remove = isOut(item) ? action("Not a Dish", "close", submit(notDish), "peek-danger") : null;
  const writes = [wash, remove].filter((control) => control !== null);
  sync = () => {
    const live = context.state.data?.cleanup_items.find((entry) => entry.id === item.id);
    for (const control of writes)
      control.disabled = !navigator.onLine || context.state.offline || !live || !isOut(live);
  };
  const refresh = () => sync?.();
  sync();
  window.addEventListener("offline", refresh);
  window.addEventListener("online", refresh);
  const state = dishState(item);
  const details = [...anchor.querySelectorAll(".row-detail")].map((detail) => detail.textContent).filter(Boolean).join(" · ");
  openPeek({
    anchor, title: item.title, details, src: dishOf(data, item.id)?.photo_url || null,
    due: h("span", { class: `dish-due tone-${state.tone}` }, state.short),
    open: then(() => context.navigate(dishPath(context, item.id))),
    actions: [
      wash,
      dispute ? action("That Wasn’t Me", "person", then(() => disputeSheet(dispute, context))) : null,
      naming ? action("Name Who Used It", "person", then(() => void openNamingSuggestion(naming, data, context))) : null,
      action("Open", "arrow", then(() => context.navigate(dishPath(context, item.id)))),
      remove,
    ],
    onclose: () => {
      sync = null;
      window.removeEventListener("offline", refresh);
      window.removeEventListener("online", refresh);
    },
  });
}
