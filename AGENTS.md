# Dish Watch: rules for agents

Run `scripts/check.sh` before every commit. CI runs the same file.

This repository is public. Never commit a housemate's name, a kitchen photo, an address or a key.

## Rules

Every rule here is a mistake agents made more than once. If nothing enforces it, you are the only check.

| Rule | Enforced by |
| --- | --- |
| Every commit passes lint, the Python tests, the JavaScript tests and the type check. | `scripts/check.sh`, run by `.github/workflows/check.yml` |
| List footage with `recordings()`, `finished()` or `retained_segments()` from `wash_dishes/recordings.py`. Retention deletes files while you read them. | `footage-files` in `tests/test_repo_rules.py` |
| A proof shown to the house must show someone using that dish. Only `proof_review.review()` may mark one `ready`. | Database triggers in `wash_dishes/proofs.py` refuse it |
| Blame the last person who made the dish dirty, never someone who only moved it or stood near it. | `tests/test_proof_review.py`, for the cases seen so far |
| A job that runs every few seconds or minutes must not get slower as old dishes pile up. Add each new one to `JOBS` in `tests/test_hot_paths.py`. | `tests/test_hot_paths.py`, for the jobs listed there |
| Models, training and footage replays don't run on Ezzy's Mac. Call `vision.refuse_on_mac()` before any new model load. | `tests/test_heavy_jobs.py`, for the loads listed there |
| Find the answer in the saved footage before asking Ezzy when a photo was taken, who used a dish, or what something is. | Nothing |
| Don't add limits, privacy features or restrictions nobody asked for. | Nothing |

To break a rule in `tests/test_repo_rules.py`, put this on the offending line. A person approves it, and it stops working after its date:

    rule-ok(<rule>) <reason>; until YYYY-MM-DD; approved by <person>

## When Ezzy corrects you

1. Fix the mistake.
2. If the rule is not in the table, add it.
3. If it was already there with nothing enforcing it, make the mistake impossible in the same change. Try in this order: remove the second way to do it, a type, a check that names what to use instead, a test. Prove the check fails on the real mistake.
4. Drop a rule once its mistake can't happen.
