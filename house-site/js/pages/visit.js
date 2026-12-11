import { h, openSheet, closeSheet } from "../ui.js";
import { watchFootage } from "./footage.js";
import { rowParts, write } from "./claims.js";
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
/** @param {Visit} visit @param {ScreenContext} context @param {'name'|'cleanup'} from @param {Parameters<typeof watchFootage>[3]} [proof] @param {Parameters<typeof watchFootage>[4]} [earlier] */
export function footageRow(visit, context, from, proof, earlier) {
  const link = watchFootage(visit, context, from, proof, earlier);
  link.className = "row watch-footage";
  link.replaceChildren(...rowParts("Watch the Video", { leading: "film", tile: "gray" }));
  return link;
}
/** @param {Visit} dish @param {ScreenContext} context */
export function disputeSheet(dish, context) {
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
    `${dish.dish_ids.length > 1 ? `This covers all ${dish.dish_ids.length} dishes named together. ` : ""}Your points pause until another housemate checks. You and the person who named you can’t settle it.`);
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
