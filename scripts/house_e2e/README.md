# House league browser proof

From this checkout:

```sh
/Volumes/Neural/WashDishes/.venv/bin/python scripts/house_e2e/run.py
```

Exit **0** means the full journey passed; **1** means a failure; **2** means the
foundation passed but product lanes are missing. `--foundation` explicitly runs
only infrastructure checks. A missing product journey never reports as green.

## Isolation and dependencies

Every run has a new private directory under
`/Volumes/Neural/dishwatch-scratch/houseleague/laneE/`. It contains generated
JPEGs, databases, credentials, CA/certificate, profiles, screenshots and logs.
Nothing is copied from live storage or cameras. All owned servers and Chrome
stop on success or failure; a driver timeout terminates its process group.

The site, fake Auth and both app listeners use **HTTPS** with a throwaway CA and a loopback-only leaf
certificate. Python clients and the app child trust the CA through a per-run
SSL context / `SSL_CERT_FILE`; Node uses `NODE_EXTRA_CA_CERTS`. The dedicated
Chrome process accepts only the generated certificate's SPKI pin, with a fresh
scratch profile. No system/browser trust store or production origin validation
is changed. A client without the CA must reject the certificate.

The synthetic journey runs with app workers, inference and recording disabled.
The app child blocks external DNS and connections. Chrome aborts external page
requests and fails the run if any are attempted. All services run on loopback.

No package install or browser download is needed on this machine. The runner
uses the site's **real vendored supabase-js 2.118.0** for both the probe and
product site, existing `playwright-core` under
`/Volumes/Neural/NexaRad/node_modules/.pnpm`, installed Google Chrome over CDP,
and the specified Python environment (`httpx`, `PyJWT`, `cryptography`, app
dependencies). Overrides: `HOUSE_E2E_PLAYWRIGHT` (package directory),
`HOUSE_E2E_CHROME` (executable), `HOUSE_E2E_SUPABASE_JS` (browser ES module).
Set `HOUSE_E2E_SCRATCH` to keep a run's data and browser profiles in another scratch directory. On Linux, use a short private directory such as one created by `mktemp -d /tmp/dw-XXXXXX` so Chrome can bind its profile socket. Recorded playback requires a browser with H.264 support.

The app serves both private and tunnel sockets in one process. Browser house reads
and signed media use the tunnel port; operator setup uses the private port.
The journey checks that the tunnel refuses private routes even with an operator
cookie and no CF header. The production cloudflared upstream must point to
`http://127.0.0.1:8788` (see `docs/house-api.md`).

## Worker output to phone

On the approved replay machine, run the phone journey against a completed private
worker replay. Give it the data directory containing `history.db`, `proofs/` and
`buffer/`, and the log from the worker that processed those files.

```sh
HOUSE_E2E_SCRATCH=/tmp/dw-phone \
HOUSE_E2E_CHROME=/usr/bin/google-chrome \
HOUSE_E2E_PLAYWRIGHT="$HOME/phone/node_modules/playwright-core" \
python scripts/house_e2e/run.py --worker-replay /path/to/replay/data \
  --worker-log /path/to/worker.log
```

`--proof-id` selects a particular obligation when the replay has several. The
runner copies the database and media into a private run, preserving the recording
times. It fails before opening Chrome when there is no retained, unnamed proof
with a passed worker review and all four source frames. It records the worker
status, timestamps and original frame hashes in `worker-output.json`. The
disposable copy gets a test resident so the browser can use the real sign-in,
Home and Dishes. The browser compares authenticated frame bytes with the source,
downloads each JPEG, and plays the recording at the worker's use timestamp.
It checks that points and attribution were unchanged. Native sharing is
reported when the browser exposes it. The journey sends no messages.

Use `--expect-withheld --proof-id ID` with `--worker-replay` to check a specific
unnamed dish whose worker decision is terminal. This journey checks the original
decision and any retained photos, signs in to the resident site, opens the dish’s
week, and verifies that both share images stay unavailable and points stay fixed.
It records a separate withheld-case result. The default journey still requires
a genuine ready case and a playable use recording.

## What the command proves

`seed.py` uses the real store/media APIs and `league.override` to seed ten
specified residents and Ezzy on current duty. Three current-week visits contain
pan + plate + bowl (**4**), cup (**1**), pot (**2**). A fourth belongs to a closed
week two Mondays ago. Only synthetic, visibly labeled JPEGs are generated.
The seed uses a one-minute deadline and the real matching-late-photo label.
Arrival evidence uses the production `wash_dishes.filmstrip.render` with six synthetic frames in its two-column grid. The cup visit explicitly has an unrecorded arrival. Evidence uses `filmstrip` / `arrival` and real capture metadata
`{visit_id,obligation_ids,frames,window:{arrival_recorded}}`. Theo is the first visit's camera guess.
Data and JPEGs are read back through authenticated HTTP before Chrome starts.
Times follow the current house week in America/Los_Angeles; the first five
minutes of Monday are refused because a current-week overdue fixture cannot
yet exist. These fixtures represent distinct dishes with observed timing;
duplicate-alias and already-present/untimed rule changes belong to the parallel
integrator and are not simulated by changing eligibility in this harness.

Before naming, the journey marks a visit not a dish through the real UI, checks
exclusion from all three residents' queues/standings and attributed review history,
then uses operator undo to restore it. A subsequent resident verdict on that named
visit must return 409.

The in-memory fake Auth implements ES256/JWKS, password/refresh grants, admin
create/password update, user lookup, settings and logout. Admin calls require a
fresh per-run API key. It is a protocol fixture, not a production GoTrue server.

The full journey uses independent **390×844** Chrome contexts for Wren, Theo
and Milo, the real site and API contracts in `docs/house-api.md`:

1. Operator cookie + CSRF creates actual join links; each actor sets a password
   through `/join#token` and lands signed in using real supabase-js.
2. Wren confirms Theo through the camera button, privately skips the fair pot,
   then reveals weak evidence and names the cup as himself. The pot stays available
   to Milo; the skip creates no label.
   Atomic visit membership, owner/namer audit, **4:1** points and Theo's pick
   are checked through API reads and rendered standings.
3. Theo disputes (**0:1**, no pick); the namer and disputer cannot settle.
   Milo settles “them” (**4:1**) and then a second dispute “not them”
   (**0:1**, back to unnamed). Ezzy remains on duty.
4. Milo names the pot as Wren: **4:3**, insufficient lead, no pick. Closed historical
   week selection renders “Closed” and refuses naming with HTTP 409.
5. Valid auth succeeds; expired/forged/wrong-audience/wrong-issuer/missing JWTs
   fail with 401. A different housemate cannot dispute (403).
6. Signed media works, refuses another evidence id, expires, then works again
   when the isolated server clock is restored. Cache headers are checked.
   A tunnel header refuses the operator dashboard (403) while allowing the
   authenticated house API. Theo signs out and signs back in using the remembered login name and password.

Media expiry advances only the isolated app child's wall clock past the URL's
actual signed `exp`; no verifier, secret, signature or expiry policy is replaced.
Monotonic timeouts remain untouched. Foundation tests clock advance/restore.

## Evidence and maintenance

- `report.json`: result, executed/pending coverage, checkout HEAD and hashes of
  harness sources.
- `journey-checks.json`: actual HTTP statuses, exact score/pick snapshots and
  returned atomic naming/settlement records. No JWT/password request bodies.
- `*-steps.json`: step-to-screenshot index. Each step has a 390×844 viewport
  capture and a full-page capture; failed steps capture all actor pages.
- `*-network.json`: blocked external requests and browser page errors (both
  must be empty); `app.log`, browser and Chrome logs provide failure details.
- `latest-run.txt`: path to the latest run. Keep all evidence in scratch.

The local static server substitutes an ES module at `/config.js` with the real
site's `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`, `HOUSE_API_ORIGIN` exports;
the product source and SDK are unchanged. Optional `--config-path`,
`--site-config` (substitutes `AUTH_URL`, `API_URL`, `ANON_KEY`) and
`--ui-contract` (accessible-label regex overrides) support deliberate contract
changes. API paths and `data-dish-id` selectors match the merged product.
`unnamed_count` counts dishes; `unreviewed_count` counts visits.

Focused product regression command (scratch-only output):

```sh
PYTHONDONTWRITEBYTECODE=1 TMPDIR=/Volumes/Neural/dishwatch-scratch/houseleague/laneE \
  /Volumes/Neural/WashDishes/.venv/bin/python -B -m pytest -q -p no:cacheprovider \
  --basetemp=/Volumes/Neural/dishwatch-scratch/houseleague/laneE/pytest-merged \
  tests/test_house_api.py tests/test_league.py tests/test_filmstrip.py tests/test_left_out.py
```

## Recorded kitchen to phone

Use footage approved for local evaluation. Keep the recordings, date indexes, labels
and generated reports under a private scratch directory. The recorded run uses the same
loopback Auth, site and browser setup as the synthetic journey.

```sh
python -B scripts/house_e2e/run.py --recorded /path/to/private/acceptance.json
```

The plan specifies a local model directory as `models`, `fps`, `deadline_minutes`
and `windows`. Each window specifies `id`, `position`, `start`, `end`, `index`,
`footage`, `areas` and an optional calibrated `reference`. The tab-separated index
has `segment`, `start_pt` and `end_pt` columns. Times include an offset or use Pacific
time. Omitted references use the first recorded frame to anchor the supplied area map.

The browser plan also requires two independently reviewed `cases` with distinct
normalized `box` coordinates and a `from` through `to` range for when the workers
would log the dish. Each case includes the `sources` paths and a brief `review`.
The `name` action requires the expected `points` and either `visible_use` with
the reviewed `use_at` time or documented `firsthand` evidence. The `skip` action
requires a `basis` of `occlusion`, `move_only` or `recording_gap`.
The fixture maps the case's verified user to the test account Theo.

Replay delivers decoded frames to the camera's inventory and journal workers in
capture order. The normal deadline, arrival, story and clip workers produce evidence
in an empty store. For the phone run, a single whole-second offset moves each recording
timestamp and segment file time into the current house week. The source video and
intervals stay intact. Use a one-minute deadline for a short acceptance sequence and keep the
house deadline when measuring production behavior. The replay report records both
settings and any gaps in the indexed footage.

The phone opens the worker-generated cases from the real API. For visible use it
opens the retained video at the reviewed moment. It names the positive case, privately
skips the ambiguous case, and checks the API and rendered standings. A missing or
ambiguous worker match, missing media, or unavailable action fails the run. The
screenshots let a reviewer inspect what the browser actually showed.

To measure automatic proof on the same recordings, run
`python -B scripts/house_e2e/recorded.py replay-plan.json private-proof-run --auto-proof-model /path/to/qwen3.5-2b`.
The plan's detector model directory should include the adopted `proof-review-head.json`.
This command starts with an empty database, traces arrivals as the recording clock
advances, then releases the detector before checking use. It writes each dish's outcome
to `auto-proof.json`. A ready entry links the saved Before, both use photos and the
late photo. The replay takes its evidence from the workers and ignores the phone
fixture's human-selected cases.

For a single case in a frozen replay, run:

```sh
python scripts/proof_eval.py motion --replay /private/replay --id 1 \
  --model-dir /models/sam2.1-hiera-tiny --use-model /models/qwen3.5-2b \
  --out /private/results/trace-1
```

Choose a new output directory outside the replay. Omit `--use-model` to inspect
only the tracking outlines. The packet identifies the photo used to seed the
trace. A saved encounter can be earlier than the original unattended photo. Open `motion.jpg` for a contact sheet and
`use-scores.json` for the scored inputs. Recording times use each source frame’s
presentation timestamp. Adjacent files can have different recorder-clock lag.
The trace records every file crossing and stops at a missing segment or lost
object.

## Occupied-footage evaluation

```sh
python -B scripts/house_e2e/occupied_eval.py sample sampling.json cohort.json
python -B scripts/house_e2e/occupied_eval.py sheets cohort.json private-sheets
python -B scripts/house_e2e/recorded.py replay-plan.json private-replay
python -B scripts/house_e2e/occupied_eval.py score cohort.json truth.json private-replay/replay.json review.json scores.json
```

- Sampling takes a `seed`, `seconds` and `strata` list. Each stratum uses the same
  recording inputs as a window, plus `date`, `split` (`development` or `holdout`),
  and `activity` and `covered` TSV files with `start` and `end` columns. Select
  occupied intervals before reading dish predictions. A date and camera position each
  stay in one split. The cohort records the draw and eligible interval counts.
- The review sheets identify the source segment and capture time per frame. Review
  all sampled frames and return to source video around handling, occlusion or gaps.
  In `truth.json`, record a `coverage` receipt per window and an `events` list.
  Each event has `id`, `window`, `at`, `label`, `source` and `review`. Labels are
  `dirty_left`, `use`, `handoff` (including a move by another person), `clean`,
  `ambiguous`, `cleanup` and `camera_gap`. For dirty dishes record their `origin`
  (`new` or `already_out`), `attribution` (`known` or `unprovable`), a private
  `person` label if known and `visible_after_deadline` (true, false or unknown).
- Use the cohort's `windows` for an isolated replay at their original times. Review
  proposed exact-object links against the worker-produced images and source video. In
  `review.json` put those links under `links` with `event`, `obligation` and
  `exact_object_review`. Mark `deposit_observed` when the worker evidence shows
  the actual deposit. Mark the basis of a displayed name as `name_evidence`
  (`exact_use`, `move_only` or `ambiguous`) and map its resident ID to the private
  person label in `resident_labels`. The scorer also accepts predictions exported
  from a service snapshot if they include the same windows, `obligations`, eligible
  `review_ids` and `review_names` keyed by obligation ID.
- Read the counts and rates by day, camera position and split. The score reports
  misses separately from reviewed dishes where a name was withheld. Its name rates
  need hypotheses from an enrolled or historical system. An empty local roster can
  establish that a replay started unnamed. Unlinked proposals still need review
  before anyone calls them false positives.

For a visible-use case, an optional normalized `use_box` selects the item at its reviewed `use_at` time. The recorded phone run then submits that selection to the investigation worker, checks the returned timestamp and box, and waits for search coverage to render before returning to the case.

To check two cleanup sightings from an empty-start, original-time recording replay,
add `--expect-sightings --proof-id ID` to `--worker-replay DATA`. The browser opens
the cleanup card at the replay's final camera time and saves the two-photo JPEG.
It opens both recordings at their original capture times and returns to the
cleanup card. The runner verifies capture hashes, sign-in, and unchanged standings.
The default worker run still requires a passed use review.

### Scout active use before placement

Run `python -m scripts.scout_use --help` to scan a retained replay with the six-crop FP32 ONNX feature encoder and three-frame NPZ use head. Pass an explicit time window with a UTC offset and a new private output directory. The scout reads the existing detection journal and original recorder files. It can look for a person using cookware anywhere in the image before the dish reaches its eventual resting spot.

The output includes all scored person–object boxes, source segments, three offsets per burst, and the retained original pictures for high-scoring proposals. Review those pictures before adding labels. Standing near a plate, handling other cookware, and clearing a dish can all score highly. Scout output does not award points or establish a connection to a later sighting.

On a withheld case, the runner also checks any retained sink-move receipt tied
to the case or its visit. It opens the marker in Footage, decodes the original
recording, compares the displayed outline with the last observed position, and
seeks past the last tracked frame to verify the outline disappears.
