// Parse the untrusted API boundary once; views receive complete, typed records.
/** @param {unknown} value @returns {Record<string, unknown>} */
function object(value) {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw new Error("Invalid house response");
  return /** @type {Record<string, unknown>} */ (value);
}
/** @param {unknown} value */
function string(value) {
  if (typeof value !== "string") throw new Error("Invalid house text");
  return value;
}
/** @param {unknown} value */
function number(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0)
    throw new Error("Invalid house number");
  return value;
}
/** @param {unknown} value */
function boolean(value) {
  if (typeof value !== "boolean") throw new Error("Invalid house flag");
  return value;
}
/** @param {unknown} value */
function id(value) {
  if (
    typeof value === "string" ||
    (typeof value === "number" && Number.isFinite(value))
  )
    return value;
  throw new Error("Invalid house identity");
}
/** @template T @param {unknown} value @param {(item: unknown) => T} parse */
function array(value, parse) {
  if (!Array.isArray(value)) throw new Error("Invalid house list");
  return value.map(parse);
}
/** @template T @param {unknown} value @param {(item: unknown) => T} parse */
function nullable(value, parse) {
  return value == null ? null : parse(value);
}
/** Accounts are often stored as lowercase logins; people read them as names.
 * @param {string} name */
export function displayName(name) {
  return name === name.toLowerCase()
    ? name.replace(/(^|[\s-])(\p{L})/gu, (_, gap, letter) => gap + letter.toUpperCase())
    : name;
}
/** @param {string} title */
export function dishTitle(title) {
  const parts = title.split(", ");
  if (!parts.every((part) => /^\d+ \p{L}/u.test(part))) return title;
  const names = parts.map((part) => part.replace(/^1 /, ""));
  const text = names.length > 1 ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}` : names[0];
  return text[0].toUpperCase() + text.slice(1);
}
/** @param {unknown} value */
const dishName = (value) => dishTitle(string(value));
/** @param {unknown} value */
const personName = (value) => displayName(string(value));
/** @param {unknown} value */
export function resident(value) {
  const r = object(value);
  return { id: id(r.id), name: personName(r.name) };
}
/** @param {unknown} value */
export function me(value) {
  const m = object(value);
  return { resident: resident(m.resident), house: string(m.house) };
}
/** @param {unknown} value */
export function join(value) {
  const j = object(value),
    login = string(j.login);
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(login))
    throw new Error("Invalid login name");
  return { login };
}
/** @param {unknown} value */
export function joinOptions(value) {
  const invite = object(value);
  return {
    residents: array(invite.residents, (value) => {
      const person = object(value);
      return { id: number(person.id), name: personName(person.name), has_account: boolean(person.has_account) };
    }),
    expires_at: string(invite.expires_at),
  };
}
/** @param {unknown} value */
function dispute(value) {
  const d = object(value),
    state = string(d.state);
  if (state !== "open" && state !== "upheld" && state !== "overturned")
    throw new Error("Invalid dispute state");
  return {
    state,
    by: resident(d.by),
    note: string(d.note),
    at: string(d.at),
    settled_by: nullable(d.settled_by, resident),
  };
}
/** @param {unknown} value */
function timestamp(value) {
  const at = string(value);
  if (!Number.isFinite(Date.parse(at))) throw new Error("Invalid house timestamp");
  return at;
}
/** @param {unknown} value */
function claims(value) {
  return value == null ? [] : array(value, (item) => {
    const c = object(item);
    const kind = string(c.kind), at = timestamp(c.at);
    const footageAt = c.footage_at === undefined && !["visibility_gap", "firsthand"].includes(kind)
      ? new Date(Math.max(0, Date.parse(at) - 5000)).toISOString()
      : nullable(c.footage_at, timestamp);
    return { kind, label: string(c.label), at, footage_at: footageAt, panel: nullable(c.panel, string),
      dish_id: id(c.dish_id), image_url: nullable(c.image_url, string) };
  });
}
/** @param {unknown} value */
function coverage(value) {
  if (value == null) return null;
  const c = object(value);
  if (c.state !== "ready" && c.state !== "paused" && c.state !== "unknown")
    throw new Error("Invalid house coverage");
  return { state: c.state, message: string(c.message), since: nullable(c.since, timestamp) };
}
/** @param {unknown} value */
function cleanupItem(value) {
  const c = object(value);
  return { id: id(c.id), title: dishName(c.title), location: string(c.location),
    last_seen_at: nullable(c.last_seen_at, timestamp), due_at: nullable(c.due_at, timestamp),
    cleanup_status: string(c.cleanup_status),
    visibility: nullable(c.visibility, string), evidence_id: nullable(c.evidence_id, string),
    evidence_at: nullable(c.evidence_at, timestamp),
    handling_at: nullable(c.handling_at, number), resident_name: nullable(c.resident_name, personName),
    reported_at: nullable(c.reported_at, timestamp), reported_by: nullable(c.reported_by, id),
    sightings: c.sightings == null ? [] : array(c.sightings, (v) => {
      const photo = object(v);
      return { at: timestamp(photo.at), id: nullable(photo.id, string) };
    }) };
}
/** @param {unknown} value */
export function dish(value) {
  const d = object(value);
  return {
    id: id(d.id),
    kind: string(d.kind),
    title: dishName(d.title),
    location: string(d.location),
    out_since: string(d.out_since),
    due_at: string(d.due_at),
    gone_at: nullable(d.gone_at, string),
    points: points(d.points),
    resident: nullable(d.resident, resident),
    named_by: nullable(d.named_by, resident),
    named_at: nullable(d.named_at, string),
    dispute: nullable(d.dispute, dispute),
    filmstrip_url: nullable(d.filmstrip_url, string),
    photo_url: nullable(d.photo_url, string),
    claims: claims(d.claims),
    verified_proof: d.verified_proof === true,
    ...mediaSize(d),
    can_name: boolean(d.can_name),
    can_dispute: boolean(d.can_dispute),
    can_settle: boolean(d.can_settle),
  };
}
/** @param {unknown} value */
export function week(value) {
  const x = object(value),
    w = object(x.week),
    r = object(x.rules),
    weights = object(r.weights);
  const timezone = string(w.timezone);
  new Intl.DateTimeFormat("en", { timeZone: timezone });
  const visits = array(x.visits, visit);
  return {
    me: nullable(x.me, me),
    start_week: string(x.start_week),
    week: {
      start: string(w.start),
      end: string(w.end),
      closes_at: string(w.closes_at),
      closed: boolean(w.closed),
      timezone,
    },
    rules: {
      enabled: boolean(r.enabled),
      weights: {
        pan: number(weights.pan),
        pot: number(weights.pot),
        default: number(weights.default),
      },
      min_points: number(r.min_points),
      min_lead: number(r.min_lead),
    },
    standings: array(x.standings, (item) => {
      const s = object(item);
      return {
        resident_id: id(s.resident_id),
        name: personName(s.name),
        points: points(s.points),
        dishes: number(s.dishes),
      };
    }),
    pick: pick(x.pick),
    on_duty: nullable(x.on_duty, (item) => {
      const d = object(item);
      return {
        resident_id: id(d.resident_id),
        name: personName(d.name),
        since: string(d.since),
        why: string(d.why),
      };
    }),
    dishes: x.dishes == null ? visits.flatMap((item) => item.dishes) : array(x.dishes, dish),
    visits,
    recent_proof: nullable(x.recent_proof, (item) => {
      const proof = object(item);
      return { id: id(proof.id), title: dishName(proof.title), location: string(proof.location), start: string(proof.start) };
    }),
    coverage: coverage(x.coverage ?? w.coverage),
    answerable_visit_id: nullable(x.answerable_visit_id, id),
    cleanup_items: x.cleanup_items == null ? [] : array(x.cleanup_items, cleanupItem),
    unnamed_count: number(x.unnamed_count),
    unreviewed_count: number(x.unreviewed_count),
    clear_count: number(x.clear_count),
    weak_count: number(x.weak_count),
    verdicts: array(x.verdicts, (item) => {
      const v = object(item);
      return {
        ...verdict(v),
        visit_id: id(v.visit_id),
        title: dishName(v.title),
        of_visit_id: nullable(v.of_visit_id, string),
      };
    }),
    weeks: array(x.weeks, (item) => {
      const h = object(item);
      return {
        start: string(h.start),
        pick_name: nullable(h.pick_name, personName),
        closed: boolean(h.closed),
      };
    }),
  };
}
/** @param {unknown} value */
function pick(value) {
  const p = object(value),
    state = string(p.state);
  const fields = {
    points: points(p.points),
    lead: points(p.lead),
    needed_points: points(p.needed_points),
    needed_lead: points(p.needed_lead),
    reason: string(p.reason),
  };
  if (state === "pick")
    return {
      ...fields,
      state,
      resident_id: id(p.resident_id),
      name: personName(p.name),
    };
  if (
    state !== "too_close" &&
    state !== "below_minimum" &&
    state !== "disabled" &&
    state !== "tie"
  )
    throw new Error("Invalid pick state");
  if (p.resident_id !== null || p.name !== null)
    throw new Error("A non-pick cannot name a person");
  return { ...fields, state, resident_id: null, name: null };
}
/** @param {unknown} value */
function points(value) {
  const n = number(value);
  if (n < 0 || !Number.isInteger(n * 2)) throw new Error("Invalid points");
  return n;
}
/** @param {unknown} value */
function guess(value) {
  const g = object(value);
  return {
    resident_id: id(g.resident_id),
    name: personName(g.name),
    basis: string(g.basis),
    suggestion_id: nullable(g.suggestion_id, number),
    confidence: nullable(g.confidence, number),
    evidence: g.evidence == null ? [] : array(g.evidence, (value) => {
      const frame = object(value);
      return {
        dish_id: id(frame.dish_id),
        image_url: string(frame.image_url),
        at: string(frame.at),
        earlier_activity_at: nullable(frame.earlier_activity_at, number),
      };
    }),
  };
}
/** @param {unknown} value */
export function visit(value) {
  const v = object(value);
  return {
    id: id(v.id),
    visit_id: id(v.id),
    dishes: v.dishes == null ? [] : array(v.dishes, dish),
    item_id: /** @type {ReturnType<typeof id>|null} */ (null),
    hidden: v.hidden === undefined ? false : boolean(v.hidden),
    split: v.split === undefined ? false : boolean(v.split),
    can_split: v.can_split === undefined ? null : boolean(v.can_split),
    dish_ids: array(v.dish_ids, id),
    title: dishName(v.title),
    area: string(v.area),
    at: string(v.at),
    points: points(v.points),
    filmstrip_url: nullable(v.filmstrip_url, string),
    photo_url: nullable(v.photo_url, string),
    claims: claims(v.claims),
    ...mediaSize(v),
    arrival_seen: boolean(v.arrival_seen),
    evidence: evidence(v.evidence),
    reason: nullable(v.reason, string),
    resident: nullable(v.resident, resident),
    named_by: nullable(v.named_by, resident),
    named_at: nullable(v.named_at, string),
    guess: nullable(v.guess, guess),
    can_suggest: v.can_suggest === undefined ? false : boolean(v.can_suggest),
    verdict: nullable(v.verdict, verdict),
    dispute: nullable(v.dispute, dispute),
    can_name: boolean(v.can_name),
    can_dispute: boolean(v.can_dispute),
    can_settle: boolean(v.can_settle),
  };
}

/** @param {unknown} value */
export function visitGuess(value) {
  return nullable(object(value).guess, guess);
}

/** @param {unknown} value @returns {{kind:'not_dish'|'clean'|'duplicate'|'cant_tell',by:ReturnType<typeof resident>|null,at:string}} */
function verdict(value) {
  const v = object(value),
    kind = string(v.kind);
  if (
    kind !== "not_dish" &&
    kind !== "clean" &&
    kind !== "duplicate" &&
    kind !== "cant_tell"
  )
    throw new Error("Invalid visit verdict");
  return { kind, by: nullable(v.by, resident), at: string(v.at) };
}

/** @param {unknown} value */
function dimension(value) {
  const n = number(value);
  if (!Number.isInteger(n) || n <= 0)
    throw new Error("Invalid image dimension");
  return n;
}
/** @param {Record<string, unknown>} value */
function mediaSize(value) {
  return {
    filmstrip_width: nullable(value.filmstrip_width, dimension),
    filmstrip_height: nullable(value.filmstrip_height, dimension),
    photo_width: nullable(value.photo_width, dimension),
    photo_height: nullable(value.photo_height, dimension),
  };
}

/** @param {unknown} value @returns {'strong'|'fair'|'weak'} */
function evidence(value) {
  if (value !== "strong" && value !== "fair" && value !== "weak")
    throw new Error("Invalid evidence rating");
  return value;
}

/** @param {unknown} value */
export function footage(value) {
  const v = object(value), timezone = string(v.timezone);
  new Intl.DateTimeFormat("en", { timeZone: timezone });
  return {
    timezone,
    ranges: array(v.ranges, (item) => {
      const r = object(item), start = number(r.start), end = number(r.end);
      if (end <= start) throw new Error("Invalid recording range");
      return { start, end };
    }),
    moments: array(v.moments, (item) => {
      const m = object(item), kind = string(m.kind);
      if (kind !== "dish" && kind !== "person") throw new Error("Invalid footage moment");
      const track = nullable(m.track, item => {
        const t = object(item), clip = string(t.clip);
        const frames = array(t.frames, item => {
          const f = object(item), box = array(f.box, number), offset = number(f.offset);
          if (box.length !== 4 || box.some(n => n > 1) || offset > 60) throw new Error("Invalid dish outline");
          return { offset, box };
        });
        if (!/^[a-f0-9]{32}$/.test(clip) || frames.length > 16) throw new Error("Invalid marked recording");
        return { clip, frames };
      });
      return { at: number(m.at), kind, label: string(m.label), track };
    }),
    clock_estimated: boolean(v.clock_estimated),
  };
}
/** @param {unknown} value */
export function footageChunk(value) {
  const v = object(value), start = number(v.start), end = number(v.end);
  if (end <= start || end - start > 60) throw new Error("Invalid recording duration");
  return { url: string(v.url), start, end, offset: number(v.offset),
    previous: nullable(v.previous, number), next: nullable(v.next, number),
    expires: number(v.expires), clock_estimated: boolean(v.clock_estimated) };
}

/** @param {unknown} value */
export function investigation(value) {
  const result = object(value), status = result.status ?? "complete";
  if (status !== "running" && status !== "complete" && status !== "unavailable")
    throw new Error("Invalid investigation status");
  const job = nullable(result.id, string);
  if (status === "running" && !job?.match(/^[a-z0-9-]+$/i))
    throw new Error("Invalid investigation identity");
  return { status, job, message: nullable(result.message, string),
    coverage: nullable(result.coverage, (item) => {
      const c = object(item);
      return { sampled: number(c.sampled), start: number(c.start), end: number(c.end),
        limited: boolean(c.budget_exhausted) };
    }),
    links: result.links == null ? [] : array(result.links, (item) => {
      const link = object(item);
      return { from: number(link.from), to: number(link.to), status: string(link.status) };
    }),
    segments: array(result.segments, (item) => {
      const s = object(item);
      return { at: number(s.at), label: string(s.label), kind: nullable(s.kind, string),
        end: nullable(s.end_at, number), uncertainty: nullable(s.uncertainty, string) };
    }),
    gaps: result.gaps == null ? [] : array(result.gaps, (item) => {
      const gap = object(item);
      return { start: number(gap.start), end: number(gap.end) };
    }),
  };
}
