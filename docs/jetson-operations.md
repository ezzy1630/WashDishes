# Dish Watch on the Jetson

The Jetson runs three user services. `dish-watch.service` serves the operator
dashboard and resident API. `dish-watch-recorder.service` owns the camera
connection and writes recordings. `dish-watch-analysis.service` follows the
recorder's local stream and runs detection and evidence jobs.

## Install and check

Run `scripts/install-jetson-service.sh` on the prepared Jetson checkout to
reconcile the three services and all timers. It keeps the recorder running
during later installs. During the first migration from a combined service,
it releases the camera connection before starting the recorder. The API
binds the private dashboard on 8787 and the household tunnel on 8788.

`WASHDISHES_DATA_DIR` is the parent directory for the `live` and `demo` stores.
Every service and timer uses this same parent. The default live database
is `~/.local/share/washdishes/live/history.db`. A historical learning timer
used the live directory as its parent and created `live/live/history.db`.
Keep that stray file as a separate record of the old skipped jobs. The
installer uses the original household database, and each scheduled service
explicitly checks that it resolved the expected existing database before
opening it.

Check the services with `systemctl --user status dish-watch dish-watch-recorder
dish-watch-analysis`. List upcoming work with `systemctl --user list-timers
'dish-watch-*'`. Linux user lingering starts the services when nobody has
signed in. See the unit-specific journal for startup errors.

## Scheduled jobs

| Job | Pacific time | Default | Work |
| --- | --- | --- | --- |
| Person matching | Daily at 4:30 AM | Enabled | Fits cues using human-confirmed visits |
| Resident feedback | Daily at 4:45 AM | Enabled | Checks kitchen activity and trains from independent, held-out answers when there is enough evidence |
| Held proof review | Five minutes past each hour | Enabled | Checks held proofs against retained footage. Analysis pauses only when a review needs to load an exclusive model. Earlier handling, sink transfers and withheld cases are checked only from 2 to 6 AM, because they pause analysis for longer. |
| Legacy dish check trainer | Daily at 4:45 AM | Disabled | Resident feedback owns the scheduled dish check fit |
| Weekly detector retrain | Sunday at 2 AM | Disabled | Can be enabled with approved truth and footage pairs passed to the installer |

Reinstalling keeps a weekly schedule configured with evaluation windows.
Run the installer with `--disable-improve` to turn that timer off.

Setup → Learning displays the last outcome and skip reason for each job.
The policy and receipts are private JSON under `live/scheduled-jobs/`.
The nightly learning receipt links to the run and its independently checked
answers in the main history database. The weekly job also checks that the
clock is in the Sunday 1–6 AM maintenance window.

To pause detection alone, use `systemctl --user stop dish-watch-analysis`.
Use `systemctl --user start dish-watch-analysis` to resume it. The proof
review and optional weekly retraining jobs acquire the analysis model
lease and restart an analysis service they stopped, including when the
job fails or is terminated by systemd. To leave analysis paused during a
maintenance run, stop the maintenance service first, then stop analysis.

The recorder and API run during maintenance. Residents can read the week,
play retained recordings, and submit decisions and disputes. Operator
camera snapshots, live video, camera pause or resume, and manual review
stay available. The analysis overlay, capture of a frozen analyzed frame,
saving monitored areas and confirming the view require an active analysis
worker. Operator footage searches can queue until analysis resumes.

## Record the version and rehearse restore

The installer writes `live/installation-manifest.json` with the checkout
revision and working source hash, SHA-256 hashes of runtime models and
calibration files, stored zones, database schema, timer policy, systemd
unit hashes and the site asset hashes. Supply the verified Vercel revision
or deployment ID with `WASHDISHES_FRONTEND_REVISION` when installing, or
refresh the manifest after changing deployed code, assets, models or zones:

```sh
.venv/bin/python -m wash_dishes installation-manifest \
  --units "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user" \
  --frontend-revision "$DEPLOYED_SITE_REVISION"
```

The recorded frontend revision is an operator observation. The bundled
asset hashes describe the checkout used to generate the manifest. Verify
the served site against those hashes before identifying it as equivalent.
A performance-sensitive refresh can run when the kitchen is quiet because
hashing reads the full model weights.

Use a consistent, private backup that contains the `live` data directory,
a fresh manifest, retained media, and `vlm/qwen3.5-2b` if present. Capture
SQLite databases with the SQLite backup API or a quiesced disk snapshot.
Keep data, files and calibration from the same snapshot. Keep the installed
timer definitions and any override files with the backup. If the configured
detector lives outside `live/`, copy it into the backup under
`live/models/backup-configured-detector` with its original file extension.

Restore to a new isolated directory on private storage:

```sh
.venv/bin/python -m wash_dishes restore-copy "$BACKUP_BASE" "$REHEARSAL_BASE"
```

The command checks source, model and calibration hashes and the database schema before
restoring. It makes a private database copy and starts with camera settings,
notifications and authentication secrets removed. Use synthetic authentication
and loopback listeners for the rehearsal. Confirm a closed week and play a
retained clip with a resident session. Render the same unit set against the new
base to confirm timer ownership and disabled jobs without registering those
units with a live systemd manager:

```sh
.venv/bin/python -m wash_dishes.jetson_units "$PWD" "$REHEARSAL_BASE" "$REHEARSAL_UNITS"
```

The proof-review service adds `<data base>/vlm/site` to its Python module search path. This is where the Jetson keeps the Transformers installation for Qwen. On a replacement machine, install that runtime for its Python and hardware, or supply Transformers in the service virtual environment. The model weights live separately under `vlm/qwen3.5-2b`.

The proof tracer re-detects recent detector-journal gaps using original recorder
frames. It writes these observations separately from live detections and uses
them only for proof searches and use review. Missing files or undecodable
intervals leave a gap. The decoder runs at reduced priority with one thread.

### Private review of moving dishes

On a private restore, pass `--motion-model-dir /path/to/sam2.1-hiera-tiny` to
`review-proofs` to inspect recent cases withheld for lack of use evidence. Supply
the local SAM 2 video model and a Transformers runtime with `Sam2VideoModel`.
The existing detector, Qwen model and adopted use head are also required.
The hourly timer automatically uses a locally installed model at
`<data base>/vlm/sam2.1-hiera-tiny`. Without that model it runs ordinary proof review.

The worker traces backwards for up to 30 seconds and scores up to 24 displaced
views with one nearby person. It normally starts at the Left photo. For a late
settling view it can investigate an earlier saved encounter with a matching
local crop. The packet identifies the starting photo and the checked Left time. Its receipt gives the
directory containing the outlined photos, recording segment names, estimated
capture times and use scores. Packets stay in the private proof directory for
the existing seven-day photo retention period. Successful packets are skipped
on retry. The household verdict, name and points come from the usual review.

With the same motion model, the worker also checks up to four unseen departures per run.
The camera records the last sighting, the first missing observation, and the area
boundaries in effect at capture. The worker searches that interval and follows the
object forward from its last matching view. A track ending at the sink saves the
last original JPEG and its recording offset in a private transfer receipt. A gap
or a lost mask ends the track. If the dish was hidden at its original spot,
the worker can follow an object emerging later as a separate possible move.
Residents can open either sighting from Footage while its source clip is kept.
The player outlines the observed object only at recorded positions. Washing
and responsibility need separate observations.

To run only these checks on a restore, use `review-transfers --model-dir /path/to/sam2.1-hiera-tiny`.
Receipts are under `transfer-reviews` in the data directory. Repeating the command
skips processed events and removes packets whose recordings have aged out.

### Earlier handling on a cleanup card

With a SAM 2 directory configured, the proof-review job can also use
`models/encoder6-fp32.onnx` and `models/three-head.npz` to find earlier
handling for a current cleanup card with two camera sightings. The scan checks
up to ten minutes before the first sighting for the spot returning to its
observed appearance. It follows the displaced object and requires three
separated high-scoring observations of a single person. The card can show
two or four photos and open the original recording. These are observations
for residents to inspect. The personal proof reviewer alone decides attribution.

On a private restore, run `review-activity --help` for the same worker and an
optional original replay clock. Windows with insufficient evidence leave the
ordinary pair of sightings available.
