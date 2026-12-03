import { correctionLink, caseFeedback } from "./help.js";
import { attribution, cameraSuggestion, priorPresence } from "./attribution.js";
import { caseDishes, caseFor, casePath, claimPanels, disclosure, linkRow, reviewCases, rowParts, write } from "./claims.js";
import { verifiedProof } from "./proof.js";
import {
  button,
  closeSheet,
  group,
  h,
  heading,
  icon,
  imageURL,
  mediaSize,
  openSheet,
  photo,
  row,
  when,
} from "../ui.js";
/** @typedef {import("../types.js").Week} Week */
/** @typedef {import("../types.js").Visit} Visit */
/** @typedef {import("../types.js").ScreenContext} ScreenContext */
import { footageRow, verdictText } from "./visit.js";
import { watchFootage } from "./footage.js";

const evidenceLabels = {
  strong: "Clear photos",
  fair: "Decent photos",
  weak: "Hard to see",
};
/** The server's short reasons, said the way a person would. @param {string} reason */
function plainReason(reason) {
  return reason
    .replace("Arrival photos unavailable", "No photos of it arriving")
    .replace("Arrival not recorded", "The camera missed it arriving")
    .replace("No one in the photos", "no one’s in the photos")
    .replace(
      "Looks like a household object; check Not a dish",
      "This might not be a dish at all",
    )
    .replace(" · ", ", ");
}
/** A centered empty state, like ContentUnavailableView. @param {'check'|'info'} glyph @param {string} title @param {string} text @param {...import("../ui.js").Child} actions */
function unavailable(glyph, title, text, ...actions) {
  const buttons = actions.filter(Boolean);
  return h("section", { class: "unavailable", "aria-label": title },
    h("span", { class: `unavailable-icon${glyph === "check" ? "" : " muted"}` }, icon(glyph)),
    h("h2", {}, title),
    h("p", {}, text),
    buttons.length ? h("div", { class: "unavailable-actions" }, buttons) : null);
}
/** The photos and footage behind an answer already given. @param {Visit} visit @param {Week} data @param {ScreenContext} context */
function reviewedPhotos(visit, data, context) {
  const watch = watchFootage(visit, context);
  watch.className = "quiet watch-footage";
  return [
    claimPanels(visit, data, context, "name") || photo(
      visit.filmstrip_url || visit.photo_url, `${visit.title} reviewed photos`, Boolean(visit.filmstrip_url),
      true, mediaSize(visit, Boolean(visit.filmstrip_url)),
    ),
    watch,
  ];
}
/** @param {Visit[]} cases @param {Visit|null} selected @param {string|null} targetDish @param {Week} data @param {ScreenContext} context */
function closedProofs(cases, selected, targetDish, data, context) {
  const proofs = cases.flatMap((visit) => caseDishes(visit, data)
    .filter((dish) => dish.verified_proof).map((dish) => ({ visit, dish })));
  const active = targetDish
    ? proofs.find(({ visit, dish }) => visit === selected && String(dish.id) === targetDish)
    : selected ? proofs.find(({ visit }) => visit === selected) : proofs[0];
  if (!active) return null;
  const { visit, dish } = active;
  const use = dish.claims.find((claim) => claim.panel === "using1");
  const others = proofs.filter((entry) => entry !== active);
  return h("div", { class: "name-page" },
    heading("Dishes", "This week’s result is final."),
    h("article", { class: "naming", "data-dish-id": visit.id },
      h("div", { class: "name-evidence" },
        h("div", { class: "name-media" }, verifiedProof(dish)),
        h("header", { class: "name-caption" },
          h("h2", {}, dish.title),
          h("p", {}, [dish.location, use && when(use.at, data.week.timezone), dish.resident?.name || "Unnamed"].filter(Boolean).join(" · "))),
      ),
      h("div", { class: "name-more" },
        group("", [
          footageRow(visit, context, "name", use),
          disclosure("See Photos", () => reviewedPhotos(visit, data, context), { leading: "expand", tile: "gray" }),
        ]),
        others.length
          ? group("Other Proof", others.map(({ visit, dish }) =>
              linkRow(context, casePath("name", visit.id, dish.id, data.week.start), dish.title, { leading: "check", tile: "green" })))
          : null,
      ),
    ),
  );
}
/** @param {Week} data @param {ScreenContext} context */
function reviewedVisits(data, context) {
  const reviewed = reviewCases(data).filter((v) => v.resident || v.verdict);
  const history = data.verdicts;
  const query = new URLSearchParams(location.search);
  const selected = caseFor(reviewed, query.get("case"), query.get("dish"));
  const total = reviewed.length + history.length;
  if (!total) return null;
  const rows = () => [
    ...(selected ? [selected, ...reviewed.filter((v) => v !== selected)] : reviewed).map((visit) => {
      const item = disclosure(visit.title, () => reviewedPhotos(visit, data, context), {
        open: visit === selected,
        detail: [
          verdictText(visit) || (visit.named_by
            ? `Named as ${visit.resident?.name} by ${visit.named_by.name}`
            : `Named as ${visit.resident?.name}`),
          `${visit.area} · ${when(visit.at, data.week.timezone)}`,
        ],
        className: "reviewed-visit",
      });
      item.setAttribute("data-dish-id", String(visit.id));
      return item;
    }),
    ...history.map((entry) => h("div", { class: "row row-static reviewed-visit" },
      h("span", { class: "row-text" },
        h("span", { class: "row-label" }, entry.title),
        h("span", { class: "row-detail" }, verdictText({ verdict: entry }))))),
  ];
  return h("section", { class: "group" },
    h("div", { class: "group-rows" },
      disclosure("Reviewed This Week", rows, {
        open: Boolean(selected), value: String(total), leading: "check", tile: "gray",
        className: "reviewed-visits", list: true,
      })));
}
/** Start with nearby duplicates; keep every other original reachable. @param {Visit} visit @param {Week} data @param {ScreenContext} context */
function duplicatePicker(visit, data, context) {
  const { mutate } = context;
  const at = Date.parse(visit.at);
  const targets = data.visits
    .filter((v) => v.id !== visit.id)
    .sort(
      (a, b) =>
        Number(b.area === visit.area) - Number(a.area === visit.area) ||
        Math.abs(Date.parse(a.at) - at) - Math.abs(Date.parse(b.at) - at),
    );
  const choices = h("div", { class: "duplicate-picker" });
  let shown = 0;
  const more = button("Show more dishes", showMore, "quiet duplicate-more");
  function showMore() {
    const next = targets.slice(shown, shown + 20);
    shown += next.length;
    choices.append(
      ...next.map((target) => {
        const choice = write(context, button(
          "",
          () => {
            closeSheet();
            void mutate(
              visit,
              "verdict",
              { verdict: "duplicate", of_visit_id: target.id },
              "Marked as a duplicate",
            );
          },
          "duplicate-choice",
        ));
        const thumbnail = imageURL(target.photo_url || target.filmstrip_url);
        if (thumbnail) {
          const img = h("img", {
            src: thumbnail,
            alt: "",
            width: 80,
            height: 60,
            loading: "lazy",
            referrerpolicy: "no-referrer",
          });
          img.onerror = () => img.remove();
          choice.append(img);
        }
        choice.append(
          h(
            "span",
            {},
            h("strong", {}, target.title),
            h(
              "span",
              { class: "help" },
              `${target.area} · ${when(target.at, data.week.timezone)}`,
            ),
            target.resident
              ? h("span", { class: "help" }, `Named as ${target.resident.name}`)
              : null,
          ),
        );
        return choice;
      }),
    );
    more.hidden = shown >= targets.length;
    more.textContent = `Show more dishes (${targets.length - shown} left)`;
  }
  showMore();
  openSheet(
    "Which one is it the same as?",
    targets.length
      ? [choices, more]
      : h("p", { class: "help" }, "There isn’t another one to link this to."),
  );
}
/** @param {Visit} visit @param {Week} data @param {ScreenContext} context */
function moreAnswers(visit, data, context) {
  const { mutate } = context;
  /** @param {string} label @param {string} detail @param {()=>void} run */
  const option = (label, detail, run) => {
    const choice = write(context, row({ label, detail, chevron: false, run }));
    const description = choice.querySelector(".row-detail");
    if (description) {
      description.id = `answer-${label.replace(/\W+/g, "-").toLowerCase()}`;
      choice.setAttribute("aria-describedby", description.id);
    }
    choice.setAttribute("aria-label", label);
    return choice;
  };
  /** @param {'not_dish'|'clean'} verdict @param {string} message */
  const answer = (verdict, message) => () => {
    closeSheet();
    void mutate(visit, "verdict", { verdict }, message);
  };
  openSheet(
    "What’s wrong with this one?",
    h(
      "div",
      { class: "group-rows" },
      option(
        "Not a Dish",
        "The camera picked up something else. Removes it for everyone.",
        answer("not_dish", "Marked not a dish"),
      ),
      option(
        "It’s Clean",
        "It’s already been washed. Removes it for everyone.",
        answer("clean", "Marked clean"),
      ),
      option("Same as Another", "This dish is already on the list.", () => {
        closeSheet();
        duplicatePicker(visit, data, context);
      }),
    ),
  );
}
/** @param {ScreenContext} context */
export function namePage(context) {
  const { state, render, focusHeading, mutate } = context;
  const data = /** @type {Week} */ (state.data);
  const cases = reviewCases(data);
  const unreviewed = cases.filter(
    (v) =>
      !v.resident &&
      (v.can_name || v.can_split) &&
      !state.pending.has(v.id) &&
      (!v.verdict || v.verdict.kind === "cant_tell"),
  );
  const query = new URLSearchParams(location.search);
  const target = query.get("case"), targetDish = query.get("dish");
  const selected = caseFor(cases, target, targetDish);
  const archived = data.week.closed && (!target || selected)
    && closedProofs(cases, selected || null, targetDish, data, context);
  if (archived) return archived;
  const recent = data.recent_proof;
  const recentRow = recent
    ? group("", linkRow(context, casePath("name", `dish-${recent.id}`, recent.id, recent.start),
        "See Verified Proof from an Earlier Week", { leading: "check", tile: "green" }))
    : null;
  if (target && !selected) return h("div", { class: "name-done" },
    heading("Dishes"),
    unavailable("info", "This case is no longer available",
      "The review queue may have changed while you were watching.",
      context.link("/name", { class: "quiet" }, "Continue Reviewing")),
  );
  /** @param {Visit} candidate */
  const clear = (candidate) => candidate.evidence !== "weak"
    || caseDishes(candidate, data).some((dish) => dish.verified_proof);
  const remaining = unreviewed.filter(
    (v) => !state.skipped.has(v.id) && (v === selected || state.showWeak || clear(v)),
  );
  const visit = selected && (selected.resident || selected.verdict && selected.verdict.kind !== "cant_tell")
    ? null
    : remaining.find((v) => v === selected) || remaining[0];
  const hiddenWeak = unreviewed.filter(
    (v) => !clear(v) && !state.skipped.has(v.id),
  ).length;
  const weakLink =
    !data.week.closed && (state.showWeak || hiddenWeak)
      ? h(
          "button",
          {
            type: "button",
            class: "quiet weak-evidence-link",
            "aria-expanded": String(state.showWeak),
            onclick: () => {
              state.showWeak = !state.showWeak;
              render();
              focusHeading();
            },
          },
          state.showWeak
            ? "Hide the hard-to-see ones"
            : `Show ${hiddenWeak} that ${hiddenWeak === 1 ? "is" : "are"} hard to see`,
        )
      : null;
  const reviewed = reviewedVisits(data, context);
  if (!visit)
    return h(
      "div",
      { class: "name-done" },
      heading(data.week.closed ? "This week’s dishes" : "Dishes"),
      caseFeedback(context),
      selected && selected.resident
        ? group("", linkRow(context, "/name", "Continue Reviewing", { leading: "person", tile: "blue" }))
        : unavailable(
            "check",
            data.week.closed
              ? "This week is final"
              : state.pending.size
                ? "All answered"
                : state.skipped.size
                  ? "That’s the round"
                  : "You’re all caught up",
            data.week.closed
              ? "Dishes nobody named don’t count."
              : state.pending.size
                ? "Saving in a moment. You can still undo."
                : state.skipped.size
                  ? "The ones you couldn’t tell stay unnamed. That’s better than a guess."
                  : hiddenWeak
                    ? "What’s left is hard to see. It’s fine to leave those unnamed."
                    : "Nothing needs a name right now.",
            unreviewed.some((v) => state.skipped.has(v.id))
              ? button(
                  "Look at the Skipped Ones Again",
                  () => {
                    state.skipped.clear();
                    render();
                    focusHeading();
                  },
                  "quiet",
                )
              : null,
            weakLink,
            context.link("/", { class: "quiet" }, "Back to Dishes"),
          ),
      recentRow,
      reviewed,
    );
  // Open the next photo instantly when this one is answered.
  const next = remaining.find((candidate) => candidate !== visit),
    upcoming = imageURL(next?.filmstrip_url || next?.photo_url || null);
  if (upcoming) new Image().src = upcoming;
  const verified = caseDishes(visit, data).filter((dish) => dish.verified_proof);
  const proof = targetDish ? verified.find((dish) => String(dish.id) === targetDish) : verified[0];
  const arrivalNote = visit.reason ? plainReason(visit.reason) + "."
    : visit.arrival_seen ? null : "The camera missed the dish being put down. Use firsthand knowledge if you saw it happen.";
  const note = proof
    ? (visit.dish_ids.length > 1 ? `These use photos show the ${proof.title.toLowerCase()} only.` : "")
    : [arrivalNote, visit.reason || !arrivalNote ? "Use is unverified. Name someone only if you saw what happened." : "Use is unverified."]
      .filter(Boolean).join(" ");
  const skip = () => void mutate(visit, "verdict", { verdict: "cant_tell" }, "Skipped");
  const naming = attribution(visit, data, context).filter(Boolean);
  const offTarget = visit.item_id === null && visit.can_name;
  const claims = claimPanels(visit, data, context, "name");
  const dishes = caseDishes(visit, data);
  const focusDish = dishes.find((dish) => String(dish.id) === targetDish)
    ?? proof ?? dishes.find((dish) => dish.out_since === visit.at) ?? dishes[0];
  const focusId = focusDish?.id ?? visit.dish_ids[0];
  const selectedWeek = state.selected;
  /** @param {number} at */
  const openRecording = (at) => {
    const query = new URLSearchParams({ at: String(at), from: "name", case: String(visit.id), dish: String(focusId) });
    if (selectedWeek) query.set("start", selectedWeek);
    context.navigate(`/footage?${query}`, "tab");
  };
  const earlier = focusId === undefined ? null
    : priorPresence(focusId, focusDish?.location || visit.area, data, openRecording, state.offline);
  const watch = watchFootage(visit, context, "name", proof?.claims.find((claim) => claim.panel === "using1"),
    earlier ? { dish: focusId, latest: earlier.latest } : undefined);
  watch.className = "row watch-footage";
  watch.replaceChildren(...rowParts("Watch the Video", { leading: "film", tile: "gray" }));
  return h(
    "div",
    { class: "name-page" },
    heading(visit.dish_ids.length > 1 ? "Who used these?" : "Who used it?", `${remaining.length} left`),
    caseFeedback(context),
    h(
      "article",
      { class: "naming", "data-dish-id": visit.id },
      h(
        "div",
        { class: "name-evidence" },
        h("div", { class: "name-media" },
          proof ? verifiedProof(proof) : photo(
            visit.filmstrip_url || visit.photo_url,
            `${visit.title}: saved case photos`,
            true,
            false,
            mediaSize(visit, Boolean(visit.filmstrip_url)),
          )),
        h("header", { class: "name-caption" },
          h("h2", {}, visit.title),
          h("p", {}, `${visit.area} · ${when(visit.at, data.week.timezone)} · ${proof ? "Unnamed" : `${visit.points} ${visit.points === 1 ? "point" : "points"} · ${evidenceLabels[visit.evidence]}`}`)),
        earlier?.section,
      ),
      h(
        "section",
        { class: "name-answers", "aria-label": "Answer" },
        naming.length ? group("", naming, note) : null,
        group("", [
          write(context, row({ label: "I Only See Who Moved It", tone: "tint", chevron: false, run: skip })),
          write(context, row({ label: "Can’t Tell", tone: "tint", chevron: false, run: skip })),
          offTarget ? write(context, row({ label: "Something’s Off", tone: "tint", run: () => moreAnswers(visit, data, context) })) : null,
        ], naming.length ? "" : note),
        h("p", { class: "action-error", role: "alert" }),
      ),
      h(
        "section",
        { class: "name-more", "aria-label": "More evidence" },
        group("", [
          watch,
          claims ? disclosure("See the Case Timeline", () => claims, { leading: "clock", tile: "gray", className: "later-photo" }) : null,
          visit.filmstrip_url && proof
            ? disclosure("See All Saved Case Photos", () => photo(visit.filmstrip_url, `${visit.title}: saved case photos`,
                false, true, mediaSize(visit, true)), { leading: "expand", tile: "gray", className: "later-photo" })
            : null,
          visit.filmstrip_url && visit.photo_url
            ? disclosure("See the Later Photo", () => photo(visit.photo_url, `${visit.title}, later`,
                false, true, mediaSize(visit, false)), { leading: "calendar", tile: "gray", className: "later-photo" })
            : null,
          offTarget ? cameraSuggestion(visit) : null,
        ]),
        visit.item_id === null ? correctionLink(context, visit) : null,
      ),
    ),
    weakLink ? h("div", { class: "name-footer" }, weakLink) : null,
    recentRow,
    reviewed,
  );
}
