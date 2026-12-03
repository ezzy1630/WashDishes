import { h, icon, imageURL, photo, when } from "../ui.js";

/** @typedef {import("../types.js").Claim} Claim */
/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
/** @typedef {import("../ui.js").IconName} IconName */

/** @param {Visit} visit @param {Week} data */
export function claimsFor(visit, data) {
  return (visit.claims.length ? visit.claims : caseDishes(visit, data).flatMap((d) => d.claims))
    .slice().sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
}

/** @param {Visit} visit @param {Week} data */
export function caseDishes(visit, data) {
  return visit.dishes.length ? visit.dishes : data.dishes.filter((dish) => visit.dish_ids.includes(dish.id));
}

/** @param {'name'|'mine'} page @param {string|number} id @param {string|number} [dish] @param {string} [start] */
export function casePath(page, id, dish, start) {
  const query = new URLSearchParams({ case: String(id) });
  if (dish !== undefined) query.set("dish", String(dish));
  if (start) query.set("start", start);
  return `/${page}?${query}`;
}

/**
 * Holds a control that changes the record while the kitchen can't be reached, so nobody fills a
 * sheet they can't save. Pages and sheets are rebuilt after a reconnect, which enables it again.
 * @template {HTMLElement} T @param {ScreenContext} context @param {T} control @returns {T}
 */
export function write(context, control) {
  if (context.state.offline) control.setAttribute("disabled", "");
  return control;
}

/** @typedef {'blue'|'green'|'orange'|'red'|'gray'|'indigo'} Tile */
/** The parts of an inset-list row, for rows built on other elements. @param {string} label @param {{detail?:string|string[],value?:string,leading?:IconName,tile?:Tile,chevron?:boolean}} [options] */
export function rowParts(label, { detail, value, leading, tile, chevron = true } = {}) {
  return /** @type {HTMLElement[]} */ ([
    leading ? h("span", { class: `row-icon${tile ? ` tile-${tile}` : ""}` }, icon(leading)) : null,
    h("span", { class: "row-text" },
      h("span", { class: "row-label" }, label),
      [detail || []].flat().map((line) => h("span", { class: "row-detail" }, line))),
    value ? h("span", { class: "row-value" }, value) : null,
    chevron ? h("span", { class: "row-chevron", "aria-hidden": "true" }, icon("chevron")) : null,
  ].filter(Boolean));
}

/**
 * A row that opens in place, like a DisclosureGroup in an inset list. Content is built on
 * first open so closed rows don't load photos.
 * @param {string} label @param {()=>import("../ui.js").Child|import("../ui.js").Child[]} content
 * `list` makes the content further rows of the same list rather than a padded panel.
 * @param {{open?:boolean,detail?:string|string[],value?:string,leading?:IconName,tile?:Tile,className?:string,list?:boolean}} [options]
 */
export function disclosure(label, content, { open = false, detail, value, leading, tile, className = "", list = false } = {}) {
  const body = h("div", { class: list ? "disclosure-list" : "disclosure-body" });
  const details = h("details", { class: `disclosure ${className}`.trim(), open },
    h("summary", { class: "row" }, ...rowParts(label, { detail, value, leading, tile })), body);
  function load() {
    if (!details.open || body.childNodes.length) return;
    body.append(...[content()].flat().filter((child) => child != null && child !== false)
      .map((child) => child instanceof Node ? child : String(child)));
  }
  details.addEventListener("toggle", load);
  load();
  return details;
}

/** A row that links to another screen. @param {ScreenContext} context @param {string} path @param {string} label @param {Parameters<typeof rowParts>[1]} [options] */
export function linkRow(context, path, label, options) {
  return context.link(path, { class: "row" }, ...rowParts(label, options));
}

/** Every saved moment in the case, oldest first. @param {Visit} visit @param {Week} data @param {ScreenContext} context @param {'name'|'mine'} page */
export function claimPanels(visit, data, context, page) {
  const verified = new Set(caseDishes(visit, data).filter((dish) => dish.verified_proof).map((dish) => dish.id));
  const claims = claimsFor(visit, data).map((claim) => claim.kind === "use" && !verified.has(claim.dish_id)
    ? { ...claim, kind: "context", label: "Kitchen view. Use unverified." } : claim);
  if (!claims.length) return null;
  return h("div", { class: "claim-panels" }, ...claims.map((claim) => {
    const query = new URLSearchParams({
      at: claim.footage_at ? String(Date.parse(claim.footage_at) / 1000) : "",
      from: page,
      case: String(visit.id),
      dish: String(claim.dish_id),
    });
    if (context.state.selected) query.set("start", context.state.selected);
    const title = visit.dish_ids.length > 1
      ? caseDishes(visit, data).find((d) => d.id === claim.dish_id)?.title
      : null;
    return h("figure", { class: "claim-panel" },
      imageURL(claim.image_url) ? photo(claim.image_url, claim.label, false, true) : null,
      h("figcaption", {},
        h("span", { class: "claim-text" },
          h("strong", {}, claim.label),
          h("span", {}, [title, when(claim.at, data.week.timezone)].filter(Boolean).join(" · "))),
        claim.footage_at ? context.link(`/footage?${query}`, { class: "claim-playback", "aria-label": `Watch footage before: ${claim.label}` }, "Watch") : null,
      ),
    );
  }));
}

/** @param {Week} data */
export function reviewCases(data) {
  return data.visits.flatMap((visit) => visit.split
    ? caseDishes(visit, data).map((dish) => ({
        ...visit,
        ...dish,
        id: `dish-${dish.id}`,
        item_id: dish.id,
        dish_ids: [dish.id],
        dishes: [dish],
        area: dish.location,
        at: dish.out_since,
        guess: null,
        can_split: false,
      }))
    : [visit]);
}

/** @param {Visit[]} cases @param {string|null} caseId @param {string|null} dishId */
export function caseFor(cases, caseId, dishId) {
  return cases.find((visit) => String(visit.id) === caseId)
    || (dishId ? cases.find((visit) => visit.dish_ids.some((id) => String(id) === dishId)) : null);
}
