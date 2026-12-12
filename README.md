<p align="center"><img src="assets/cover.jpg" width="420" alt="Bailian"></p>

# Bailian

A merge-upgrade gate for AI agent skills and tools: a new tool first faces the old version head-to-head in isolation, and it may replace the old one only when the evidence shows it is strictly better. The old version always stays available for rollback. Fifteen machine gates plus historical replay — an upgrade is not a swap, it is refined until strictly better.

百炼：严格更好才 keep，不胜就回滚。

In one line: **prefer what exists, wrap don't replace, keep only when strictly better, roll back when it doesn't win.**

## The problem

As an agent accumulates tools and skills, upgrades tend to fail in three places:

1. **You don't know if it got better**: the new version goes live on feel — capability, regressions, and cost all unmeasured.
2. **Breakage slips through**: a patch swallows adjacent code, an interface quietly changes, tests pass while behavior is wrong — symbol and contract checks stay green and catch none of it.
3. **Rollback is luck**: a backup exists but was never rehearsed; nobody watches after the merge, and the regression surfaces a week later.

Bailian's answer: an eight-step pipeline (inventory → find existing solutions → dual-gate audit → isolated install and test → wrap-and-merge → three-part acceptance → ratchet keep/rollback → ledger and observation) plus fifteen machine gates, where every decision carries reproducible evidence.

## The fifteen machine gates

`scripts/merge_gate.py` (pure Python standard library, zero dependencies, static gates run in under 1 second):

Five base gates (compatibility surface):

- **symbols**: symbol diffing that catches patch anchors swallowing adjacent code blocks; any unexempted symbol removal blocks the merge
- **contract**: contract snapshots that compare function signatures and CLI arguments, blocking hard breaks and locating callers
- **impact**: impact-based test selection — the machine generates the required regression list from reverse references, not human picks
- **paired**: paired statistical judgment — at least 8 pairs, bootstrap 95% CI excluding 0, and sign-test p<0.05 to count as strictly better
- **mutation-spot**: mutation spot-checks that verify the tests themselves catch bad changes; tests with a mutation score below 0.7 cannot serve as regression evidence

Ten semantic gates (new in v3, closing the blind spot where symbol and contract checks pass but behavior is wrong):

- **semdiff**: semantic diffing that classifies each function as unchanged / pure refactor / behavior change / interface change; the behavior-change list defines what differential evidence must cover
- **diff-test**: differential testing — old and new run the same inputs and outputs are compared (subprocess-isolated); expected changes must be pre-registered on an allowlist
- **gen**: property-case generation from a boundary pool plus AST constant boundaries (c-1/c/c+1) to produce distinguishing inputs automatically
- **patch-check**: patch validation with separated fix and validation sets; passing the given tests but failing the held-out set means an overfit patch — blocked
- **fuzz**: interface fuzzing over the input space with boundary pools and mutation, minimizing crashes to the smallest reproduction
- **minimize**: failure minimization via ddmin chunk deletion plus numeric shrinking
- **risk**: change-risk scoring that sets review intensity before merging — light review for small changes, deep review for large ones
- **flake**: flakiness governance — evidence from intermittently passing tests is refused entry into judgment, preventing false greens
- **judge-cal**: blind-judge calibration — blind-review evidence is usable only when two judges reach Cohen's kappa ≥0.6
- **sprt**: sequential decision-making during the observation window — decide rollout or rollback as evidence arrives, without waiting for the window to fill

Plus rollback rehearsal (actually rehearse the rollback and time it before keep), a post-merge observation window, and a failure-mode library (17 entries, see `failure-modes.md`).

## Measured evidence

- 9/9 synthetic bad merges blocked by the machine gates (semantic fake patches, flake masking, boundary crashes, overfit patches, dual-channel misalignment, metamorphic violations, off-by-one) — all 9 passed when only the five base gates existed; benign controls passed 2/2
- Paired judgment: 11 pairs strictly better (sign test p=0.0039, bootstrap 95% CI [1,1])
- Historical replay of 5 real merges: no original conclusion overturned, zero false kills
- Mutation self-check: differential tests as the test set, mutation score 1.00

Honest limits: differential testing proves something changed, not that the old version was right (expected changes rely on the pre-registered allowlist); the generator covers boundary pools and constant neighborhoods, not the full input space; risk is a rule-based score (weights not fitted on historical data), so tiers are review-intensity suggestions, not probabilities; the kappa threshold of 0.6 is an empirical tier, and small samples must report n.

## How to use

1. Put `SKILL.md` in your agent's skill directory, or have your agent follow the pipeline in it.
2. Before each upgrade, fill in `templates/prereg-template.md` (pre-register acceptance criteria, fixed before testing).
3. After merging, run the machine gates in order and fill the acceptance report's seven sections; rehearse rollback first (`templates/rollback-drill.md`), and open an observation window after keep (`templates/observation-window.md`).
4. Check `failure-modes.md` first for known failure modes; log every new pitfall when it closes.

## Repository layout

```
SKILL.md              loadable Bailian skill (full eight-step pipeline)
scripts/merge_gate.py the fifteen machine gates
failure-modes.md      failure-mode library (17 entries)
templates/            preregistration / compatibility list / rollback drill / observation window
cases/                real merge cases
LICENSE               MIT
```

## License

MIT

---

## Author

**[@Jonnyhlkw](https://x.com/Jonnyhlkw) (X)**
