// Local-only API + static server. Never deploy this directory or private photos.
import http from "node:http";
import { execFileSync } from "node:child_process";
import { readFile, stat } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
const site = fileURLToPath(new URL("../", import.meta.url));
const port = Number(process.env.PORT || 4317);
const scratch =
  process.env.DISHWATCH_SCRATCH ||
  "/Volumes/Neural/dishwatch-scratch/houseleague/laneC";
const fixtureRoot = path.join(
  process.env.DISHWATCH_OUTPUT || scratch,
  "review3/fixtures",
);
const fixtureInfo = JSON.parse(
  execFileSync(
    process.env.PYTHON || "/Volumes/Neural/WashDishes/.venv/bin/python",
    [path.join(site, "dev/fixtures.py"), "--output", fixtureRoot],
    { encoding: "utf8" },
  ),
);
const slugs = [
  "ezzy",
  "wren",
  "nico",
  "finn",
  "jules",
  "theo",
  "remy",
  "ari",
  "milo",
  "leo",
];
const residents = slugs.map((slug, i) => ({
  id: i + 1,
  slug,
  name: slug[0].toUpperCase() + slug.slice(1),
}));
const clipFile = path.join(fixtureRoot, "footage-demo.mp4");
execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-f", "lavfi", "-i",
  "testsrc2=size=640x360:rate=10:duration=30", "-pix_fmt", "yuv420p",
  "-movflags", "+faststart", clipFile]);
const auditClip = path.join(fixtureRoot, "footage-kitchen.mp4");
execFileSync("ffmpeg", ["-y", "-loglevel", "error", "-loop", "1", "-i",
  path.join(fixtureRoot, fixtureInfo["101"].photo), "-t", "30", "-r", "10",
  "-vf", "scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2",
  "-pix_fmt", "yuv420p", "-movflags", "+faststart", auditClip]);
const footageStart = Math.floor(Date.now() / 1000) - 3600;
const priorMoments = [
  { start: 281, end: 329, at: 305, seconds: 45, photo: "101" },
  { start: 196, end: 227, at: 210, seconds: 29, photo: "104" },
  { start: 103, end: 115, at: 108, seconds: 12, photo: "105" },
];
const at = "2026-11-03T01:00:00-08:00";
let closesAt = null,
  dutyMode = "carry",
  offline = false,
  malformed = false,
  delay = 0;
let learningState = "cards",
  learningAnswers = [],
  helpCards = [];
let dishes = [];
let busy = false;
let auditMode = false, coverage = "ready", stillHere = false;
const washedBy = new Map();
let washed = new Set(), splitVisits = new Set(), caseDisplays = new Set();
let investigations = new Map();
const skippedItems = new Set();
let confirmed = new Set();
let passwords = new Map();
let invites = new Set();
const lookup = (id) => {
  const r = residents.find((r) => r.id === id);
  return r ? { id: r.id, name: r.name } : null;
};
function item(id, kind, owner = null, dispute = null) {
  const fixture = fixtureInfo[String(id)] || fixtureInfo["101"];
  return {
    id,
    kind,
    title:
      kind === "pan"
        ? "Pan by the stove"
        : kind === "pot"
          ? "Pot on the counter"
          : kind === "plate"
            ? "Dinner plate"
            : kind === "cup"
              ? "Cup on the counter"
              : "Bowl by the sink",
    location: fixture.area,
    out_since:
      id >= 200
        ? id < 300
          ? "2026-10-27T14:17:22-08:00"
          : "2026-10-20T14:17:22-07:00"
        : fixture.at,
    due_at: new Date(Date.parse(fixture.at) + 2 * 3600000).toISOString(),
    gone_at: null,
    points: ["pan", "pot"].includes(kind) ? 2 : 1,
    resident: lookup(owner),
    named_by: owner ? lookup(6) : null,
    named_at: owner ? at : null,
    dispute,
    filmstrip_url:
      id >= 200 ? null : `http://127.0.0.1:${port}/dev/photos/${fixture.strip}`,
    photo_url:
      id >= 200 ? null : `http://127.0.0.1:${port}/dev/photos/${fixture.photo}`,
    filmstrip_width: id >= 200 ? null : fixture.width,
    filmstrip_height: id >= 200 ? null : fixture.height,
    photo_width: id >= 200 ? null : fixture.photo_width,
    photo_height: id >= 200 ? null : fixture.photo_height,
    arrival_seen: fixture.arrival_seen,
    evidence: id === 113 ? "weak" : id === 101 ? "strong" : "fair",
    reason: id === 113 ? "Arrival not recorded · No one in the photos" : null,
    verdict: null,
    can_name: false,
    can_dispute: false,
    can_settle: false,
  };
}
function reset() {
  auditMode = false;
  busy = false;
  coverage = "ready";
  stillHere = false;
  washed.clear();
  skippedItems.clear();
  splitVisits.clear();
  caseDisplays.clear();
  investigations.clear();
  learningAnswers = [];
  learningState = "cards";
  helpCards = ["present", "kind", "missed", "identity", "same"].map(
    (task, i) => ({
      id: i + 1,
      task,
      box: task === "missed" ? null : [0.2, 0.4, 0.3, 0.35],
      reason: i === 0 ? "Uncertain detection" : "A second look helps",
      captured_at: at,
      image_url: `http://127.0.0.1:${port}/dev/photos/101-later.jpg`,
      other_image_url:
        task === "same"
          ? `http://127.0.0.1:${port}/dev/photos/103-later.jpg`
          : null,
    }),
  );
  confirmed.clear();
  passwords = new Map(slugs.map((s) => [s, "house-demo"]));
  invites = new Set(["demo-invite", "demo-reset"]);
  dishes = [
    item(101, "pan"),
    item(102, "pot"),
    item(103, "plate"),
    item(104, "pan", 1),
    item(105, "pot", 3, {
      state: "open",
      by: lookup(3),
      note: "I was making tea. That pot was already there when I came in.",
      at,
      settled_by: null,
    }),
    item(106, "pan", 2),
    item(107, "pot", 2),
    item(108, "pan", 2),
    item(109, "plate", 2),
    item(110, "pot", 4),
    item(111, "bowl", 4),
    {
      ...item(112, "bowl"),
      title: "Object near the stove",
      verdict: { kind: "not_dish", by: lookup(9), at },
    },
  ];
  closesAt = null;
  dutyMode = "carry";
  offline = false;
  malformed = false;
  delay = 0;
}
reset();
const minutesAgo = (minutes) => new Date(Date.now() - minutes * 60000).toISOString();
function busyDishes() {
  const recent = (id, kind, title, location, out, owner, fixture) => ({
    ...item(id, kind, owner),
    title,
    location,
    out_since: minutesAgo(out),
    due_at: minutesAgo(out - 120),
    points: owner ? 0 : ["pan", "pot"].includes(kind) ? 2 : 1,
    photo_url: `http://127.0.0.1:${port}/dev/photos/${fixture}-later.jpg`,
    filmstrip_url: `http://127.0.0.1:${port}/dev/photos/${fixture}-strip.jpg`,
    named_at: owner ? minutesAgo(30) : null,
    evidence: "strong",
  });
  return [
    recent(120, "pan", "1 pan", "Island sink", 190, 2, 104),
    recent(121, "bowl", "2 bowls", "Counter by the stove", 150, null, 110),
    recent(122, "plate", "1 plate", "Dining table", 430, 3, 103),
  ];
}
function busyCleanup() {
  const named = (id) => dishes.find((d) => d.id === id)?.resident?.name ?? null;
  const row = (id, title, location, out, more) => ({
    id, title, location, last_seen_at: minutesAgo(4), due_at: minutesAgo(out - 120),
    cleanup_status: washed.has(id) ? "reported_washed" : "out", reported_at: null, reported_by: null,
    resident_name: dishes.find((d) => d.id === id)?.dispute?.state === "open" ? null : named(id),
    ...(washed.has(id) ? { reported_at: minutesAgo(0), reported_by: washedBy.get(id) } : {}), ...more,
  });
  return [
    row(120, "1 pan", "Island sink", 190, { evidence_id: "busy-120" }),
    row(121, "2 bowls", "Counter by the stove", 150, {}),
    row(122, "1 plate", "Dining table", 430, { visibility: "last_seen", last_seen_at: minutesAgo(75) }),
    row(123, "1 cup", "Counter by the stove", 80, {}),
    row(124, "1 pot", "Island sink", 300, { cleanup_status: "reported_washed", reported_at: minutesAgo(18), reported_by: 4 }),
    row(125, "3 cups", "Dining table", 260, { cleanup_status: "verified_removed" }),
  ].filter((card) => dishes.find((d) => d.id === card.id)?.verdict?.kind !== "not_dish");
}
function permissions(d, user) {
  return {
    ...d,
    can_name: !skippedItems.has(`${user.id}:${d.id}`) && !d.resident && (!d.verdict || d.verdict.kind === "cant_tell"),
    can_dispute: d.resident?.id === user.id && !d.dispute,
    can_settle:
      d.dispute?.state === "open" &&
      d.dispute.by.id !== user.id &&
      d.resident?.id !== user.id &&
      d.named_by?.id !== user.id,
  };
}
function claims(id) {
  const observed = id === 101 ? [
    ["before", "Before this change", 265, "103-later.jpg"],
    ["use", "Possible use at the stove", 300, "101-later.jpg"],
    ["movement", "Carried toward the sink", 330, "104-later.jpg"],
    ["late", "Matching pan still out", 360, "101-later.jpg"],
  ] : id === 102 ? [["presence", "Pot visible on the counter", 380, "103-later.jpg"]] : [];
  return observed.map(([kind, label, time, file]) => ({
    kind, label, at: new Date((footageStart + time) * 1000).toISOString(),
    dish_id: id, footage_at: new Date((footageStart + time - 6) * 1000).toISOString(), image_url: `http://127.0.0.1:${port}/dev/photos/${file}`,
  }));
}
function visits(records, user) {
  const groups = [
    [101, 102],
    [103],
    [104],
    [105],
    [106, 107, 108, 109],
    [110, 111],
  ];
  const units = groups
    .map((ids) => records.filter((d) => ids.includes(d.id)))
    .filter((list) => list.length);
  const grouped = new Set(groups.flat());
  units.push(...records.filter((d) => !grouped.has(d.id)).map((d) => [d]));
  return units
    .map((list) => {
      const first = list[0],
        split = splitVisits.has(first.id),
        v = permissions(first, user),
        title =
          list.length === 4
            ? "2 pans, pot and plate"
            : list.length === 2
              ? list[0].kind === "pan"
                ? "Pan and pot"
                : "Pot and bowl"
              : first.title;
      const suggests = !split && v.can_name && first.id === 101 && !confirmed.has(first.id);
      return {
        id: `visit-${first.id}`,
        dish_ids: list.map((d) => d.id),
        title,
        area: fixtureInfo[String(first.id)]?.area || first.location,
        at: first.out_since,
        ...(auditMode ? {
          claims: list.flatMap((dish) => claims(dish.id)),
          dishes: list.map((dish) => ({ ...permissions(dish, user), claims: claims(dish.id), verified_proof: dish.id === 101 })),
          split,
          can_split: list.length > 1 && list.some((dish) => permissions(dish, user).can_name),
        } : {}),
        points: list.reduce((n, d) => n + d.points, 0),
        filmstrip_url: first.filmstrip_url,
        photo_url: first.photo_url,
        filmstrip_width: first.filmstrip_width,
        filmstrip_height: first.filmstrip_height,
        photo_width: first.photo_width,
        photo_height: first.photo_height,
        arrival_seen: first.arrival_seen,
        evidence: first.evidence,
        reason: first.reason,
        resident: split ? null : v.resident,
        named_by: v.named_by,
        named_at: v.named_at,
        verdict: first.verdict,
        can_suggest: suggests,
        guess: suggests ? {
                resident_id: 2,
                name: "Wren",
                suggestion_id: 1,
                confidence: .92,
                basis: "Appearance match in the reviewed use photos.",
                evidence: [{ dish_id: first.id, at: first.out_since, image_url: `http://127.0.0.1:${port}/dev/photos/101-use.jpg`,
                  earlier_activity_at: null }],
              }
            : null,
        dispute: v.dispute,
        can_name: !split && v.can_name,
        can_dispute: !split && v.can_dispute,
        can_settle: !split && v.can_settle,
      };
    })
    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))
    .sort(
      (a, b) =>
        ({ strong: 0, fair: 1, weak: 2 })[a.evidence] -
        { strong: 0, fair: 1, weak: 2 }[b.evidence],
    );
}
function week(start, user) {
  const old = start === "2026-10-26",
    older = start === "2026-10-19";
  const records = old
    ? [item(201, "pot", 2), item(202, "plate", 4)]
    : older
      ? [item(301, "pan", 1), item(302, "pot", 1), item(303, "plate", 1)]
      : dishes;
  const standings = residents
    .map((r) => {
      const owned = records.filter(
        (d) =>
          d.resident?.id === r.id &&
          !["open", "overturned"].includes(d.dispute?.state) &&
          !["not_dish", "clean", "duplicate"].includes(d.verdict?.kind),
      );
      return {
        resident_id: r.id,
        name: r.name,
        points: owned.reduce((n, d) => n + d.points, 0),
        dishes: owned.length,
      };
    })
    .sort((a, b) => b.points - a.points || a.name.localeCompare(b.name));
  const lead = standings[0].points - standings[1].points;
  const points = standings[0].points;
  const state =
    dutyMode === "disabled"
      ? "disabled"
      : points < 4
        ? "below_minimum"
        : !lead
          ? "tie"
          : lead < 2
            ? "too_close"
            : "pick";
  const pick = {
    resident_id: state === "pick" ? standings[0].resident_id : null,
    name: state === "pick" ? standings[0].name : null,
    state,
    points,
    lead,
    needed_points: state === "disabled" ? 0 : Math.max(0, 4 - points),
    needed_lead: state === "disabled" ? 0 : Math.max(0, 2 - lead),
    reason:
      state === "disabled"
        ? "Standings still count."
        : state === "pick"
          ? `${points} points · ${lead} ahead`
          : state === "tie"
            ? "Tied for first · needs a 2-point lead"
            : state === "too_close"
              ? `Too close — ${lead} point ahead, needs 2`
              : `${points ? `${points} ${points === 1 ? "point" : "points"}` : "No named points"} · needs 4`,
  };
  return {
    start_week: "2026-10-19",
    week: {
      start: old ? "2026-10-26" : older ? "2026-10-19" : "2026-11-02",
      end: old ? "2026-11-02" : older ? "2026-10-26" : "2026-11-09",
      closes_at:
        closesAt ||
        (old
          ? "2026-11-02T12:00:00-08:00"
          : older
            ? "2026-10-26T12:00:00-07:00"
            : "2026-11-09T12:00:00-08:00"),
      closed: old || older,
      timezone: "America/Los_Angeles",
    },
    rules: {
      enabled: dutyMode !== "disabled",
      weights: { pan: 2, pot: 2, default: 1 },
      min_points: 4,
      min_lead: 2,
    },
    standings,
    pick,
    on_duty:
      dutyMode === "disabled"
        ? null
        : {
            resident_id: 1,
            name: "Ezzy",
            since:
              dutyMode === "carry" ? "2026-10-26" : "2026-11-02T12:00:00-08:00",
            why:
              dutyMode === "override"
                ? "Set by the operator after a house vote."
                : "Weekly pick: 5 points · 3 ahead.",
          },
    ...(auditMode ? {
      coverage: {
        state: coverage,
        message: { ready: "The camera is recording and checking for dishes.", paused: "The camera is recording while new dish checks are paused.", unknown: "The last camera check is unavailable." }[coverage],
        since: coverage === "paused" ? new Date(footageStart * 1000).toISOString() : null,
      },
      answerable_visit_id: records.some((dish) => dish.id === 101 && !dish.resident) ? "visit-101" : null,
      cleanup_items: old || older || !records.length ? [] : busy ? busyCleanup() : [
        { id: 101, title: "Pan", location: "Island sink", visibility: stillHere ? "visible" : "last_seen", evidence_id: "sink-observation",
          evidence_at: new Date((footageStart + 400) * 1000).toISOString(),
          last_seen_at: new Date((footageStart + 400) * 1000).toISOString(), due_at: new Date((footageStart + 3600) * 1000).toISOString(),
          cleanup_status: stillHere ? "still_here" : washed.has(101) ? "reported_washed" : "out" },
        { id: 102, title: "Pot on the counter", location: "Counter",
          last_seen_at: new Date((footageStart + 380) * 1000).toISOString(), due_at: null,
          sightings: [180, 380].map((offset) => ({ at: new Date((footageStart + offset) * 1000).toISOString() })),
          cleanup_status: "verified_removed" },
      ].filter((card) => records.some((dish) => dish.id === card.id && dish.verdict?.kind !== "not_dish")),
    } : { coverage: { state: "ready", message: "The camera is recording and checking for dishes.", since: null } }),
    dishes: records.map((d) => ({ ...permissions(d, user), ...(auditMode ? { claims: claims(d.id) } : {}) })),
    visits: visits(records, user).map((visit) => ({ ...visit, guess: null })).filter(
      (v) => !["not_dish", "clean", "duplicate"].includes(v.verdict?.kind),
    ),
    verdicts: visits(records, user)
      .filter((v) =>
        ["not_dish", "clean", "duplicate"].includes(v.verdict?.kind),
      )
      .map((v) => ({
        visit_id: v.id,
        title: v.title,
        ...v.verdict,
        of_visit_id: null,
      })),
    unnamed_count: records.filter(
      (d) => !d.resident && (!d.verdict || d.verdict.kind === "cant_tell"),
    ).length,
    clear_count: visits(records, user).filter(
      (v) =>
        !v.resident &&
        v.evidence !== "weak" &&
        (!v.verdict || v.verdict.kind === "cant_tell"),
    ).length,
    weak_count:
      old || older
        ? 0
        : visits(records, user).filter(
            (v) => !v.resident && v.evidence === "weak" && !v.verdict,
          ).length,
    unreviewed_count: visits(records, user).filter(
      (v) => !v.resident && (!v.verdict || v.verdict.kind === "cant_tell"),
    ).length,
    weeks: [
      {
        start: "2026-11-02",
        pick_name: old || older ? "Wren" : pick.name,
        closed: false,
      },
      { start: "2026-10-26", pick_name: null, closed: true },
      { start: "2026-10-19", pick_name: "Ezzy", closed: true },
    ],
  };
}
const headers = JSON.parse(
  await readFile(path.join(site, "vercel.json"), "utf8"),
).headers[0].headers;
function json(res, status, data) {
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Cache-Control": "no-store",
  });
  res.end(JSON.stringify(data));
}
async function body(req) {
  let text = "";
  for await (const chunk of req) {
    text += chunk;
    if (text.length > 8192) throw new Error("Request too large");
  }
  return JSON.parse(text || "{}");
}
const server = http.createServer(async (req, res) => {
  try {
    // Mirror deployment CSP while allowing loopback HTTP for the test server.
    for (const { key, value } of headers)
      if (key !== "Strict-Transport-Security")
        res.setHeader(
          key,
          key === "Content-Security-Policy"
            ? value.replace("; upgrade-insecure-requests", "") +
                // The operator preview borrows the dashboard's fonts; the site has none.
                (req.url.startsWith("/dev/learning-operator") ? "; font-src 'self'" : "")
            : value,
        );
    const url = new URL(req.url, `http://127.0.0.1:${port}`),
      pathname = url.pathname;
    if (pathname === "/api/learning") {
      if (learningState === "load-error") {
        json(res, 503, {
          detail: "Couldn’t load learning history. Try again.",
        });
        return;
      }
      json(res, 200, {
        house_truth: learningState === "conflict" ? 24 : 0,
        runs:
          learningState === "empty"
            ? []
            : [
                {
                  id: 1,
                  started_at: at,
                  finished_at: at,
                  status: learningState === "conflict" ? "adopted" : "rejected",
                  details: {
                    train_count: learningState === "conflict" ? 16 : 0,
                    test_count: learningState === "conflict" ? 8 : 0,
                    models: {
                      probe:
                        learningState === "conflict"
                          ? {
                              status: "adopted",
                              before_accuracy: 0.8,
                              after_accuracy: 0.9,
                            }
                          : {
                              status: "insufficient_truth",
                              reason: "No independent reserved captures yet.",
                            },
                    },
                  },
                },
              ],
        conflicts:
          learningState === "conflict"
            ? [
                {
                  id: 1,
                  task: "present",
                  evidence_id: "synthetic",
                  labels: [
                    { answer: "yes", value: '"yes"', actor_id: 1 },
                    { answer: "no", value: '"no"', actor_id: 2 },
                  ],
                },
              ]
            : [],
        models: ["probe", "identity", "detector"],
      });
      return;
    }
    if (pathname.startsWith("/api/learning/") && req.method === "POST") {
      learningState = "empty";
      json(res, 200, { ok: true });
      return;
    }
    if (
      pathname === "/dev/learning-operator.html" ||
      pathname === "/dev/learning-operator.js"
    ) {
      res.writeHead(200, {
        "Content-Type": pathname.endsWith(".js")
          ? "text/javascript"
          : "text/html",
      });
      res.end(await readFile(path.join(site, pathname)));
      return;
    }
    if (pathname.startsWith("/static/") && !pathname.includes("..")) {
      const relative = pathname.slice("/static/".length);
      const file = path.join(site, "../wash_dishes/static", relative);
      res.writeHead(200, {
        "Content-Type": file.endsWith(".js")
          ? "text/javascript"
          : file.endsWith(".css")
            ? "text/css"
            : file.endsWith(".woff2")
              ? "font/woff2"
              : "application/octet-stream",
      });
      res.end(await readFile(file));
      return;
    }
    if (pathname === "/dev/footage.mp4") {
      const clip = await readFile(auditMode ? auditClip : clipFile),
        range = /bytes=(\d+)-(\d*)/.exec(req.headers.range || "");
      const from = range ? Number(range[1]) : 0,
        to = range?.[2] ? Number(range[2]) : clip.length - 1;
      res.writeHead(range ? 206 : 200, {
        "Content-Type": "video/mp4",
        "Accept-Ranges": "bytes",
        "Content-Length": to - from + 1,
        ...(range ? { "Content-Range": `bytes ${from}-${to}/${clip.length}` } : {}),
      });
      res.end(req.method === "HEAD" ? undefined : clip.subarray(from, to + 1));
      return;
    }
    if (pathname === "/dev/control" && req.method === "POST") {
      const b = await body(req);
      if (b.reset) reset();
      if ("auditMode" in b) auditMode = !!b.auditMode;
      if (b.busy) {
        auditMode = busy = true;
        dishes.push(...busyDishes());
      }
      if ("stillHere" in b) stillHere = Boolean(b.stillHere);
      if (b.halfPoints) {
        for (const dish of dishes.filter((d) => [106, 107, 108, 109].includes(d.id))) dish.points /= 2;
      }
      if (b.coverage) coverage = b.coverage;
      if (b.learningState) learningState = b.learningState;
      if (b.learningTask)
        helpCards.sort(
          (a, bCard) =>
            Number(bCard.task === b.learningTask) -
            Number(a.task === b.learningTask),
        );
      if (b.evidenceQueue) dishes.push(item(113, "cup"));
      if ("closesAt" in b) closesAt = b.closesAt;
      if (["pick", "carry", "override", "disabled"].includes(b.dutyMode))
        dutyMode = b.dutyMode;
      if ("offline" in b) offline = !!b.offline;
      if ("malformed" in b) malformed = !!b.malformed;
      if ("delay" in b) delay = Number(b.delay);
      if (b.empty) dishes = [];
      if (b.missingPhotos)
        dishes = dishes.map((d) => ({
          ...d,
          filmstrip_url: null,
          photo_url: null,
        }));
      json(res, 200, { offline, malformed, delay });
      return;
    }
    if (pathname === "/dev/sign-in" && req.method === "POST") {
      const b = await body(req);
      json(
        res,
        residents.some((r) => r.slug === b.slug) &&
          b.password === passwords.get(b.slug)
          ? 200
          : 400,
        { ok: true },
      );
      return;
    }
    if (pathname.startsWith("/house/api")) {
      if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
      if (offline) {
        json(res, 503, { detail: "Fixture offline" });
        return;
      }
      const route = pathname.slice("/house/api".length);
      if (route === "/footage") {
        json(res, 200, {
          timezone: "America/Los_Angeles",
          clock_estimated: true,
          ranges: [
            { start: footageStart, end: footageStart + 1200 },
            { start: footageStart + 1500, end: footageStart + 3000 },
          ],
          moments: [120, 400, 900, 1700, 2500].map((offset, i) => ({
            at: footageStart + offset,
            kind: i % 2 ? "person" : "dish",
            label: i % 2 ? "Person nearby" : "Dish seen",
          })),
        });
        return;
      }
      if (route === "/footage/chunk") {
        const at = Number(url.searchParams.get("at")) || footageStart,
          start = footageStart + Math.floor((at - footageStart) / 30) * 30;
        json(res, 200, {
          url: `http://127.0.0.1:${port}/dev/footage.mp4`,
          start,
          end: start + 30,
          offset: Math.max(0, at - start),
          previous: start > footageStart ? start - 30 : null,
          next: start + 30 < footageStart + 3000 ? start + 30 : null,
          expires: Math.floor(Date.now() / 1000) + 600,
          clock_estimated: true,
        });
        return;
      }
      if (route === "/join" && req.method === "POST") {
        const b = await body(req);
        const ok =
          invites.has(b.token) &&
          typeof b.password === "string" &&
          b.password.length >= 8;
        if (ok) {
          passwords.set("ezzy", b.password);
          invites.delete(b.token);
        }
        json(
          res,
          ok ? 200 : 400,
          ok
            ? { login: "ezzy" }
            : {
                detail:
                  "This house link has expired. Ask Ezzy for a fresh one.",
              },
        );
        return;
      }
      const user = residents.find(
        (r) => req.headers.authorization === `Bearer mock:${r.slug}`,
      );
      if (!user) {
        json(res, 401, { detail: "Please sign in." });
        return;
      }
      if (route === "/me") {
        json(res, 200, { resident: lookup(user.id), house: "Highest House" });
        return;
      }
      const presence = route.match(/^\/dishes\/(\d+)\/prior-presence$/);
      if (presence && req.method === "GET") {
        const dish = dishes.find(({ id }) => id === Number(presence[1]))
          ?? (busy ? busyCleanup().find(({ id }) => id === Number(presence[1])) : undefined);
        if (!dish) {
          json(res, 404, { detail: "This dish is no longer available." });
          return;
        }
        json(res, 200, {
          location: auditMode && dish.id === 101 ? "Kitchen island" : dish.location,
          moments: auditMode && dish.id === 101 ? priorMoments.map(({ start, end, at, seconds, photo }) => ({
            start: footageStart + start, end: footageStart + end, at: footageStart + at, seconds,
            thumbnail_url: `http://127.0.0.1:${port}/dev/photos/${fixtureInfo[photo].photo}`,
          })) : [],
        });
        return;
      }
      if (route === "/learning") {
        if (learningState === "loading")
          await new Promise((resolve) => setTimeout(resolve, 12000));
        if (learningState === "load-error") {
          json(res, 503, { detail: "Fixture unavailable" });
          return;
        }
        json(res, 200, {
          personal_labels: learningAnswers.filter((a) => a.answer !== "unsure")
            .length,
          house_truth: 0,
          last_learned: null,
          runs: [],
          questions:
            learningState === "empty"
              ? []
              : helpCards
                  .filter((q) => !learningAnswers.some((a) => a.qid === q.id))
                  .map((q) =>
                    learningState === "missing"
                      ? {
                          ...q,
                          image_url: `http://127.0.0.1:${port}/dev/photos/missing.jpg`,
                        }
                      : q,
                  ),
        });
        return;
      }
      const helpAnswer = route.match(/^\/learning\/(\d+)\/answer$/);
      if (helpAnswer && req.method === "POST") {
        const b = await body(req);
        if (learningState === "error") {
          json(res, 503, { detail: "Fixture save failed" });
          return;
        }
        if (b.visit_id && !caseDisplays.has(`${user.id}:${b.visit_id}:${helpAnswer[1]}`)) {
          json(res, 409, { detail: "Display the question before answering." });
          return;
        }
        const a = {
          id: learningAnswers.length + 1,
          qid: Number(helpAnswer[1]),
          ...b,
        };
        learningAnswers.push(a);
        json(res, 200, {
          id: a.id,
          state:
            learningState === "conflict"
              ? "conflict"
              : b.answer === "me"
                ? "trusted"
                : "pending",
        });
        return;
      }
      const helpUndo = route.match(/^\/learning\/labels\/(\d+)\/undo$/);
      if (helpUndo) {
        learningAnswers = learningAnswers.filter(
          (a) => a.id !== Number(helpUndo[1]),
        );
        json(res, 200, { ok: true });
        return;
      }
      if (route.endsWith("/feedback")) {
        helpCards.sort(
          (a, b) => Number(b.task === "missed") - Number(a.task === "missed"),
        );
        json(res, 200, { question_id: 3, independent_review: false });
        return;
      }
      if (route === "/week") {
        json(
          res,
          200,
          malformed
            ? { week: "broken" }
            : { ...week(url.searchParams.get("start"), user),
                me: { resident: lookup(user.id), house: "Highest House" } },
        );
        return;
      }
      if (busy && route === "/dishes/120/cleanup-photos/busy-120") {
        res.writeHead(200, { "content-type": "image/jpeg", "cache-control": "no-store" });
        res.end(await readFile(path.join(fixtureRoot, fixtureInfo["104"].photo)));
        return;
      }
      if (auditMode && ["/dishes/101/proof.jpg", "/dishes/101/cleanup-photos/sink-observation", "/dishes/102/sightings.jpg"].includes(route)) {
        res.writeHead(200, { "content-type": "image/jpeg", "cache-control": "no-store" });
        res.end(await readFile(path.join(fixtureRoot, fixtureInfo["101"].photo)));
        return;
      }
      const guess = route.match(/^\/visits\/(visit-\d+)\/guess$/);
      if (guess && req.method === "GET") {
        const visit = visits(dishes, user).find((v) => v.id === guess[1]);
        json(res, visit ? 200 : 404, { guess: visit?.guess ?? null });
        return;
      }
      if (route === "/investigations" && req.method === "POST" && auditMode) {
        const selection = await body(req);
        const [x, y, w, h] = Array.isArray(selection.box) ? selection.box : [];
        if (!Number.isFinite(selection.at) || selection.at < footageStart
          || selection.at >= footageStart + 3000 || selection.box?.length !== 4
          || ![x, y, w, h].every(Number.isFinite) || Math.min(x, y) < 0
          || Math.min(w, h) < 0.005 || x + w > 1.000001 || y + h > 1.000001) {
          json(res, 400, { detail: "Select a box inside a saved recording." });
          return;
        }
        const id = `demo-${investigations.size + 1}`;
        const anchor = { ...selection, kind: "anchor", label: "Selected dish" };
        investigations.set(id, { user: user.id, anchor });
        json(res, 202, { id, status: "running", segments: [anchor] });
        return;
      }
      const investigation = route.match(/^\/investigations\/(demo-\d+)$/);
      if (investigation && auditMode) {
        const job = investigations.get(investigation[1]);
        if (job?.user !== user.id) {
          json(res, 404, { detail: "Search unavailable." });
          return;
        }
        json(res, 200, { status: "complete", segments: [
          { at: Math.max(footageStart, job.anchor.at - 20), label: "Possible sighting · prep table" },
          { at: Math.max(footageStart, job.anchor.at - 10), label: "Possible handoff · sink" },
          job.anchor,
        ], gaps: [{ start: footageStart + 1200, end: footageStart + 1500 }] });
        return;
      }
      const split = route.match(/^\/visits\/(visit-\d+)\/split$/);
      if (split && req.method === "POST" && auditMode) {
        const visit = visits(dishes, user).find((v) => v.id === split[1]);
        const { items } = await body(req);
        if (!visit?.can_split || !Array.isArray(items) || !items.length
            || new Set(items.map((item) => item.dish_id)).size !== items.length
            || items.some((item) => !visit.dish_ids.includes(item.dish_id)
                || !["evidence", "firsthand"].includes(item.basis)
                || (item.resident_id !== null && !lookup(item.resident_id)))) {
          json(res, 400, { detail: "Choose dishes and names for this visit." });
          return;
        }
        for (const item of items) if (item.resident_id !== null) {
          const dish = dishes.find((candidate) => candidate.id === item.dish_id);
          Object.assign(dish, { resident: lookup(item.resident_id), named_by: lookup(user.id), named_at: at, named_basis: item.basis });
        }
        splitVisits.add(visit.dish_ids[0]);
        json(res, 200, visits(dishes, user).find((v) => v.id === split[1]));
        return;
      }
      const dishAction = route.match(/^\/dishes\/(\d+)\/(washed|name|dispute|settle|verdict)$/);
      if (dishAction && req.method === "POST" && auditMode) {
        const dish = dishes.find((d) => d.id === Number(dishAction[1]));
        const b = await body(req);
        if (!dish) {
          json(res, 404, { detail: "Dish unavailable." });
          return;
        }
        const allowed = permissions(dish, user);
        if (dishAction[2] === "washed" && (dish.id === 101 || busy)) {
          stillHere = false;
          washed.add(dish.id);
          washedBy.set(dish.id, user.id);
        } else if (dishAction[2] === "verdict" && b.verdict === "not_dish" && dish.id === 101) {
          dish.verdict = { kind: "not_dish", by: lookup(user.id), at };
          json(res, 200, { verdict: "not_dish" });
          return;
        } else if (dishAction[2] === "verdict" && b.verdict === "cant_tell"
            && !dish.resident && visits(dishes, user).some((v) => v.split && v.dish_ids.includes(dish.id))) {
          skippedItems.add(`${user.id}:${dish.id}`);
        } else if (dishAction[2] === "name" && allowed.can_name && lookup(b.resident_id)) {
          Object.assign(dish, { resident: lookup(b.resident_id), named_by: lookup(user.id), named_at: at, named_basis: b.basis });
        } else if (dishAction[2] === "dispute" && allowed.can_dispute && b.note?.trim()) {
          dish.dispute = { state: "open", by: lookup(user.id), note: b.note, at, settled_by: null };
        } else if (dishAction[2] === "settle" && allowed.can_settle && ["them", "not_them"].includes(b.decision)) {
          Object.assign(dish.dispute, { state: b.decision === "them" ? "upheld" : "overturned", settled_by: lookup(user.id) });
          if (b.decision === "not_them") Object.assign(dish, { resident: null, named_by: null, named_at: null });
        } else {
          json(res, 403, { detail: "This action isn’t available to you." });
          return;
        }
        json(res, 200, permissions(dish, user));
        return;
      }
      const prompt = route.match(/^\/visits\/((?:visit|dish)-\d+)\/learning-prompt$/);
      if (prompt && req.method === "POST") {
        const eligible = auditMode && (visits(dishes, user).some((visit) =>
          visit.id === prompt[1] && visit.verdict?.by.id === user.id)
          || (prompt[1].startsWith("dish-") && skippedItems.has(`${user.id}:${prompt[1].slice(5)}`)));
        const question = eligible && !learningAnswers.some((answer) => answer.visit_id === prompt[1])
          ? { ...helpCards.find((card) => card.task === "same"), id: 20 }
          : null;
        json(res, 200, { visit_id: prompt[1], question });
        return;
      }
      const displayed = route.match(/^\/learning\/(\d+)\/displayed$/);
      if (displayed && req.method === "POST") {
        const b = await body(req);
        caseDisplays.add(`${user.id}:${b.visit_id}:${displayed[1]}`);
        json(res, 200, { ok: true });
        return;
      }
      const match = route.match(
        /^\/visits\/(visit-\d+)\/(name|dispute|settle|verdict)$/,
      );
      if (match && req.method === "POST") {
        const v = visits(dishes, user).find((v) => v.id === match[1]),
          d = dishes.find((d) => d.id === v?.dish_ids[0]),
          b = await body(req);
        if (!d) {
          json(res, 404, { detail: "That dish is no longer here." });
          return;
        }
        const can = permissions(d, user);
        if (
          match[2] === "verdict" &&
          can.can_name &&
          ["not_dish", "clean", "duplicate", "cant_tell"].includes(b.verdict) &&
          (b.verdict !== "duplicate" ||
            (b.of_visit_id !== v.id &&
              visits(dishes, user).some((x) => x.id === b.of_visit_id)))
        ) {
          d.verdict = { kind: b.verdict, by: lookup(user.id), at };
        } else if (
          match[2] === "name" &&
          can.can_name &&
          lookup(b.resident_id)
        ) {
          d.verdict = null;
          d.resident = lookup(b.resident_id);
          d.named_by = lookup(user.id);
          d.named_at = at;
          d.named_basis = b.basis;
        } else if (
          match[2] === "dispute" &&
          can.can_dispute &&
          typeof b.note === "string" &&
          b.note.trim()
        )
          d.dispute = {
            state: "open",
            by: lookup(user.id),
            note: b.note,
            at,
            settled_by: null,
          };
        else if (
          match[2] === "settle" &&
          can.can_settle &&
          ["them", "not_them"].includes(b.decision)
        ) {
          d.dispute = {
            ...d.dispute,
            state: b.decision === "them" ? "upheld" : "overturned",
            settled_by: lookup(user.id),
          };
          if (b.decision === "not_them") Object.assign(d, { resident: null, named_by: null, named_at: null });
        } else {
          json(res, 403, { detail: "This action isn’t available to you." });
          return;
        }
        for (const other of dishes.filter((x) => v.dish_ids.includes(x.id))) {
          other.verdict = d.verdict;
          other.resident = d.resident;
          other.named_by = d.named_by;
          other.named_at = d.named_at;
          other.named_basis = d.named_basis;
          other.dispute = d.dispute;
        }
        confirmed.add(d.id);
        json(
          res,
          200,
          visits(dishes, user).find((x) => x.id === v.id),
        );
        return;
      }
      json(res, 404, { detail: "Not found." });
      return;
    }
    const photo = pathname.match(
      /^\/dev\/photos\/(101|103|104|105|106|110|112|113)-(strip|later|use)\.jpg$/,
    );
    let filename;
    if (photo) filename = path.join(fixtureRoot, `${photo[1]}-${photo[2]}.jpg`);
    else {
      const requested = path.resolve(site, `.${decodeURIComponent(pathname)}`);
      if (
        !(requested === site.slice(0, -1) || requested.startsWith(site)) ||
        pathname.includes("..") ||
        pathname.startsWith("/dev/")
      ) {
        res.writeHead(404);
        res.end();
        return;
      }
      try {
        filename = (await stat(requested)).isFile()
          ? requested
          : path.join(site, "index.html");
      } catch {
        filename = path.join(site, "index.html");
      }
    }
    const types = {
      ".html": "text/html",
      ".js": "text/javascript",
      ".css": "text/css",
      ".svg": "image/svg+xml",
      ".woff2": "font/woff2",
      ".jpg": "image/jpeg",
      ".txt": "text/plain",
      ".json": "application/json",
    };
    res.writeHead(200, {
      "Content-Type":
        types[path.extname(filename)] || "application/octet-stream",
    });
    res.end(await readFile(filename));
  } catch (error) {
    console.error(error.message);
    if (!res.headersSent)
      json(res, 500, { detail: "The local fixture could not be loaded." });
    else res.end();
  }
});
server.listen(port, "127.0.0.1", () =>
  console.log(
    `Lane C mock: http://127.0.0.1:${port}/?mock=1\nCheckout: ${site}\nInvite: /join?mock=1#demo-invite\nPassword: house-demo`,
  ),
);
