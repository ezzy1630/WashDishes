import {
  h,
  imageURL,
  openSheet,
  closeSheet,
  photo,
  mediaSize,
  row,
  when,
} from "../ui.js";
import { watchFootage } from "./footage.js";
import { caseDishes, claimPanels, claimsFor, disclosure, rowParts, write } from "./claims.js";
import { previewCollage } from "./proof.js";
import { pointNumber } from "./league-copy.js";
/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @param {{verdict: Visit["verdict"]}} visit */
export function verdictText(visit) {
  if (!visit.verdict) return "";
  const labels = {
    not_dish: "Marked not a dish",
    clean: "Marked clean",
    duplicate: "Marked same as another",
    cant_tell: "Couldn’t tell",
  };
  return `${labels[visit.verdict.kind]} by ${visit.verdict.by?.name || "Ezzy"}`;
}
/** The shared footage link, drawn as a list row. @param {Visit} visit @param {ScreenContext} context @param {'name'|'mine'} from @param {Parameters<typeof watchFootage>[3]} [proof] */
export function footageRow(visit, context, from, proof) {
  const link = watchFootage(visit, context, from, proof);
  link.className = "row watch-footage";
  link.replaceChildren(...rowParts("Watch the Video", { leading: "film", tile: "gray" }));
  return link;
}
/** @param {Visit} dish @param {ScreenContext} context */
function disputeSheet(dish, context) {
  const note = h("textarea", {
    name: `note-${dish.id}`,
    rows: 4,
    maxlength: 1000,
    required: true,
    placeholder: "e.g. That pot was already there when I came in.",
  });
  note.id = `dispute-${dish.id}`;
  const error = h("p", { class: "form-error", role: "alert" });
  write(context, note);
  const submit = write(context, h("button", { type: "submit", class: "primary" }, "Send Dispute"));
  const hint = h("p", { class: "group-note", id: `${note.id}-help` },
    "Your points for this pause until another housemate checks. You and the person who named you can’t settle it.");
  note.setAttribute("aria-describedby", hint.id);
  const form = h(
    "form",
    {
      class: "dispute-form",
      onsubmit: async (/** @type {SubmitEvent} */ e) => {
        e.preventDefault();
        if (submit.disabled) return;
        if (!note.value.trim()) {
          error.textContent = "Add a short note before sending.";
          note.focus();
          return;
        }
        const text = note.value.trim();
        submit.disabled = true;
        error.textContent = "";
        if (context.state.offline) await context.refresh();
        const saved = await context.mutate(
          dish,
          "dispute",
          { note: text },
          "Dispute sent. Another housemate can settle it.",
        );
        if (saved || !context.state.me) closeSheet();
        else
          error.textContent =
            "Couldn’t send your dispute. Your note is still here. Try again.";
        submit.disabled = false;
      },
    },
    h("div", { class: "group" },
      h("label", { class: "sheet-caption", for: note.id }, "What happened?"),
      h("div", { class: "group-rows note-cell" }, note),
      hint),
    error,
    submit,
  );
  openSheet(`That wasn’t me: ${dish.title}`, form);
  note.focus();
}
/** The one picture a record leads with: the first saved moment, else the later photo, else the arrival strip. @param {Visit} dish @param {Week} data */
function leadPicture(dish, data) {
  const claim = claimsFor(dish, data).find((c) => imageURL(c.image_url));
  if (claim) return { kind: "claim", node: photo(claim.image_url, claim.label, false, true) };
  if (dish.photo_url && imageURL(dish.photo_url))
    return { kind: "later", node: photo(dish.photo_url, `${dish.title} evidence`, false, true, mediaSize(dish, false)) };
  if (dish.filmstrip_url)
    return { kind: "strip", node: photo(dish.filmstrip_url, `${dish.title} evidence`, true, true, mediaSize(dish, true)) };
  return null;
}
/** @param {NonNullable<Visit["dispute"]>} dispute */
const disputeLabel = (dispute) =>
  dispute.state === "open"
    ? "Disputed · open"
    : dispute.state === "upheld"
      ? "Settled · it was them"
      : "Settled · not them";
/**
 * One dish case on Me: the evidence, who's on the record, and what you can do about it.
 * @param {Visit} dish @param {boolean} settle @param {ScreenContext} context
 */
export function record(dish, settle, context) {
  const { state, mutate } = context;
  const data = /** @type {Week} */ (state.data),
    dispute = dish.dispute,
    paused = dispute?.state === "open";
  const lead = leadPicture(dish, data);
  const claims = claimsFor(dish, data).length;
  const proofs = caseDishes(dish, data).filter((item) => item.verified_proof);
  const points = `${pointNumber(dish.points)} ${dish.points === 1 ? "pt" : "pts"}`;

  const title = h("div", { class: "row-text" },
    h("h3", { class: "row-label record-title" }, dish.title),
    h("span", { class: "row-detail" }, `${dish.area} · ${when(dish.at, data.week.timezone)}`));
  const summary = h("div", { class: "row row-static record-summary" },
    title, h("span", { class: `row-value${paused ? " record-paused" : ""}` }, paused ? `${points} · paused` : points));

  const info = [
    lead ? h("div", { class: "media-cell record-media" }, lead.node) : null,
    summary,
    settle && dish.resident ? row({ label: "Named", value: dish.resident.name, static: true }) : null,
    row(dish.named_by
      ? { label: "Named by", value: dish.named_by.name, static: true }
      : { label: "No housemate on the record.", static: true }),
    dish.verdict ? row({ label: verdictText(dish), static: true }) : null,
    dispute
      ? h("div", { class: "row row-static dispute-row" },
          h("span", { class: "row-text" },
            h("span", { class: "row-label" }, disputeLabel(dispute)),
            h("span", { class: "row-detail" }, `${dispute.by.name}: `, h("q", {}, dispute.note)),
            dispute.settled_by ? h("span", { class: "row-detail" }, `Settled by ${dispute.settled_by.name}`) : null))
      : null,
  ];

  const evidence = [
    claims && (lead?.kind !== "claim" || claims > 1)
      ? disclosure("See the Case Timeline", () => claimPanels(dish, data, context, "mine"), { leading: "clock", tile: "gray" })
      : null,
    dish.filmstrip_url && lead?.kind !== "strip"
      ? disclosure("See the Photos", () => photo(dish.filmstrip_url, `${dish.title} evidence`, true, true,
          mediaSize(dish, true)), { leading: "expand", tile: "gray", className: "record-photos" })
      : null,
    dish.photo_url && lead?.kind === "claim"
      ? disclosure("See the Later Photo", () => photo(dish.photo_url, `${dish.title}, later`, false, true,
          mediaSize(dish, false)), { leading: "calendar", tile: "gray", className: "later-details" })
      : null,
    footageRow(dish, context, "mine"),
    ...proofs.map((item) => row({ label: `Preview or Share ${item.title} Proof`, leading: "share", tile: "blue",
      run: () => previewCollage(item) })),
  ];

  const actions = settle && dish.can_settle
    ? [
        row({ label: "It Was Them", tone: "tint", chevron: false,
          run: () => void mutate(dish, "settle", { decision: "them" }, "Settled. The house record is updated.") }),
        row({ label: "Not Them", tone: "tint", chevron: false,
          run: () => void mutate(dish, "settle", { decision: "not_them" }, "Settled. The house record is updated.") }),
      ].map((choice) => write(context, choice))
    : dish.can_dispute && !paused
      ? [write(context, row({ label: "That Wasn’t Me", tone: "danger", chevron: false, run: () => disputeSheet(dish, context) }))]
      : [];

  return h(
    "article",
    { class: "case-record", "data-dish-id": dish.id },
    h("div", { class: "group-rows" }, info),
    h("div", { class: "group-rows" }, evidence),
    actions.length && settle
      ? h("p", { class: "record-question" }, dish.resident ? `Was it ${dish.resident.name}?` : "Was it them?")
      : null,
    actions.length ? h("div", { class: "group-rows" }, actions) : null,
    paused && !settle
      ? h("p", { class: "group-note" }, "These points don’t count until another housemate settles it.")
      : null,
    h("p", { class: "action-error", role: "alert" }),
  );
}
