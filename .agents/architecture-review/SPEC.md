# Architecture-review loop — process spec

Terse and agent-facing. The *how to judge* is the **`architecture-review` skill**
(`.agents/skills/architecture-review/`); this file owns only the parts that must survive between
runs, because a review that leaves nothing behind is a one-shot opinion and the skill's whole value
claim is the **delta between two runs**.

## Artifacts

| path | what | tracked |
| --- | --- | --- |
| `runs/YYYY-MM-DD-<scope>.md` | one run's report, verbatim from the reviewer | yes — the delta is diffing two of these |
| `census.json` | the durable claim inventory: what each module asserts, and whether anything enforces it | yes — ratcheted |
| `scripts/due.sh` | contribution-time cadence | yes |
| `scripts/smoke.sh` | artifact checks | yes |

Scratch during a run goes to `vibe/` as usual. Nothing in `vibe/` survives — that is the whole reason
this directory exists. A census written there is a census the next run cannot extend.

## The loop

    census.json ──sampled claims──> isolated reviewer ──"could not verify"──> census.json
                                        │
                                        └── runs/<date>-<scope>.md

1. **Before the run** — read `census.json`. Hand
   the reviewer in-scope open claims and a sample of settled ones as *claims to attack*.
2. **The run** — the skill. Report goes to `runs/YYYY-MM-DD-<scope>.md`, verbatim, with subsequent verification recorded separately. Do not summarize
   it into the ledger; a summary is where the discriminators die.
3. **After the run** — write back:
   - every unverified in-scope product or harness claim becomes a census row with `status: "argued"` and its
     `settles` field filled from the report's "what would settle it" column;
   - every claim the reviewer **falsified** flips to `argued` (or disappears, if the claim was
     deleted with the defect);
   - every claim it **settled** flips to `gated` or `tested`, naming the task or test.

## `census.json`

    {
      "censused": ["src/saitenka/render/banded.py"],   // modules that have been looked at
      "claims": [
        {
          "id": "B1",
          "module": "src/saitenka/render/banded.py",
          "claim": "_render_band touches no shared state; the caller stores under the lock",
          "class": 1,                                   // references/claim-classes.md
          "status": "gated",                            // gated | tested | argued
          "evidence": "sgconfig/rules/no-raster-under-panel-lock.yml (poe invariants, in all)",
          "settles": null                               // set when status is "argued"
        }
      ]
    }

**`censused` is not decoration.** `argued = 0` and *never looked at* must not read the same — that is
class 7 of the skill's own taxonomy, applied to the skill. A module absent from `censused` has status
**unknown**, and a report that reads "no argued claims" without saying over what denominator is
overclaiming.

**Scope, so the census stays a signal.** Include harness mechanisms agents trust to skip work or accept a change. Census modules that own a
**shared resource** (a lock, thread, cache, socket, mapped file, or process lifetime) and modules that own
**cross-feature policy or composition** (the session controller, command/effect routing, lifecycle fan-out,
or a feature registration boundary). Excluding policy-only composition modules makes “nothing argued” mean
only that the place most likely to absorb new responsibilities was never inspected.

**Ratchet direction.** `argued` in a censused module may fall freely and rises only with a stated
reason. There is no `poe` task enforcing this yet — it is a review discipline until one run
demonstrates it needs to be a gate.

## When to stop

Stop when the agreed completion conditions hold. Keep unresolved claims in the
census. Reopen an in-scope decision if new evidence undermines it. Record unrelated
findings separately. Start a follow-up only for a material decision the evidence
could change or a concrete user-facing failure. Scheduled reviews still apply.

## Cadence

At contribution start run `bash .agents/architecture-review/scripts/due.sh` on a branch based
on current main. It reads first-parent history. Check for an in-progress report before starting
another. In a shallow checkout, only additions with a visible parent establish a date.
Unknown coverage cannot certify a clean interval.

- **Cycle** — first contribution each calendar month or after 15 first-parent commits, whichever comes first.
  Scan changes since the last cycle, then follow one high-risk journey across owners. Rotate
  into neglected areas. Revisit one earlier decision and compare outside approaches.
- **Harness** — first contribution each quarter and on a change of model generation.
  Challenge one standing instruction and one mechanism that decides which work may be skipped.
- **Scoped** — after a migration or when a green check conflicts with an observed outcome.
  A scoped report does not satisfy either recurring review.

Use the existing filename convention, ending a completed recurring report in `-cycle.md`
or `-harness.md`. Adding a report to first-parent history advances that clock by commit date.
If both are due, share evidence and keep the verdicts separate. Keep partial work in `vibe/`
and say what remains open. Do not delay an urgent repair or expand a scoped patch into a migration.

## What survives a run

Record revision, scope, prior decision, observed change and the next falsifier. Preserve case
identities so one newly green case cannot cancel a different regression. Recheck a previously
settled claim against its actual consumer and look for a failure outside the agenda.
If the evidence fails, reopen the claim. Close a correction only with the original failing
case, the corrected result and a neighboring control. Name the owner of the remaining risk.

Compare like work across runs. Useful signals include coordinated edit sites per decision,
redundant writers, escaped regressions, unique catches, first-pass acceptance on unseen work,
human corrections and measured cost per accepted change. Report only relevant observations
with denominators. Missing data stays unknown. Never optimize a combined score.
