import { avatar, h, icon, tag } from "../ui.js";
import { personPath } from "./person.js";
import { pointNumber, weekRange } from "./league-copy.js";
/** @typedef {import("../types.js").Week} Week */
/** @param {Week} data */
export function range(data) {
  return weekRange(data.week.start, data.week.end, data.week.timezone);
}
/** "Pans and pots count 2, everything else 1." from the API's weights. @param {Week} data */
export function weightLabel(data) {
  const w = data.rules.weights;
  const pans = w.pan === w.pot ? `Pans and pots count ${w.pan}` : `Pans count ${w.pan}, pots ${w.pot}`;
  return `${pans}, everything else ${w.default}.`;
}
/** @param {import("../types.js").ScreenContext} context @param {Week} data */
export function standings(context, data) {
  const viewer = context.state.me?.resident.id;
  const rows = [...data.standings].sort(
    (a, b) => b.points - a.points || a.name.localeCompare(b.name),
  );
  const rule = data.rules.enabled
    ? `${data.week.closed ? "Most points got kitchen duty the next week." : "Most points gets kitchen duty next week."} It takes ${data.rules.min_points} points and a ${data.rules.min_lead}-point lead. ${weightLabel(data)}`
    : weightLabel(data);
  return h("section", { class: "group standings" },
    h("h2", { class: "group-title" }, "Standings"),
    h("ol", { class: "group-rows rankings" }, rows.map((r, i) =>
      h("li", {},
        context.link(personPath(context, r.resident_id), { class: `row standing${r.points ? "" : " is-zero"}` },
          h("span", { class: "rank" }, i + 1),
          avatar(r.name),
          h("span", { class: "row-text" },
            h("span", { class: "row-label rank-name" },
              h("span", {}, r.name),
              String(r.resident_id) === String(viewer) ? tag("You") : null)),
          h("strong", { class: "points" }, h("span", { class: "points-value" }, pointNumber(r.points)), " ", h("small", {}, r.points === 1 ? "pt" : "pts")),
          h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")))))),
    h("p", { class: "group-note" }, rule),
  );
}
