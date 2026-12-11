import { empty, group, h, openSheet, row } from "../ui.js";
import { dishesOf, toSettle } from "../dishes.js";
import { caseRow, profile } from "./person.js";
import { howItWorks } from "./week.js";
import { learningRow } from "./help.js";

/** @typedef {import("../types.js").Week} Week */

const standalone = () =>
  matchMedia("(display-mode: standalone)").matches ||
  /** @type {{standalone?:boolean}} */ (navigator).standalone === true;
function addToHomeScreen() {
  openSheet("Add to your Home Screen", [
    h("p", {}, "It opens full screen, just like an app."),
    h(
      "ol",
      { class: "how-steps" },
      h("li", {}, "Tap the Share button at the bottom of Safari."),
      h("li", {}, "Scroll down and tap Add to Home Screen."),
      h("li", {}, "Tap Add, then open House from your Home Screen and sign in once more."),
    ),
  ]);
}
/** @param {import("../types.js").ScreenContext} context */
export function minePage(context) {
  const { state } = context;
  const data = /** @type {Week} */ (state.data);
  const viewer = state.me?.resident.id;
  const mine = dishesOf(data, viewer);
  const open = toSettle(data);
  const phone = /iPhone|iPad|iPod/.test(navigator.userAgent);
  const name = state.me?.resident.name || "Me";
  return h("div", { class: "mine-page" },
    profile(data, viewer, name),
    open.length
      ? h("section", { class: "group settlement-list", id: "settlements" },
          h("h2", { class: "group-title" }, `Help settle ${open.length === 1 ? "this" : "these"}`),
          h("div", { class: "group-rows" }, open.map((visit) => caseRow(context, data, visit, `Did ${visit.resident?.name || "they"} use this?`))))
      : null,
    h("section", { class: "group mine-dishes" },
      h("h2", { class: "group-title" }, "Dishes with your name"),
      mine.length
        ? h("div", { class: "group-rows" }, mine.map((visit) => caseRow(context, data, visit)))
        : empty("Nothing named as yours.", "If someone names you on a dish this week, it’ll show up here and you can dispute it.")),
    group("", [
      learningRow(context, true),
      row({ label: "How It Works", leading: "info", tile: "blue", run: () => openSheet("How it works", howItWorks(data)) }),
      phone && !standalone()
        ? row({ label: "Add to Home Screen", leading: "plus", tile: "gray", run: addToHomeScreen })
        : null,
    ]),
    group("", row({ label: "Sign Out", tone: "danger", chevron: false, run: () => void context.signOut() })),
  );
}
