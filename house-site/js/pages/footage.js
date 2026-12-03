import { getFootage } from "../api.js";
import { recordedPlayer } from "../footage-player.js";
import { button, h, heading, icon, row, segmented } from "../ui.js";
import { casePath } from "./claims.js";
import { selectDish } from "./investigation.js";

/** @typedef {Awaited<ReturnType<typeof getFootage>>} Index */
/** @typedef {Index['moments'][number]} Moment */
/** @typedef {{start:number,end:number,items:Moment[]}} Visit */
/** @typedef {{key:string,label:string,dotted:boolean,enabled:boolean}} Day */

/** @type {(()=>void)|null} */
let dispose = null;
export function stopFootage() { dispose?.(); dispose = null; }

/** @param {import('../types.js').Visit} visit @param {import('../types.js').ScreenContext} context @param {'name'|'mine'} [from] @param {import('../types.js').Claim} [proof] @param {{dish:string|number,latest:Promise<number|null>}} [earlier] */
export function watchFootage(visit, context, from = "name", proof, earlier) {
  const link = button("Watch the video", async () => {
    const at = (await earlier?.latest) ?? Date.parse(proof?.at ?? visit.at) / 1000;
    if (!link.isConnected) return;
    const query = new URLSearchParams({ at: String(at), from, case: String(visit.id) });
    const dish = earlier?.dish ?? proof?.dish_id ?? visit.item_id;
    if (dish !== null) query.set("dish", String(dish));
    if (context.state.selected) query.set("start", context.state.selected);
    context.navigate(`/footage?${query}`, "tab");
  }, "secondary watch-footage");
  return link;
}

/**
 * The day the browser shows: the current one while it still has video, else the
 * requested one. A link to deleted or not-yet-saved video opens on the most recent
 * day with video, so the scrubber has real bounds; the player reports the miss.
 * @param {{key:string,enabled:boolean}[]} days oldest first @param {string} current @param {string} wanted
 */
export function openingDay(days, current, wanted) {
  const enabled = days.filter((day) => day.enabled).map((day) => day.key);
  if (enabled.includes(current)) return current;
  return enabled.includes(wanted) ? wanted : enabled.at(-1) ?? wanted;
}

/** One shared recorded player, entered from navigation or any dish picture. */
/** @param {import("../types.js").ScreenContext} context */
export function footagePage(context) {
  stopFootage();
  let alive = true, timezone = "UTC", dragging = false, dayKey = "", playhead = 0, lastPaint = 0;
  /** @type {Index|null} */ let index = null;
  const params = new URLSearchParams(location.search);
  const status = h("p", { class: "footage-status", role: "status" }, "Loading…"),
    days = h("div", { class: "camera-days" }),
    range = h("p", { class: "footage-range" }),
    chosen = h("output", { class: "footage-chosen" }),
    keyRow = h("p", { class: "footage-key" }, h("span", { class: "key dish" }, "Dishes"),
      h("span", { class: "key person" }, "People"), h("span", { class: "key gap" }, "Recorded")),
    visits = h("div", { class: "group-rows camera-visits" }),
    timeline = h("div", { class: "footage-timeline" }),
    slider = h("input", { type: "range", class: "camera-scrub", step: 1, "aria-label": "Recording time" });
  const jump = h("input", { type: "datetime-local", name: "footage-time", step: 1, "aria-label": "Date and time" });
  jump.id = "camera-jump-time";
  const jumpForm = h("form", { class: "row row-static camera-jump-form", id: "camera-jump", hidden: true,
    onsubmit: (/** @type {SubmitEvent} */ e) => {
      e.preventDefault();
      const at = fromWallValue(jump.value);
      if (!Number.isFinite(at)) return;
      openJump(false);
      void load(at);
    } },
  jump, h("button", { type: "submit", class: "camera-go" }, "Go"));
  const jumpRow = row({ label: "Jump to Time", leading: "clock", tile: "blue", value: " ", chevron: false,
    run: () => openJump(jumpForm.hidden) });
  jumpRow.classList.add("camera-jump-row");
  jumpRow.setAttribute("aria-expanded", "false");
  jumpRow.setAttribute("aria-controls", "camera-jump");
  const jumpValue = /** @type {HTMLElement} */ (jumpRow.querySelector(".row-value"));
  /** @param {boolean} opening */
  function openJump(opening) {
    jumpForm.hidden = !opening;
    jumpRow.setAttribute("aria-expanded", String(opening));
    if (!opening) return;
    if (playhead) jump.value = wallValue(playhead);
    requestAnimationFrame(() => jump.focus({ preventScroll: true }));
  }
  const refresh = h("button", { type: "button", class: "camera-refresh", title: "Check for new video",
    "aria-label": "Check for new video", onclick: () => void refreshIndex() }, refreshGlyph());
  const from = params.get("from"), caseId = params.get("case"), dishId = params.get("dish");
  /** @type {HTMLElement|null} */ let returnTo = null;
  if ((from === "name" || from === "mine") && caseId)
    returnTo = context.link(casePath(from, caseId, dishId ?? undefined, params.get("start") ?? undefined), { class: "case-return" }, "Back to this case");
  // A dish's clips return through the navigation bar's back button (see parentOf in app.js).
  returnTo?.prepend(icon("back"));
  const results = h("section", { class: "group investigation-results", hidden: true });
  const investigate = /** @type {HTMLButtonElement} */ (row({ label: "Find this dish in earlier footage", leading: "spark", tile: "indigo", chevron: false, run: () => {
    const frame = player.snapshot();
    if (!frame) {
      status.textContent = "Wait for the recording to finish loading, then try again.";
      return;
    }
    selectDish(frame, ({ segments, status, message, gaps, links, coverage }, at) => {
      if (!alive) return;
      const sightings = segments.filter((segment) => segment.kind !== "anchor");
      const notes = [
        message || (status === "running"
          ? "The search is taking longer than expected. Try again shortly."
          : status === "unavailable" ? "Couldn’t search this recording. Try another frame."
          : sightings.length ? `Possible matches for the dish selected at ${timeLabel(at)}. Check the footage to confirm.`
          : "No other sightings turned up for this selection."),
        gaps.length ? "Parts of the search have gaps in the recording." : "",
        coverage ? `Checked ${coverage.sampled} frames between ${shortLabel(coverage.start)} and ${shortLabel(coverage.end)}.${coverage.limited ? " The search ended before it could check the entire interval." : ""}` : "",
      ].filter(Boolean);
      results.hidden = false;
      results.replaceChildren(
        h("h2", { class: "group-title", tabindex: "-1" }, "Dish sightings"),
        ...(sightings.length ? [h("div", { class: "group-rows" }, sightings.map((segment) => {
          const link = links.find((entry) => entry.to === segment.at);
          const until = segment.end && segment.end > segment.at ? ` to ${shortLabel(segment.end)}` : "";
          const caveat = [segment.uncertainty,
            link && link.status !== "short_track" ? (link.status === "recording_gap"
              ? "Recording is missing between these sightings." : "The camera could not follow the dish between these sightings.") : ""]
            .filter(Boolean).join(" ");
          const entry = row({ label: `${segment.label} · ${shortLabel(segment.at)}${until}`, detail: caveat || undefined,
            leading: "dish", tile: "indigo", chevron: false, run: () => void load(segment.at) });
          entry.classList.add("investigation-result");
          return entry;
        }))] : []),
        ...notes.map((note, i) => h("p", { class: "group-note", role: i ? null : "status" }, note)),
      );
    }, timeLabel(frame.at));
  } }));
  investigate.classList.add("camera-investigate");
  investigate.disabled = true;
  const player = recordedPlayer({
    status: (text) => { status.textContent = text; },
    clock: (at) => {
      playhead = at;
      paintPlaying(at);
      return timeLabel(at);
    },
    changed: (chunk, at) => {
      playhead = at;
      if (!dragging) { slider.value = String(at); chosen.textContent = ""; fillScrub(); }
      jumpValue.textContent = shortLabel(at);
      investigate.disabled = false;
      showMoments(at);
      if (index) {
        const key = dayKeyOf(at);
        if (key !== dayKey && dayList(index).some((day) => day.key === key && day.enabled)) {
          dayKey = key;
          paintDays(index);
          paintTimeline(index);
        }
      }
    },
  });
  const load = player.load;
  const browse = h("section", { class: "group camera-browse", "aria-label": "Browse recordings", hidden: true },
    h("div", { class: "group-rows" },
      h("div", { class: "camera-day-cell" }, days, timeline,
        h("div", { class: "footage-scale" }, range, chosen), keyRow),
      jumpRow, jumpForm, investigate));
  const root = h("div", { class: "footage-page camera-page" },
    returnTo, heading("Camera"), player.element, browse,
    h("section", { class: "group camera-moments", "aria-label": "Around this time" },
      h("div", { class: "camera-section-head" }, h("h2", { class: "group-title" }, "Around this time"), refresh),
      visits,
      h("p", { class: "group-note" }, "When the camera saw dishes or people. It can miss some.")),
    results,
    h("p", { class: "group-note camera-disclaimer" }, "Kitchen camera, no sound. Times are approximate. Older video is deleted automatically."));
  dispose = () => { alive = false; player.stop(); };
  // Messages about gaps and retries stay with the pinned video, where they are
  // still visible after the list underneath has been scrolled.
  player.element.append(status);

  timeline.append(slider);
  function fillScrub() {
    const low = Number(slider.min), high = Number(slider.max), value = Number(slider.value);
    slider.style.setProperty("--progress", `${high > low ? Math.max(0, Math.min(100, (value - low) / (high - low) * 100)) : 0}%`);
  }

  /** @param {number} at */
  function timeLabel(at) {
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, weekday: "short",
      hour: "numeric", minute: "2-digit", second: "2-digit" }).format(new Date(at * 1000));
  }
  /** @param {number} at */
  function shortLabel(at) {
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, weekday: "short", hour: "numeric", minute: "2-digit" }).format(new Date(at * 1000));
  }
  /** @param {number} at */
  function clockLabel(at) {
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, hour: "numeric", minute: "2-digit", second: "2-digit" }).format(new Date(at * 1000));
  }
  /** @param {number} at */
  function minuteLabel(at) {
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, hour: "numeric", minute: "2-digit" }).format(new Date(at * 1000));
  }
  /** @param {number} at */
  function dayKeyOf(at) {
    const parts = new Intl.DateTimeFormat("en-US", { timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(at * 1000));
    const value = (/** @type {string} */ type) => parts.find((part) => part.type === type)?.value ?? "";
    return `${value("year")}-${value("month")}-${value("day")}`;
  }
  /** Seconds east of UTC at this instant, for the camera's timezone. @param {number} ms */
  function zoneOffset(ms) {
    const parts = new Intl.DateTimeFormat("en-US", { timeZone: timezone, hour12: false, year: "numeric",
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }).formatToParts(new Date(ms));
    const value = (/** @type {string} */ type) => Number(parts.find((part) => part.type === type)?.value ?? 0);
    const shown = Date.UTC(value("year"), value("month") - 1, value("day"), value("hour") % 24, value("minute"), value("second"));
    return (shown - ms) / 1000;
  }
  /** @param {number} year @param {number} month @param {number} day @param {number} hour @param {number} minute @param {number} [second] */
  function epochAt(year, month, day, hour, minute, second = 0) {
    const guess = Date.UTC(year, month - 1, day, hour, minute, second);
    return (guess - zoneOffset(guess) * 1000) / 1000;
  }
  /** @param {string} key */
  function dayStart(key) {
    const [year, month, day] = key.split("-").map(Number);
    return epochAt(year, month, day, 0, 0);
  }
  /** @param {string} key @param {number} delta */
  function shiftDay(key, delta) {
    const [year, month, day] = key.split("-").map(Number);
    return new Date(Date.UTC(year, month - 1, day) + delta * 86400000).toISOString().slice(0, 10);
  }
  /** @param {number} at @returns {string} */
  function wallValue(at) {
    const parts = new Intl.DateTimeFormat("en-US", { timeZone: timezone, hour12: false, year: "numeric",
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }).formatToParts(new Date(at * 1000));
    const value = (/** @type {string} */ type) => parts.find((part) => part.type === type)?.value ?? "00";
    return `${value("year")}-${value("month")}-${value("day")}T${String(Number(value("hour")) % 24).padStart(2, "0")}:${value("minute")}:${value("second")}`;
  }
  /** @param {string} value */
  function fromWallValue(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(value);
    if (!match) return NaN;
    return epochAt(Number(match[1]), Number(match[2]), Number(match[3]), Number(match[4]), Number(match[5]), Number(match[6] ?? 0));
  }
  /** @param {Index} data @param {string} key */
  function coverageFor(data, key) {
    const start = dayStart(key), end = dayStart(shiftDay(key, 1));
    const segments = data.ranges
      .map((entry) => ({ start: Math.max(entry.start, start), end: Math.min(entry.end, end) }))
      .filter((segment) => segment.end - segment.start >= 2)
      .sort((a, b) => a.start - b.start);
    return { start, end, segments };
  }
  /** @param {string} key @param {string} today */
  function dayLabel(key, today) {
    if (key === today) return "Today";
    const [year, month, day] = key.split("-").map(Number);
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, weekday: "short" })
      .format(new Date(epochAt(year, month, day, 12, 0) * 1000));
  }
  /** @param {string} key */
  function dayFullLabel(key) {
    const [year, month, day] = key.split("-").map(Number);
    return new Intl.DateTimeFormat("en-US", { timeZone: timezone, weekday: "short", month: "short", day: "numeric" })
      .format(new Date(epochAt(year, month, day, 12, 0) * 1000));
  }
  /** @param {Index} data @returns {Day[]} */
  function dayList(data) {
    const today = dayKeyOf(Date.now() / 1000);
    const earliest = data.ranges.length ? dayKeyOf(data.ranges[0].start) : today;
    const windowStart = shiftDay(today, -4);
    const start = earliest < windowStart ? earliest : windowStart;
    /** @type {string[]} */ const keys = [];
    for (let key = start; key <= today; key = shiftDay(key, 1)) keys.push(key);
    return keys.slice(-7).map((key) => {
      const coverage = coverageFor(data, key);
      return { key, label: dayLabel(key, today), enabled: coverage.segments.length > 0,
        dotted: data.moments.some((moment) => dayKeyOf(moment.at) === key) };
    });
  }
  /** @param {Index} data */
  function paintDays(data) {
    const list = dayList(data);
    const control = segmented("Choose a day", list.map((day) => ({ value: day.key, label: day.label })), dayKey, selectDay);
    control.querySelectorAll("button").forEach((button, i) => {
      const day = list[i];
      button.disabled = !day.enabled;
      button.setAttribute("aria-label", `${dayFullLabel(day.key)}${day.enabled ? "" : ", no video saved"}`);
      if (day.dotted) button.append(h("span", { class: "camera-day-dot", "aria-hidden": "true" }));
    });
    days.replaceChildren(control);
  }
  /** @param {Index} data */
  function paintTimeline(data) {
    const day = coverageFor(data, dayKey);
    if (!day.segments.length) return;
    const start = day.segments[0].start, end = day.segments[day.segments.length - 1].end;
    const span = Math.max(1, end - start);
    slider.min = String(Math.ceil(start)); slider.max = String(Math.floor(end));
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 1000 30");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    for (const segment of day.segments) {
      const rect = document.createElementNS(svg.namespaceURI, "rect");
      rect.setAttribute("x", String((segment.start - start) / span * 1000));
      rect.setAttribute("width", String((segment.end - segment.start) / span * 1000));
      rect.setAttribute("height", "4"); rect.setAttribute("y", "24"); svg.append(rect);
    }
    // At phone width each lane has at most one one-pixel mark per ~5 px.
    // Density cannot cover the recording/gap band beneath it.
    const bins = new Set();
    for (const moment of data.moments) {
      if (moment.at < start || moment.at > end) continue;
      const bin = Math.max(0, Math.min(71, Math.floor((moment.at - start) / span * 72)));
      const binKey = `${moment.kind}:${bin}`;
      if (bins.has(binKey)) continue;
      bins.add(binKey);
      const mark = document.createElementNS(svg.namespaceURI, "rect");
      for (const [name, value] of Object.entries({ x: String(bin / 72 * 1000 + 5), width: "4", height: "7",
        y: moment.kind === "dish" ? "4" : "13", rx: "2", class: moment.kind })) mark.setAttribute(name, value);
      svg.append(mark);
    }
    timeline.replaceChildren(svg, slider);
    range.replaceChildren(h("span", {}, minuteLabel(start)), h("span", {}, minuteLabel(end)));
    if (playhead >= start && playhead <= end) slider.value = String(playhead);
    fillScrub();
  }
  /** @param {string} key */
  function selectDay(key) {
    if (!index) return;
    const day = coverageFor(index, key);
    if (!day.segments.length) return;
    dayKey = key;
    paintDays(index);
    paintTimeline(index);
    const start = day.segments[0].start, end = day.segments[day.segments.length - 1].end;
    const target = playhead >= start && playhead <= end ? playhead : start + 1;
    chosen.textContent = "";
    void load(target, player.playing);
  }
  /** @param {Moment[]} moments */
  function groupVisits(moments) {
    const seen = new Set();
    const unique = moments
      .filter((moment) => {
        const id = `${moment.at}:${moment.kind}:${moment.label}`;
        if (seen.has(id)) return false;
        seen.add(id);
        return true;
      })
      .sort((a, b) => a.at - b.at);
    /** @type {Visit[]} */ const groups = [];
    for (const moment of unique) {
      const last = groups[groups.length - 1];
      // One visit is a run of events at most ten minutes apart, capped so a
      // busy evening does not collapse into a single unreadable row.
      if (last && moment.at - last.end <= 600 && moment.at - last.start <= 1800) last.end = moment.at;
      else groups.push({ start: moment.at, end: moment.at, items: [] });
      groups[groups.length - 1].items.push(moment);
    }
    return groups;
  }
  /** @param {Visit} group */
  function visitTime(group) {
    const time = (/** @type {number} */ at) => new Intl.DateTimeFormat("en-US", { timeZone: timezone,
      hour: "numeric", minute: "2-digit" }).format(new Date(at * 1000));
    const weekday = (/** @type {number} */ at) => new Intl.DateTimeFormat("en-US", { timeZone: timezone,
      weekday: "short" }).format(new Date(at * 1000));
    const start = time(group.start), end = time(group.end);
    if (dayKeyOf(group.start) !== dayKeyOf(group.end))
      return `${weekday(group.start)} ${start} – ${weekday(group.end)} ${end}`;
    if (start === end) return `${weekday(group.start)} ${start}`;
    const [startClock, startMeridiem] = start.split(" ");
    const [, endMeridiem] = end.split(" ");
    // "7:06 PM – 7:17 PM" reads as "7:06–7:17 PM" when the half of day matches.
    return `${weekday(group.start)} ${startMeridiem === endMeridiem ? startClock : start}–${end}`;
  }
  /** @param {Visit} group */
  function describe(group) {
    const dishes = group.items.filter((moment) => moment.kind === "dish").length;
    const people = group.items.length - dishes;
    const parts = [];
    if (people) parts.push(people === 1 ? "1 person" : `${people} people`);
    if (dishes) parts.push(dishes === 1 ? "1 dish" : `${dishes} dishes`);
    return parts.join(", ") || "Activity";
  }
  /** @param {Visit} group @param {boolean} playing */
  function visitCard(group, playing) {
    const dish = group.items.some((moment) => moment.kind === "dish");
    const card = row({ label: visitTime(group), detail: describe(group), value: "Playing", chevron: false,
      leading: dish ? "dish" : "person", tile: dish ? "blue" : "orange",
      run: () => {
        player.mark(group.items[0]?.track ?? null);
        void load(group.start, true);
      } });
    const spoken = `${visitTime(group)}. ${describe(group)}.`;
    card.classList.add("camera-visit");
    card.classList.toggle("is-playing", playing);
    for (const [name, value] of Object.entries({ "data-start": String(group.start), "data-end": String(group.end),
      "data-label": spoken, "aria-label": playing ? `${spoken} Playing now.` : `${spoken} Play this recording.` }))
      card.setAttribute(name, value);
    const label = card.querySelector(".row-value");
    if (label instanceof HTMLElement) { label.classList.add("camera-playing"); label.hidden = !playing; }
    return card;
  }
  /** @param {number} at */
  function showMoments(at) {
    if (!index) return;
    const groups = groupVisits(index.moments);
    const active = groups
      .filter((group) => at >= group.start - 60 && at <= group.end + 120)
      .sort((a, b) => Math.abs(a.start - at) - Math.abs(b.start - at))[0] ?? null;
    const ordered = groups
      .map((group) => ({ group, distance: group === active ? -1 : Math.abs(group.start - at) }))
      .sort((a, b) => a.distance - b.distance || b.group.start - a.group.start)
      .slice(0, 10);
    lastPaint = Date.now();
    if (!ordered.length) {
      visits.replaceChildren(row({ static: true, label: "Nothing seen yet",
        detail: "The camera hasn’t seen dishes or people in the saved video yet." }));
      return;
    }
    visits.replaceChildren(...ordered.map(({ group }) => visitCard(group, group === active)));
  }
  /** @param {number} at */
  function paintPlaying(at) {
    const now = Date.now();
    if (now - lastPaint < 900) return;
    lastPaint = now;
    const low = Number(slider.min), high = Number(slider.max);
    if (!dragging && Number.isFinite(low) && Number.isFinite(high) && at >= low && at <= high) {
      slider.value = String(at);
      fillScrub();
    }
    jumpValue.textContent = shortLabel(at);
    for (const card of visits.querySelectorAll(".camera-visit")) {
      const start = Number(card.getAttribute("data-start")), end = Number(card.getAttribute("data-end"));
      const on = at >= start - 60 && at <= end + 120;
      if (card.classList.contains("is-playing") === on) continue;
      card.classList.toggle("is-playing", on);
      const label = card.querySelector(".camera-playing");
      if (label instanceof HTMLElement) label.hidden = !on;
      const spoken = card.getAttribute("data-label") ?? "";
      card.setAttribute("aria-label", on ? `${spoken} Playing now.` : `${spoken} Play this recording.`);
    }
  }
  slider.addEventListener("input", () => {
    dragging = true;
    fillScrub();
    chosen.textContent = `Go to ${clockLabel(Number(slider.value))}`;
  });
  slider.addEventListener("change", () => {
    dragging = false;
    chosen.textContent = "";
    void load(Number(slider.value), player.playing);
  });
  slider.addEventListener("blur", () => { dragging = false; });
  async function refreshIndex() {
    refresh.disabled = true;
    try {
      const data = await getFootage();
      if (!alive) return;
      index = data; timezone = data.timezone;
      if (!data.ranges.length) {
        status.textContent = "No video saved yet. Check back in a few minutes.";
        browse.hidden = true; visits.replaceChildren(); return;
      }
      const latest = data.ranges[data.ranges.length - 1].end;
      const wanted = params.get("at");
      const wantedAt = wanted === null ? latest - 10 : Number(wanted);
      const at = Number.isFinite(wantedAt) ? wantedAt : latest - 10;
      dayKey = openingDay(dayList(data), dayKey, dayKeyOf(at));
      browse.hidden = false;
      paintDays(data);
      paintTimeline(data);
      if (!player.current) {
        showMoments(at);
        await load(at);
      } else {
        showMoments(playhead);
      }
      jump.min = wallValue(data.ranges[0].start);
      jump.max = wallValue(latest);
    } catch (error) {
      if (alive) status.textContent = "Couldn’t load the video list. Try again in a minute.";
    } finally { if (alive) refresh.disabled = false; }
  }
  void refreshIndex();
  return root;
}

/** @returns {SVGElement} */
function refreshGlyph() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [key, value] of Object.entries({ viewBox: "0 0 24 24", width: "20", height: "20",
    fill: "none", stroke: "currentColor", "stroke-width": "1.65", "stroke-linecap": "round",
    "stroke-linejoin": "round", "aria-hidden": "true" }))
    svg.setAttribute(key, value);
  for (const d of ["M20 11.5a8 8 0 1 0-2.6 6.9", "M20 5.4v6h-6"]) {
    const path = document.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}
