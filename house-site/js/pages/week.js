import { closeTime, dutyReason, pickCopy, pointNumber, weekRange } from "./league-copy.js";
import { avatar, group, h, heading, icon, openSheet, row, tag } from "../ui.js";
/** @typedef {import("../types.js").Week} Week */
import { standings, weightLabel } from "./standings.js";

/** @param {Week} data */
export function howItWorks(data) {
  return [
    h("ol", { class: "how-steps" },
      h("li", {}, h("strong", {}, "The camera spots dishes left out."), " It takes photos and asks whose they are. It doesn’t decide on its own."),
      h("li", {}, h("strong", {}, "A housemate names them."), " Only name someone if you know they used the dish. Unnamed dishes don’t count against anyone."),
      h("li", {}, h("strong", {}, "Wash within 2 hours for zero points."), " If you wash your own dish late, it’s half points. A dish left out for 6 hours, left overnight, or washed late by someone else gets full points."),
      h("li", {}, h("strong", {}, "Full points depend on the dish."), ` ${weightLabel(data)}`),
      h("li", {}, h("strong", {}, "Most points gets kitchen duty."), ` Next week’s duty goes to whoever has at least ${data.rules.min_points} points and leads by ${data.rules.min_lead}. If it’s closer than that, whoever’s on stays on.`),
    ),
    h("h3", {}, "If your name’s on the wrong dish"),
    h("p", {}, "Open that dish and tap That Wasn’t Me. Your points for it pause until another housemate settles it. You and the person who named you can’t settle it yourselves."),
    h("h3", {}, "When the week ends"),
    h("p", {}, `Weeks run Monday to Sunday. Naming stays open a little past the end of the week; this one closes ${closeTime(data)}. After that the result is final.`),
  ];
}
/** A person row: monogram, name, and a line or two about them. @param {string} name @param {string} detail @param {boolean} you @param {string|null} [why] */
function personRow(name, detail, you, why = null) {
  return h("div", { class: "row row-static duty-row" },
    avatar(name),
    h("span", { class: "row-text" },
      h("span", { class: "row-label" }, name, you ? " " : null, you ? tag("You") : null),
      h("span", { class: "row-detail" }, detail),
      why ? h("span", { class: "row-detail duty-reason" }, why) : null));
}
/** @param {string} label @param {string} detail */
function noteRow(label, detail) {
  return h("div", { class: "row row-static" },
    h("span", { class: "row-icon tile-gray" }, icon("clock")),
    h("span", { class: "row-text" },
      h("span", { class: "row-label" }, label),
      h("span", { class: "row-detail" }, detail)));
}
/** Who's on duty now and who's heading for it next week. @param {Week} data @param {string|number|undefined} viewer */
function dutyRows(data, viewer) {
  if (!data.rules.enabled) return [noteRow("Kitchen duty is paused", "Points still count.")];
  const mine = (/** @type {string|number|null|undefined} */ id) => id != null && String(id) === String(viewer);
  const duty = data.on_duty;
  const now = duty
    ? personRow(duty.name, mine(duty.resident_id) ? "You’re on kitchen duty this week" : "On kitchen duty this week", mine(duty.resident_id), dutyReason(data))
    : noteRow("Nobody’s on kitchen duty yet", "The first pick happens when a week ends.");
  const { pick } = data;
  const pickId = /** @type {{resident_id?:string|number}} */ (pick).resident_id;
  const next = pick.state === "pick"
    ? personRow(/** @type {string} */ (pick.name), data.week.closed
        ? "Gets kitchen duty next week"
        : `On track for next week · ${pointNumber(pick.points)} pts, ${pointNumber(pick.lead)} ahead`, mine(pickId))
    : noteRow(pickCopy(data).title, pickCopy(data).detail);
  now.classList.add("duty-now");
  next.classList.add("next-week");
  return [now, next];
}
/** @param {import("../types.js").ScreenContext} context */
export function weekPage(context) {
  const { state, navigate, href } = context;
  const data = /** @type {Week} */ (state.data),
    viewer = state.me?.resident.id;
  const duty = group("Kitchen duty", dutyRows(data, viewer));
  duty.classList.add("league-duty");
  // Marks the viewer's own duty for tests and assistive tech; the row already says "You".
  if (data.rules.enabled && data.on_duty && String(data.on_duty.resident_id) === String(viewer))
    duty.classList.add("personal-duty");
  return h(
    "div",
    { class: "week-page" },
    heading("League", weekRange(data.week.start, data.week.end, data.week.timezone)),
    duty,
    standings(context, data),
    group("", [
      row({ label: "How It Works", leading: "info", tile: "blue", run: () => openSheet("How it works", howItWorks(data)) }),
      row({ label: "Past Weeks", leading: "calendar", tile: "gray", href: href("/past"),
        run: (event) => { event.preventDefault(); navigate("/past"); } }),
    ]),
  );
}
