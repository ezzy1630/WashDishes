import { avatar, empty, group, h, heading, openSheet, row } from "../ui.js";
/** @typedef {import("../types.js").Week} Week */
import { record } from "./visit.js";
import { howItWorks } from "./week.js";
import { learningRow } from "./help.js";
import { caseFor, reviewCases } from "./claims.js";
import { pointNumber } from "./league-copy.js";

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
  const data = /** @type {Week} */ (state.data),
    viewer = state.me?.resident.id,
    cases = reviewCases(data),
    mine = cases.filter(
      (d) => d.resident && String(d.resident.id) === String(viewer),
    ),
    open = cases.filter(
      (d) => d.dispute?.state === "open" && d.can_settle,
    );
  const points =
    data.standings.find((p) => String(p.resident_id) === String(viewer))
      ?.points ?? 0;
  const query = new URLSearchParams(location.search);
  const selected = caseFor([...mine, ...open], query.get("case"), query.get("dish"));
  if (query.has("case") && !selected) return h("div", { class: "mine-page" },
    heading("Dish case"),
    empty("This case is no longer available here.", "It may have been settled while you were watching."),
    context.link("/mine", { class: "quiet case-return" }, "Back to Me"),
  );
  if (selected) return h("div", { class: "mine-page" },
    heading("Dish case"),
    context.link("/mine", { class: "quiet case-return" }, "Back to Me"),
    h("section", { class: "record-list", "aria-label": "Selected case" }, record(selected, open.includes(selected), context)),
  );
  const phone = /iPhone|iPad|iPod/.test(navigator.userAgent);
  const name = state.me?.resident.name || "Me";
  return h(
    "div",
    { class: "mine-page" },
    h("header", { class: "profile" },
      avatar(name),
      h("h1", { tabindex: "-1" }, name),
      h("p", {}, `${pointNumber(points)} ${points === 1 ? "point" : "points"} this week`)),
    open.length
      ? h(
          "section",
          { class: "group settlement-list", id: "settlements" },
          h("h2", { class: "group-title" }, `Help settle ${open.length === 1 ? "this" : "these"}`),
          h("p", { class: "group-note group-lead" }, "Someone says this wasn’t theirs, and their points are paused. Only answer if you know."),
          h("div", { class: "record-list" }, open.map((d) => record(d, true, context))),
        )
      : null,
    h(
      "section",
      { class: "group mine-dishes" },
      h("h2", { class: "group-title" }, "Dishes with your name"),
      mine.length
        ? h("div", { class: "record-list" }, mine.map((d) => record(d, false, context)))
        : empty("Nothing named as yours.", "If someone names you on a dish this week, it’ll show up here and you can dispute it."),
    ),
    open.length
      ? null
      : h(
          "section",
          { class: "group mine-disputes", id: "settlements" },
          h("h2", { class: "group-title" }, "Disputes"),
          empty("All settled.", "No disputes need you right now."),
        ),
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
