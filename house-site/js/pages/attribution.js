import { getDishPresence, getVisitGuess } from "../api.js";
import { avatar, button, closeSheet, group, h, imageURL, openSheet, row, segmented, when } from "../ui.js";
import { caseDishes, write } from "./claims.js";

/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {import("../types.js").NamingBasis} NamingBasis */
/** @typedef {NonNullable<Awaited<ReturnType<typeof getVisitGuess>>>} Suggestion */

/** @type {WeakMap<HTMLButtonElement, () => void>} */
const namingControls = new WeakMap();
for (const event of ["online", "offline"]) {
  window.addEventListener(event, () => {
    for (const control of document.querySelectorAll("button[data-naming-write]")) {
      if (control instanceof HTMLButtonElement) namingControls.get(control)?.();
    }
  });
}

/** @param {HTMLButtonElement} control @param {ScreenContext} context @param {()=>boolean} [unavailable] */
function namingWrite(control, context, unavailable = () => false) {
  const sync = () => {
    control.disabled = context.state.offline || !navigator.onLine || unavailable();
  };
  control.dataset.namingWrite = "";
  namingControls.set(control, sync);
  sync();
  return control;
}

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
    const strip = h("div", { class: "presence-strip" }, moments.map((moment) => {
      const seconds = Math.floor(moment.seconds);
      const duration = seconds >= 60 ? `${Math.floor(seconds / 60)} min` : seconds > 0 ? `${seconds} sec` : "Brief sighting";
      const src = imageURL(moment.thumbnail_url);
      return h("button", { type: "button", class: "presence-moment", onclick: () => watch(moment.at) },
        src ? h("img", { class: "row-thumb", src, alt: "", loading: "lazy", referrerpolicy: "no-referrer" })
          : h("span", { class: "row-thumb", "aria-hidden": "true" }),
        h("strong", {}, when(new Date(moment.start * 1000).toISOString(), data.week.timezone)),
        h("span", {}, duration));
    }));
    status.parentElement?.replaceWith(strip);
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

/** @param {Visit} visit @param {Week} data @param {ScreenContext} context @param {boolean} hasProof @param {number|null} [suggestionId] */
function peopleGrid(visit, data, context, hasProof, suggestionId) {
  const people = [...data.standings].sort((a, b) => a.name.localeCompare(b.name));
  const viewer = String(context.state.me?.resident.id);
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
  return h("div", { class: "people-picker" },
    h("div", { class: "people-grid", role: "group", "aria-label": "Choose a housemate" },
      people.map((person) => {
        const choice = write(context, h("button", { type: "button", class: "person-choice", "aria-label": person.name, onclick: () => {
          if (choice.closest("dialog")) closeSheet();
          void context.mutate(visit, "name", {
            resident_id: person.resident_id, basis: how,
            ...(suggestionId ? { suggestion_id: suggestionId } : {}),
          }, `Named ${person.name}`);
        } }, avatar(person.name), h("span", { class: "person-name" }, String(person.resident_id) === viewer ? "Me" : person.name)));
        if (suggestionId) namingWrite(choice, context);
        return choice;
      })),
    h("div", { class: "people-basis" }, h("span", { "aria-hidden": "true" }, "How do you know?"), picker));
}

/** @param {Visit} visit @param {Week} data @param {ScreenContext} context @param {boolean} hasProof @param {number|null} [suggestionId] */
function namePeople(visit, data, context, hasProof, suggestionId) {
  openSheet(visit.dish_ids.length > 1 ? "Who used these?" : "Who used it?", [
    visit.dish_ids.length > 1 ? h("p", { class: "help sheet-caption" }, "This applies the name to every dish in the visit.") : null,
    h("div", { class: "group-rows" }, peopleGrid(visit, data, context, hasProof, suggestionId)),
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

/** @param {Visit} visit @param {Week} data */
function hasUsePhotos(visit, data) {
  const dishes = caseDishes(visit, data);
  return visit.dish_ids.every((id) => dishes.some((dish) => dish.id === id && dish.verified_proof));
}

/** @param {Visit} visit @param {ScreenContext} context */
async function loadSuggestion(visit, context) {
  if (context.state.offline || !navigator.onLine || visit.item_id !== null || !visit.can_suggest) return null;
  const suggestion = await getVisitGuess(visit.id, context.state.selected).catch(() => null);
  if (!suggestion?.suggestion_id || !suggestion.evidence.length
      || suggestion.evidence.some((frame) => !imageURL(frame.image_url))) return null;
  return suggestion;
}

/**
 * @param {Visit} visit @param {Week} data @param {ScreenContext} context
 * @param {Suggestion} suggestion @param {boolean} hasProof @param {boolean} [sheet]
 */
function suggestionCard(visit, data, context, suggestion, hasProof, sheet = false) {
  let failedPhoto = false;
  const confirm = namingWrite(button("Confirm", () => {
    if (context.state.offline || !navigator.onLine) return;
    if (sheet) closeSheet();
    void context.mutate(visit, "name", {
      resident_id: suggestion.resident_id, basis: "evidence", suggestion_id: suggestion.suggestion_id,
    }, `Named ${suggestion.name}`);
  }, "primary"), context, () => failedPhoto);
  const other = namingWrite(button("Someone else", () => {
    if (context.state.offline || !navigator.onLine) return;
    if (sheet) closeSheet();
    namePeople(visit, data, context, hasProof, suggestion.suggestion_id);
  }, "quiet"), context);
  const images = suggestion.evidence.map((frame) => {
    const dish = caseDishes(visit, data).find((d) => d.id === frame.dish_id);
    const time = when(frame.at, data.week.timezone);
    const img = h("img", { src: imageURL(frame.image_url), alt: `Reviewed use photo: ${dish?.title || "Dish"}`,
      width: 120, height: 80, referrerpolicy: "no-referrer" });
    img.addEventListener("error", () => {
      failedPhoto = true;
      confirm.disabled = true;
      img.replaceWith(h("span", { class: "help" }, "Photo unavailable"));
    });
    const query = new URLSearchParams({ at: String(frame.earlier_activity_at), from: "name",
      case: String(visit.id), dish: String(frame.dish_id) });
    if (context.state.selected) query.set("start", context.state.selected);
    const preview = sheet ? img : h("button", {
      type: "button", class: "suggestion-preview", "aria-label": `Open use photo from ${time}`,
      onclick: () => openSheet(`Looks like ${suggestion.name}`, suggestionCard(visit, data, context, suggestion, hasProof, true)),
    }, img);
    const watch = context.link(`/footage?${query}`, { class: "quiet" }, `Watch · ${time}`);
    if (sheet) watch.addEventListener("click", closeSheet, { capture: true });
    return h("figure", {}, preview, h("figcaption", {}, frame.earlier_activity_at == null ? time : watch));
  });
  return h("section", { class: "naming-suggestion", "aria-label": `Looks like ${suggestion.name}` },
    sheet ? null : h("h3", {}, `Looks like ${suggestion.name}`),
    h("p", {}, suggestion.basis),
    h("div", { class: "naming-suggestion-evidence" }, ...images),
    h("div", { class: "naming-suggestion-actions" }, confirm, other));
}

/** Opens the same suggestion and name picker from a dish action. Without a suggestion it runs
 * `otherwise` when given (e.g. go to the full naming page), else opens the picker.
 * @param {Visit} visit @param {Week} data @param {ScreenContext} context @param {() => void} [otherwise] */
export async function openNamingSuggestion(visit, data, context, otherwise) {
  if (!visit.can_name || context.state.offline || !navigator.onLine) {
    otherwise?.();
    return;
  }
  const anchor = document.activeElement;
  const from = location.href;
  const hasProof = hasUsePhotos(visit, data);
  const suggestion = await loadSuggestion(visit, context);
  const waiting = anchor?.isConnected ? anchor : document.body;
  if (context.state.offline || location.href !== from || document.activeElement !== waiting
      || document.querySelector("dialog[open]")) return;
  if (suggestion) {
    openSheet(`Looks like ${suggestion.name}`, suggestionCard(visit, data, context, suggestion, hasProof, true));
  } else if (otherwise) {
    otherwise();
  } else {
    namePeople(visit, data, context, hasProof);
  }
}

/** The answer rows that name someone. @param {Visit} visit @param {Week} data @param {ScreenContext} context */
export function attribution(visit, data, context) {
  const hasProof = hasUsePhotos(visit, data);
  const fallback = visit.can_name ? peopleGrid(visit, data, context, hasProof) : null;
  if (fallback) {
    void loadSuggestion(visit, context).then((suggestion) => {
      if (!suggestion || !fallback.isConnected || context.state.offline
          || fallback.contains(document.activeElement) || document.querySelector("dialog[open]")) return;
      fallback.replaceWith(suggestionCard(visit, data, context, suggestion, hasProof));
    });
  }
  return [
    fallback,
    (visit.can_split ?? visit.dish_ids.length > 1)
      ? write(context, row({ label: "Only Some of These", leading: "dish", tile: "indigo", run: () => split(visit, data, context) }))
      : null,
  ];
}
