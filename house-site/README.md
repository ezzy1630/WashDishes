# Highest House website

A standalone, phone-first static site. Vanilla ES modules and CSS; no framework, install, build, server function, or runtime CDN. The Jetson remains the source of league decisions, resident IDs, visit grouping, guesses, permissions, and signed media. The website never assigns duty locally.

## Connect the house

Fill the three marked public values in `config.js`. Use a **Supabase publishable key** (`sb_publishable_…`), never a secret or service-role key. Then run `node house-site/dev/prepare.mjs` from the repository root. This local preflight validates the config and copies its two HTTPS origins into the Vercel CSP, so configuration is entered in one place. It changes no remote resources.

When the lead is authorized to deploy, the Vercel project root is `house-site`, with no build command. `vercel.json` rewrites `/join`, `/name`, `/mine`, `/past`, `/help`, `/league`, `/person`, `/dish` and `/footage` to the SPA and applies restrictive CSP, no-referrer, frame denial, MIME protection, and disabled camera/microphone/location/payment access. The versioned Supabase bundle can be cached immutably; the public config and app documents are not stored. `dev/` is excluded by `.vercelignore`. No infrastructure has been created or deployed by this lane.

Icons cache for one day. Unversioned JS, CSS and the mark revalidate before reuse;
HTML and public config remain `no-store`. The initial account read warms sign-in
verification before the week loads. Snapshot previews request `w=640`; the Jetson keeps a bounded RAM cache,
and photo zoom uses the original signed URL. Filmstrips keep their full resolution.
Private API data and signed photos remain `private, no-store`.

The API must allow the website's exact origin through CORS, including `Authorization` and `Content-Type` headers and OPTIONS preflights. Images must be signed absolute HTTPS URLs on `HOUSE_API_ORIGIN` or `SUPABASE_URL`, matching the two CSP image origins. Photos load without a bearer header; API requests carry the fresh Supabase access token. Sign-in accepts a typed name (case-insensitive ASCII slugging matching the server) and remembers the last successful name on this device. Auth maps the slug to `<slug>@highest-house.ezzyrappeport.com`; the UI never displays an email address. Join and reset both use `/join#<token>` and `POST /house/api/join`, followed by password sign-in. The fragment is cleared after successful redemption. Sign-out clears this browser's session.

## Visit contract

Shared group-chat onboarding uses `/join#house-<token>`. The operator creates a
30-day invite with `POST /api/league/house-invite {}`; creating another revokes
the previous shared invite. The page loads names through token-protected
`POST /house/api/join-options {token}`, then creates the selected unregistered
housemate's account through `POST /house/api/join-house {token,resident_id,password}`.
Already registered names remain disabled and use the sign-in link. Shared invites
cannot reset passwords; individual first-time/reset links retain their existing
flow. Only share the complete private link in the household group chat.

`GET /house/api/week` must include both `dishes` and the lead's new `visits` array. Naming, disputes, and settlements operate exclusively on `/house/api/visits/{id}/{name|dispute|settle}`. A visit contains `dish_ids`, `title`, `area`, `at`, `points`, signed media, attribution, `guess`, dispute, and permission flags. `guess.basis` is a plain string. Each visit also includes nullable `verdict: {kind, by: {id, name}, at}`, and the week includes `unreviewed_count`. A guess is visually highlighted, with an explicit tap to confirm; it has no attribution effect before that tap. Every name stays in the alphabetical monogram grid on the naming page; a reviewed suggestion takes its place, with Someone else opening the grid. Names come from the week's full ten-resident standings and stay alphabetic. The server must include zero-point housemates there because the public login-name endpoint has been removed.

The home row reports how many dishes need a name; hard-to-see ones stay behind a reveal on the naming page. Visits carry server-computed `evidence` and `reason`, ordered strong → fair → weak, then newest first. Unnamed visits simply do not count; closed weak unnamed visits are no longer pending. The naming flow advances one **visit** at a time. Each visit has the primary person question and four secondary answers: “Can’t Tell,” and under Something’s Off, “Not a Dish,” “It’s Clean” and “Same as Another.” They POST to `/house/api/visits/{id}/verdict` using `not_dish`, `clean`, `duplicate` (plus `of_visit_id`), or `cant_tell`. The duplicate picker shows the other visits’ photos, titles, places, times, and known names. “Can’t tell” records a skip and leaves the visit unnamed. Excluded verdicts appear in review history with their kind and reviewer; signed media remains unavailable for excluded visits. A dish only counts once someone names it. All actions respect server `can_*` flags and refetch the week afterward. Point and lead meters explain thresholds, while the API's `pick` and `on_duty` remain authoritative. Past-week selection refetches the selected week; leaving Past weeks restores the current week.

Only a last-loaded snapshot in memory is kept during an outage. No household results or photos are saved to browser storage. The site refreshes signed URLs on window focus, visibility restoration, and every 60 seconds while visible. Typing a dispute note and enlarging a photo survive background refresh. Auth session storage is managed by Supabase. Unknown and unavailable evidence remains explicit.

## Local development and verification

Use Node 22+ and installed Chrome. All tooling, screenshots, and browser scratch stay under `/Volumes/Neural`. From the repo root, for the supplied lane scratch path:

```sh
mkdir -p /Volumes/Neural/dishwatch-scratch/houseleague/laneC/tooling
cp house-site/dev/package.json house-site/dev/package-lock.json /Volumes/Neural/dishwatch-scratch/houseleague/laneC/tooling/
npm ci --prefix /Volumes/Neural/dishwatch-scratch/houseleague/laneC/tooling
node house-site/dev/mock.mjs
```

Open `http://127.0.0.1:4317/?mock=1`. Type any of the ten names; the initial password is `house-demo`. Join: `/join?mock=1#demo-invite`; reset: `/join?mock=1#demo-reset`. Links are single-use until reset. Mock sign-in is enabled only on loopback plus `?mock=1`; the mock endpoints and fixture server do not deploy. The mock creates synthetic JPEG frames and passes them through the production
`wash_dishes/filmstrip.py` renderer. No private captures are read. It includes
multi-frame and arrival-not-recorded source windows, rendered as chronological
1080px evidence images, plus later photos;
each source frame is labeled synthetic. `dev/fixtures.py` writes only to scratch.
It uses the project's Python environment (override with `PYTHON`).

With the mock running in another process:

```sh
node house-site/dev/check.mjs
node house-site/dev/verify.mjs
node house-site/dev/verify-audit.mjs
node house-site/dev/verify-auth.mjs
```

`DISHWATCH_SCRATCH` overrides the external tooling/output directory; `MOCK_ORIGIN` and the mock server's `PORT` override its loopback address. The verification scripts default to macOS Chrome. Set `CHROME_EXECUTABLE` to use an installed Chromium build on a training host, and `PYTHON` to its project Python executable. They check strict JavaScript types against official Supabase declarations; every screen plus your own dish, reported, unnamed and disputed dishes, a housemate this week and a past week, no-pick, offline, duplicate picker, reviewed visits, Undo, full-size filmstrip zoom, and pick/override/disabled duty states at 390×844 and 1280×800 in light/dark; axe WCAG A/AA checks, document width, descendant card bounds and text glyph bounds, 44px controls, and end-to-end flows including all four verdicts, cancelled and refused saves, and a real two-finger pinch gesture on an emulated phone. The audit check uses a synthetic recording to verify that both touch selection and coordinate entry submit the paused frame, along with the new evidence, split visit, cleanup, and feedback controls. The separate Auth check drives the actual vendored client through password sign-in, bearer API access, persisted-session refresh, and sign-out with intercepted Auth HTTP responses.

Screenshots: `/Volumes/Neural/dishwatch-scratch/houseleague/laneC/screenshots/<screen>-<size>-<theme>.png`, where screens are `sign-in`, `join`, `this-week`, `name-visits`, `naming-undo`, `my-dishes`, `past-weeks`, `no-pick`, `offline`, `duplicate-picker`, `reviewed-visits`, `arrival-not-recorded`, `filmstrip-zoom`, `duty-pick`, `duty-override`, `duty-disabled`; sizes are `390x844`, `1280x800`; themes are `light`, `dark`. `verification.json` and `auth-verification.json` in the scratch directory record results and Chrome version. Private screenshots remain outside Git and deployment.

Mock controls: local `POST /dev/control` accepts `reset`, `offline`, `empty`, `missingPhotos`, `malformed`, `delay`, `busy`, and `dutyMode` (`pick`, `carry`, `override`, `disabled`), supporting failure and state checks. `busy` fills Dishes with a realistic week: sign in as `wren` to be the housemate with a pan out. Nothing from this endpoint exists in production.

## Design

The housemate site deliberately looks and behaves like an iOS 26 app rather than
the graphite operator dashboard (see the House site section of `../DESIGN.md`):
system fonts, inset grouped lists, light and dark following the device, a floating
glass tab bar (Dishes, League, Camera) that becomes a sidebar at 900px and up,
round glass bar buttons (back, and Me as a monogram), and inset sheets. Dishes opens
on the dishes with your name, each with what it costs you now and later, I Washed It
and That Wasn't Me. Then everything else left out, overdue first, disputes and dishes
waiting for an answer, your week, and what was cleared. The count on the Dishes tab
is yours: your dishes out plus disputes you can settle. A row pushes to that dish's
page, which is the one place to act on it: its proof photos (a 2 Photos / 4 Photos
segmented control when both exist), the dispute if there is one, I Washed It, That
Wasn't Me or Send to House Chat (the JPEG and a link to the dish go to the share
sheet, or the JPEG downloads), the points by time, who used it, clips and earlier
activity. Every named dish of any week opens the same page. Pressing and holding a
row lifts its photo over a blurred screen with the same actions. League shows who's
on kitchen duty, the standings and the rules in a footer; each housemate opens a
page of their points and dishes for that week; Camera holds recorded footage. Me is the header monogram
on phones and a sidebar entry on wide screens. Plain HTML and CSS were kept on
purpose: Ionic and Framework7 were tried under the site's CSP and both inject inline
styles it refuses. `style.css` holds the tokens and components; `screens.css` and
`camera.css` hold the screens with their own layout. Duplicate choices start with the 20
nearest originals; Show more keeps every other original reachable. A failed
dispute keeps its note and an error in the sheet until retry succeeds or the
housemate dismisses it. Past Weeks is pushed from its row on League; Help the Camera is pushed from
Me; naming and each dish are pushed from Dishes, and a housemate from League. Each has a back button. Pushes, pops and answering a dish slide via
the View Transitions API where supported and are instant with reduced motion.
The bars and shell stay mounted between pages; a background read only redraws
when the week's content changed (photo link rotation alone doesn't count, but
photos are re-signed at least every 15 minutes). Each tab keeps its scroll
position. `manifest.webmanifest` and the Apple meta tags let housemates add the
site to their Home Screen and open it full screen.

Copy is written for someone who has never heard of the system: “dishes need a
name”, “Can’t tell”, “Something’s off”, “Watch the video”. The pick sentence is
worded on the site from the API's structured `pick` numbers and state; the API
still makes the decision. Lowercase account names display capitalized at the
contract boundary.

Reads retry twice over about two seconds on a network failure, 429 or 5xx before
showing “Can’t reach the kitchen”; writes are never retried automatically. A
4xx refusal such as an unlinked account shows its own reason with Sign out.

## Frontend modules

`js/app.js` owns navigation, session lifecycle, refresh, mutation handling, and the shell. Per-screen renderers live in `js/pages/{now,dish,person,week,name,mine,past,auth}.js`; shared standings, dish rows, proof photos, dish actions, the press-and-hold preview, and duty/date copy live beside them. `js/dishes.js` answers what state a dish is in, whose it is, what is waiting on you, and what washing it now costs. Screens receive a typed context from the controller and never import it, keeping module dependencies one-way. `ui.js` and `api.js` remain the shared DOM/media and HTTP boundaries.

Weekly pick headings use the API’s `pick.state` and selected name. Details display
its name-free `pick.reason` verbatim. Meters use `pick.points` and `pick.lead`;
the remaining points come from `max(pick.needed_points, pick.needed_lead)`.
The site validates the structured contract at its API boundary and never rebuilds
the decision from standings or strips a person's name from prose. Week ranges
and chips display Sunday as the inclusive last day, using the API’s exclusive end boundary.

The displayed week close time is formatted directly from the API’s `closes_at`. The mock closes Monday at noon; verification also supplies Tuesday at 3:30 PM to reject a hard-coded or browser-computed close time.

## Housemate UX

Dishes leads with what the signed-in housemate has to deal with. The points ladder
on a dish mirrors `wash_dishes/league.py`: nothing by the due time, half until six
hours after it was left out or 6 AM if sooner, then full. It only explains; the
server's points are the ones that count. Duty comes from `pick` and `on_duty`
directly and is never computed from rank. A disputed dish says its points are paused
and offers It Was / Not to whoever the server permits to settle it.

Naming advances immediately. Each name or verdict has a five-second **Undo**
receipt before its POST is sent. Undo cancels that unsent answer; it does not
reverse a saved name or bypass dispute permissions. Pending writes are serialized,
flush on app navigation, sign-out and page hide, and use fetch keepalive. A rejected
save restores the visit and shows a persistent error. The server remains the
source of scores; pending answers do not appear as saved points. Abrupt process
termination can lose unsent answers; no household evidence is stored locally.


### Learning integration verification

`DISHWATCH_OUTPUT` selects a separate evidence directory for the mock fixtures,
screenshots and verification JSON while `DISHWATCH_SCRATCH` still selects installed
tooling. Browser profiles use `<output>/tmp`; set `XDG_CACHE_HOME` alongside it.
The matrix includes week views as the on-duty resident and another resident,
all five Help task types (presence, kind, missed box, same dish and identity),
box drawing and keyboard coordinates, answers and Undo, empty, unavailable-photo,
load-error/retry and save-error states, plus the naming correction link.
Operator Learning covers populated history, accuracy, disagreements and resolution,
empty history and error/retry. All captures run at 390×844 and 1280×800 in light
and dark preferences, checking axe, document/card/text bounds and 44px controls.
The real HTTPS E2E additionally captures authenticated Send and Learning at those
sizes/preferences; the operator app intentionally retains its graphite theme.
