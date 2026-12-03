import { getDishPresence, getVisitGuess } from "../api.js";
import { avatar, closeSheet, group, h, imageURL, openSheet, row, segmented, when } from "../ui.js";
import { caseDishes, disclosure, write } from "./claims.js";

/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {import("../types.js").NamingBasis} NamingBasis */

/**
 * Show the same earlier activity wherever a resident reviews this dish.
 * @param {string|number} dish @param {string} location @param {Week} data
 * @param {(at:number)=>void} watch @param {boolean} offline
 */
export function priorPresence(dish, location, data, watch, offline) {
  const status = h("p", { class: "presence-status", role: "status" }, "Checking earlier activity…");
  const title = (/** @type {string} */ place) => place ? `Near ${place} before this` : "Earlier activity near this spot";
  const section = group(title(location), status);
  section.classList.add("prior-presence");
  const latest = offline ? Promise.resolve(null) : getDishPresence(dish).then(({ location: spot, moments }) => {
    const heading = section.querySelector(".group-title");
    if (heading && spot) heading.textContent = title(spot);
    if (!moments.length) {
      status.textContent = "No one was seen near it in the hour before.";
      return null;
    }
    const rows = moments.map((moment) => {
      const seconds = Math.floor(moment.seconds);
      const duration = seconds >= 60 ? `${Math.floor(seconds / 60)} min` : seconds > 0 ? `${seconds} sec` : "Brief sighting";
      return row({
        label: when(new Date(moment.start * 1000).toISOString(), data.week.timezone),
        detail: duration,
        thumb: imageURL(moment.thumbnail_url),
        leading: "film", tile: "gray",
        run: () => watch(moment.at),
      });
    });
    status.replaceWith(...rows);
    section.append(h("p", { class: "group-note" }, "Watch what happened before naming anyone."));
    return moments[0].at;
  }).catch(() => {
    status.textContent = "Earlier activity couldn’t be loaded. Reopen the dish to try again.";
    return null;
  });
  if (offline) status.textContent = "Reconnect to see earlier activity.";
  return { section, latest };
}

/** How the resident knows, best first: what the proof shows, or what they saw. @param {boolean} hasProof @returns {{value:NamingBasis,label:string}[]} */
function bases(hasProof) {
  return hasProof
    ? [{ value: "evidence", label: "In the footage" }, { value: "firsthand", label: "I saw it myself" }]
    : [{ value: "firsthand", label: "I saw it myself" }, { value: "evidence", label: "In the recording" }];
}

/** @param {HTMLSelectElement} select @returns {NamingBasis} */
const basis = (select) => select.value === "evidence" ? "evidence" : "firsthand";

/** A row whose value is a native menu, like a picker row in an iOS form. @param {string} label @param {HTMLSelectElement} select */
function pickerRow(label, select) {
  const id = `pick-${Math.random().toString(36).slice(2)}`;
  select.id = id;
  select.classList.add("row-picker");
  return h("div", { class: "row row-static picker-row" },
    h("label", { class: "row-label", for: id }, label), select);
}

/** @param {boolean} hasProof */
function basisSelect(hasProof) {
  return h("select", {}, ...bases(hasProof).map((o) => h("option", { value: o.value }, o.label)));
}

/** Pick a housemate from a list; the answer is saved as soon as a name is tapped. @param {Visit} visit @param {Week} data @param {ScreenContext} context @param {boolean} hasProof */
function namePeople(visit, data, context, hasProof) {
  const people = [...data.standings].sort((a, b) => a.name.localeCompare(b.name));
  const choices = bases(hasProof);
  let how = choices[0].value;
  const picker = h("div", { class: "basis-picker" });
  function paint() {
    picker.replaceChildren(segmented("How do you know?", choices, how, (value) => {
      how = value === "evidence" ? "evidence" : "firsthand";
      paint();
      /** @type {HTMLElement|null} */ (picker.querySelector('[aria-checked="true"]'))?.focus();
    }));
  }
  paint();
  openSheet(visit.dish_ids.length > 1 ? "Who used these?" : "Who used it?", [
    h("p", { class: "sheet-caption", "aria-hidden": "true" }, "How do you know?"),
    picker,
    visit.dish_ids.length > 1 ? h("p", { class: "help sheet-caption" }, "This applies the name to every dish in the visit.") : null,
    h("div", { class: "group-rows name-chips", role: "group", "aria-label": "Choose a housemate" },
      ...people.map((person) => {
        const choice = write(context, row({ label: person.name, chevron: false, run: () => {
          closeSheet();
          void context.mutate(visit, "name", { resident_id: person.resident_id, basis: how }, `Named ${person.name}`);
        } }));
        choice.classList.add("person-row");
        choice.prepend(avatar(person.name));
        return choice;
      })),
  ]);
}

/** @param {Visit} visit @param {Week} data @param {ScreenContext} context */
function split(visit, data, context) {
  const people = [...data.standings].sort((a, b) => a.name.localeCompare(b.name));
  const dishes = caseDishes(visit, data);
  /** @param {Visit["dish_ids"][number]} id */
  const hasProof = (id) => dishes.some((dish) => dish.id === id && dish.verified_proof);
  const submit = h("button", { type: "submit", class: "primary", disabled: true }, "Save Item Names");
  const items = visit.dish_ids.map((id) => {
    const dish = dishes.find((d) => d.id === id);
    const select = h("select", {},
      h("option", { value: "" }, "Unknown"),
      ...people.map((person) => h("option", { value: person.resident_id }, person.name)),
    );
    const how = basisSelect(hasProof(id));
    how.disabled = true;
    select.disabled = context.state.offline || (dish ? !dish.can_name : false);
    if (dish?.resident) select.value = String(dish.resident.id);
    const howRow = pickerRow("How do you know?", how);
    howRow.hidden = true;
    select.addEventListener("change", () => {
      how.disabled = !select.value;
      howRow.hidden = !select.value;
      submit.disabled = !items.some((item) => !item.select.disabled && item.select.value);
    });
    const controls = h("fieldset", { class: "group split-item" },
      h("legend", { class: "group-title" }, dish?.title || "Dish"),
      h("div", { class: "group-rows" }, pickerRow(`Who used the ${dish?.kind || "dish"}?`, select), howRow),
    );
    return { id, controls, select, how };
  });
  openSheet("Who used each dish?", h("form", { class: "split-form", onsubmit: (/** @type {SubmitEvent} */ event) => {
    event.preventDefault();
    if (submit.disabled) return;
    /** @type {import("../types.js").SplitItem[]} */
    const named = items.filter(({ select }) => !select.disabled).map(({ id, select, how }) => ({
      dish_id: id,
      resident_id: select.value ? Number(select.value) : null,
      basis: select.value ? basis(how) : "firsthand",
    }));
    closeSheet();
    void context.mutate(visit, "split", { items: named }, "Saved item names");
  } },
    h("p", { class: "help sheet-caption" }, "Leave any dish you’re unsure about as unknown."),
    ...items.map((item) => item.controls), submit,
  ));
}

/** The answer rows that name someone. @param {Visit} visit @param {Week} data @param {ScreenContext} context */
export function attribution(visit, data, context) {
  const dishes = caseDishes(visit, data);
  const hasProof = visit.dish_ids.every((id) => dishes.some((dish) => dish.id === id && dish.verified_proof));
  return [
    visit.can_name
      ? write(context, row({ label: "I Recognize Who Used It", leading: "person", tile: "blue",
          run: () => namePeople(visit, data, context, hasProof) }))
      : null,
    (visit.can_split ?? visit.dish_ids.length > 1)
      ? write(context, row({ label: "Only Some of These", leading: "dish", tile: "indigo", run: () => split(visit, data, context) }))
      : null,
  ];
}

/** What the camera would guess, shown only when asked so it can't anchor the answer. @param {Visit} visit */
export function cameraSuggestion(visit) {
  const status = h("p", { class: "camera-guess-result", role: "status" });
  let requested = false;
  const box = disclosure("Show Camera Suggestion", () => status, { leading: "spark", tile: "gray", className: "camera-guess" });
  box.addEventListener("toggle", async () => {
    if (!box.open || requested) return;
    requested = true;
    status.textContent = "Checking…";
    try {
      const guess = visit.guess || await getVisitGuess(visit.id);
      status.replaceChildren(...(guess ? [h("strong", {}, guess.name), ` · ${guess.basis}`] : ["There’s no camera suggestion for this visit."]));
    } catch {
      requested = false;
      status.textContent = "Couldn’t get the camera suggestion. Close and reopen to try again.";
    }
  });
  return box;
}
