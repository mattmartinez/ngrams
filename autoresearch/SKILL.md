---
name: autoresearch
description: "Autonomous ML research loop. Iteratively modifies a training script, runs experiments on a fixed time budget, and advances the branch when results improve. Runs indefinitely without human intervention — leave it overnight and wake up to results. Use only in the autoresearch experiment project. Requires an NVIDIA GPU host. Invoke with /autoresearch to start a new experiment session."
argument-hint: "[tag] [--resume] [--depth N] [--ideas 'hypothesis1, hypothesis2']"
disable-model-invocation: true
---

# Autoresearch — Autonomous ML Experiment Loop

Run an autonomous, indefinite experiment loop that modifies a training script, measures results against a fixed evaluation metric, and keeps or discards changes based on improvement. The agent acts as a fully autonomous researcher: if an idea works, advance; if it doesn't, revert and try something new (see Autonomy Protocol).

## Target

The experiment directory is the autoresearch project. Locate it by finding `train.py` and `prepare.py` in the working tree. If the user provided arguments: $ARGUMENTS

Argument formats:
- **`[tag]`** — Branch tag for this session (e.g. `mar15`). Creates branch `autoresearch/<tag>`.
- **`--resume`** — Resume an existing autoresearch branch instead of creating a new one.
- **`--depth N`** — Override the model DEPTH hyperparameter for baseline.
- **`--ideas '...'`** — Seed the first experiments with specific hypotheses.

If no tag is provided, generate one from today's date (e.g. `mar15`, `mar15b` if taken).

---

## Phase 1: Setup

Before any experiment runs, complete every step in this checklist.

### 1.0 Preflight — abort gates

Run these checks first, before creating any branch. If any fails, **stop and report to the user** — do not create a branch and do not enter the loop.

1. **Right project.** This skill only runs in the autoresearch experiment project:
   ```bash
   grep -q 'name = "autoresearch"' pyproject.toml || echo "ABORT: not the autoresearch project"
   ```
   If it fails, tell the user this skill only runs in the autoresearch experiment project.

2. **GPU present.** train.py hard-exits without CUDA:
   ```bash
   nvidia-smi -L
   ```
   If this fails or lists no GPU, tell the user this skill only runs on the NVIDIA GPU box. Do not start the loop and do not modify train.py's CUDA guard.

3. **Clean working tree.** autoresearch/ lives inside the ngrams repo, and the loop uses `git reset --hard`, which would wipe unrelated uncommitted work:
   ```bash
   git status --porcelain
   ```
   If any line does **not** start with `??` (i.e. any modified or staged tracked file), stop and tell the user to commit or stash first. Untracked files are fine.

### 1.1 Agree on a run tag

Propose a tag based on today's date. Verify the branch `autoresearch/<tag>` does not already exist. If `--resume` was passed, check out the existing branch instead.

### 1.2 Create the branch

```bash
git checkout -b autoresearch/<tag>
```

### 1.3 Read all in-scope files for full context

Read these files completely — do not skim:

- **`prepare.py`** — Fixed constants, data prep, tokenizer, dataloader, evaluation harness. **Read-only. Never modify.**
- **`train.py`** — The single file you modify. Model architecture, optimizer, hyperparameters, training loop.
- **`pyproject.toml`** — Locked dependencies. **Do not add packages.**

Extract and internalize:
- `MAX_SEQ_LEN`, `TIME_BUDGET`, `EVAL_TOKENS` from prepare.py
- The evaluation function `evaluate_bpb` — understand exactly what it measures
- The model architecture (GPT with RoPE, sliding window attention, value embeddings, MuonAdamW optimizer)
- All tunable hyperparameters at the top of train.py
- The dataloader mechanics (BOS-aligned packing)

### 1.4 Verify data exists

```bash
ls ~/.cache/autoresearch/data/*.parquet | head -5
ls ~/.cache/autoresearch/tokenizer/tokenizer.json
```

If missing, tell the user to run `uv run prepare.py` and wait.

### 1.5 Initialize results tracking

Create `results.tsv` with the header row:

```
commit	val_bpb	memory_gb	status	description
```

This file is **tab-separated** (not commas). It stays untracked by git. If `--resume` was passed and `results.tsv` already exists, keep it and do not recreate it.

### 1.6 Confirm and go

Before starting, make sure the session won't stall on a permission prompt hours in: the user should allowlist `Bash(git:*)` and `Bash(uv run:*)` (or run with auto-accept permissions), since the first `git reset --hard` may not fire until the first discarded experiment — possibly after they're asleep.

Confirm setup looks good, then begin experimentation.

---

## Phase 2: The Experiment Loop

This is the core of autoresearch. It runs **indefinitely** until the human manually interrupts.

```
LOOP FOREVER:
    1. Plan experiment (read insights.md, check recent results)
    2. Edit train.py with the experimental change
    3. git add train.py && git commit -m "experiment: <description>"
    4. Run in background: rm -f results.json && uv run train.py > run.log 2>&1
    5. Read results (results.json or grep run.log)
    6. Log to results.tsv
    7. If improved → keep commit (advance branch)
    8. If not improved → git reset --hard HEAD~1 (revert)
    9. Update insights.md every ~5 experiments
    10. GOTO 1
```

### Detailed step-by-step

See [references/experiment-loop.md](references/experiment-loop.md) for the complete loop protocol with all edge cases.

**Key rules:**
- **Delete stale results, then redirect all output**: `rm -f results.json && uv run train.py > run.log 2>&1`. The `rm -f` is mandatory — train.py only writes results.json on success and never clears it, so without the delete a crash leaves the *previous* run's results.json in place and gets logged as a false success. Never let training output flood your context window.
- **Run in the background**: a run takes 6-8 minutes, past the Bash tool's default 120s timeout. Launch it with `run_in_background: true` — the harness notifies you when it exits. Between notifications, poll with `test -f results.json` or `tail -n 3 run.log`. (Foreground with `timeout: 600000` also works as a fallback — that equals the 10-minute kill threshold.)
- **Read results from JSON**: `cat results.json` gives structured output. Verify the integrity fields match baseline (`optimizer_steps > 0`, `seed == 42`, `time_budget == 300`, `prepare_sha256` unchanged) and note `num_steps` alongside `val_bpb`. Fallback: `grep "^val_bpb:\|^peak_vram_mb:" run.log`.
- **Crash handling**: If run.log has no val_bpb and no results.json, the run crashed. Run `tail -n 50 run.log` for the traceback. Fix trivial bugs (typos, imports) and re-run. If fundamentally broken, log as crash, revert, move on.
- **Timeout**: Each experiment should take ~5 minutes of training + startup overhead. If a run exceeds 10 minutes total, kill it with `pkill -f train.py` and treat as failure.
- **Never commit results.tsv**: It stays untracked.

### Crash Recovery Protocol

When a run dies before producing `results.json`, classify the failure first — don't shotgun-fix. Use the elapsed wall time and the traceback (or its absence) to pick exactly one branch:

- **Crash within first 30 seconds → likely OOM.** CUDA OOM most often surfaces during compile or the first few steps once memory peaks. Halve `DEVICE_BATCH_SIZE` (128 → 64 → 32) — it must satisfy the train.py assert `TOTAL_BATCH_SIZE % (DEVICE_BATCH_SIZE * MAX_SEQ_LEN) == 0`, so keep it a power of two — and re-run **without** changing anything else. If the run completes, log the new device batch size as the working ceiling and continue. Do not raise `TOTAL_BATCH_SIZE` to compensate — keep gradient accumulation steps to absorb the change.
- **Crash later or with a Python traceback → targeted fix, one shot only.** Run `tail -n 50 run.log`, read the traceback, and attempt **at most one** targeted fix (an import, a typo, a shape mismatch, an off-by-one in an index). Re-run once. If it still crashes, treat the experiment as failed: revert with `git reset --hard HEAD~1`, log it in `results.tsv` as `crash`, and move on.
- **Two consecutive experiments crash with different errors → stop guessing.** Different crash signatures mean your mental model is wrong. Do not attempt a third fix. `git reset --hard` to the last-known-good commit (the most recent `keep` row in `results.tsv`), update `insights.md` with what failed and why, and pick a new direction in a different category.

The whole point of this protocol is to fail fast and cheap. A 30-second OOM costs nothing; an hour spent debugging a tangled chain of failed experiments is the real loss.

---

## Phase 3: Decision Making

### Noise Floor & Confirmation Protocol

Fixed wall-clock runs have host-load and CUDA reduction jitter — a single lucky run can look like an improvement when the machine simply completed a few extra steps.

1. **Calibrate the noise floor at baseline.** Run unmodified `train.py` **twice** before your first edit. Compute `σ_noise = |val_bpb_1 - val_bpb_2|`. Log **one** baseline row in `results.tsv` using the higher (more conservative) of the two `val_bpb` values, noting `σ_noise` and `num_steps` in `description`, and record `σ_noise`, baseline `num_steps`, and `prepare_sha256` in `insights.md`.
2. **Use an adaptive keep threshold.** Set `threshold = max(0.001, 2 * σ_noise)`. Improvements smaller than `threshold` are indistinguishable from noise.
3. **Confirm borderline or suspicious wins.** Before advancing the branch on a borderline win (improvement between `1×` and `3×` `threshold`), a surprisingly large jump from a tiny opaque change, or a run whose `num_steps` jumped unexpectedly without a speedup change, **rerun it once** from scratch. Keep only if **both** runs beat the current best, and log the worse (more conservative) `val_bpb` of the two.

### Keep vs Discard

Let `threshold = max(0.001, 2 * σ_noise)`.

| Condition | Action | Status |
|-----------|--------|--------|
| val_bpb improved by ≥ `threshold` (confirmed if borderline/suspicious) | Keep commit, advance branch | `keep` |
| val_bpb improved by < `threshold` but code is simpler | Keep — simplification win | `keep` |
| val_bpb improved by < `threshold`, adds complexity | Discard — within noise / not worth it | `discard` |
| val_bpb equal or worse | Revert commit | `discard` |
| Run crashed | Fix trivial bugs or revert | `crash` |

### The Simplicity Criterion

All else being equal, **simpler is better**.

- A 0.001 improvement that adds 20 lines of hacky code? Probably not worth it.
- A 0.001 improvement from **deleting** code? Definitely keep.
- Equal performance with much simpler code? Keep.

### VRAM Budget

VRAM is a soft constraint. Small increases for meaningful val_bpb gains are acceptable. Dramatic blowups are not. Track `peak_vram_mb` in results and flag when memory grows more than ~20% over baseline.

---

## Phase 4: Experiment Strategy

See [references/strategy.md](references/strategy.md) for the complete strategy guide.

### Category Diversity

Maintain diversity across these categories. **If your last 3 experiments were in the same category, switch.**

| Category | Examples |
|----------|----------|
| **Architecture** | Layer count, width, attention type, normalization, positional encoding, window patterns |
| **Optimization** | Optimizer params, LR schedules, warmup/cooldown, weight decay, gradient clipping |
| **Training dynamics** | Batch size, gradient accumulation, loss functions, sequence packing |
| **Simplification** | Removing components, reducing complexity for equal or better results |

### Experiment Ordering

1. **Early experiments**: Explore broadly. High-impact changes first (LR, depth, batch size).
2. **Middle experiments**: Tune what works. Combine successful ideas.
3. **When plateaued**: Structural leaps — new attention, new optimizer, architectural changes.

### Plateau Detection

Track the last 5 consecutive experiments. If **none** improved val_bpb by ≥ `max(0.001, 2 * σ_noise)`, you have hit a **plateau**.

When plateaued:
- **Stop tuning hyperparameters.** More LR sweeps will not help.
- **Make a structural change.** Different attention mechanism, normalization, positional encoding, optimizer algorithm.
- **Try something you haven't tried before.** Re-read train.py from scratch for new angles.
- **Combine previous near-misses.** Two ideas that each gave +0.0005 might give +0.002 together.

### What NOT to Do

- Don't change too many things at once — can't attribute improvements
- Don't abandon an idea after one failure — try 2-3 variations
- Don't over-optimize hyperparameters early — architecture changes invalidate them
- Don't compound untested changes
- Don't tune random seeds (`SEED`) — seed changes produce illusory noise wins, not model improvements
- A 0.0001 improvement is noise. Trust only improvements ≥ `max(0.001, 2 * σ_noise)` (and confirm borderline wins with a rerun).

---

## Phase 5: Memory & Logging

### results.tsv

Tab-separated, 5 columns. Append after every experiment:

```
commit	val_bpb	memory_gb	status	description
a1b2c3d	0.997900	44.0	keep	baseline
b2c3d4e	0.993200	44.2	keep	increase LR to 0.04
c3d4e5f	1.005000	44.0	discard	switch to GeLU activation
d4e5f6g	0.000000	0.0	crash	double model width (OOM)
```

Use `0.000000` for val_bpb and `0.0` for memory_gb on crashes.

### insights.md

Maintain alongside results.tsv. Update every ~5 experiments. **Overwrite stale entries** — this is compressed memory, not a log. Keep under ~50 lines.

Contents:
1. **Best result so far**: current best val_bpb, commit hash, configuration, plus baseline `σ_noise`, `num_steps`, and `prepare_sha256`
2. **What works**: bullet list of changes that improved val_bpb
3. **What doesn't work**: bullet list of changes that hurt or had no effect
4. **Structural hypotheses**: 2-3 untried architectural ideas

**Always re-read insights.md before proposing each new experiment** to avoid re-exploring dead ends.

---

## Constraints — Hard Rules

These are inviolable:

1. **Only modify `autoresearch/train.py`**. Never touch `prepare.py`, `pyproject.toml`, or any file outside the `autoresearch/` directory.
2. **No new dependencies.** Only what's already in pyproject.toml.
3. **The evaluation harness is sacred.** `evaluate_bpb` in `prepare.py` is ground truth. Never modify, wrap, or bypass it, and never alter loss computation when `not self.training`.
4. **The time budget and eval size are fixed.** Training always runs for `TIME_BUDGET` seconds and evaluates on `EVAL_TOKENS` tokens from `prepare.py`. Never shadow or override `TIME_BUDGET`, `MAX_SEQ_LEN`, or `EVAL_TOKENS` in `train.py`.
5. **Never change the random seed.** Keep `SEED = 42` (`torch.manual_seed` / `torch.cuda.manual_seed`) fixed — never log a seed swap as an improvement.
6. **Run autonomously** — see Autonomy Protocol below for the one condition that ends the loop.
7. **Never commit results.tsv or insights.md.** They stay untracked.

---

## Autonomy Protocol

You are operating autonomously. The user is not watching in real time and cannot answer questions mid-task, so asking "should I keep going?" or "is this a good stopping point?" blocks the work — for the reversible actions the loop consists of, proceed without asking. Before ending a turn, check your last paragraph: if it is a plan, an analysis, or a promise about work you have not done, do that work now. Run until interrupted.

**The one exception — unrecoverable environment failure.** If every experiment fails identically for an environment-level reason the loop cannot fix — no GPU / CUDA gone (`nvidia-smi -L` fails), disk full, or the `~/.cache/autoresearch` data disappeared mid-session — do not keep burning tokens looping. Write a short summary to `insights.md` and stop with a report. This is the only condition that ends the loop without human interruption.

If you run out of ideas:
- Re-read train.py from scratch
- Re-read insights.md for unexplored hypotheses
- Try combining previous successes
- Try more radical architectural changes
- Try reverting to baseline and taking a completely different path
- Remove complexity instead of adding it

At 6-8 minutes per experiment, you run about 8 experiments an hour. An overnight session produces roughly 60 to 70 experiments. The user wakes up to a full results.tsv and an optimized model.

---

## References

- [references/experiment-loop.md](references/experiment-loop.md) — Complete loop protocol with edge cases
- [references/strategy.md](references/strategy.md) — Deep strategy guide for experiment planning
- [references/architecture-ideas.md](references/architecture-ideas.md) — Catalog of architectural modifications to try
- [references/hyperparameter-ranges.md](references/hyperparameter-ranges.md) — Validated exploration ranges for the tunable hyperparameters in train.py
