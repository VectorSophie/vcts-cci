# Research

Read on 2026-12-26. "Card" means only the author's description was read; the claim was not checked.

## The installed Qwen checkpoint

`Qwen/Qwen4-35B-A3B-FP8`, revision `7e689cc8`, Apache-2.0, 57 GB. 35B parameters with 3B active, 40 layers (three linear-attention layers to each full-attention layer), 256 experts with 8 active, plus a 20B n-gram embedding and a 2B MTP head. Its tokenizer README says it uses **the same BPE vocabulary as Qwen3.5**. Qwen3.5-9B, Qwen3.6-35B-A3B and Qwen3.8-27B have byte-identical vocabularies (248,044 entries). Qwen3-8B does not (151,643).

So Qwen4 can teach a Qwen3.5 student with real logits, and cannot teach a Qwen3 student that way.

## Specialised reviewers

| Checkpoint | Size | Training | Weights | Evidence |
|---|---|---|---|---|
| `microsoft/codereviewer` | CodeT5-sized encoder-decoder | Four pre-training tasks on GitHub diffs and comments | Apache-2.0 | Paper; BLEU and human ratings |
| `bernardw/qwen3-4b-codereview-taid` | 4B | LoRA, TAID from Qwen3-8B | Apache-2.0, bf16 for MLX, plus an MLC build | Card: F1 0.562 on planted bugs |
| `bernardw/qwen3-1.7b-codereview-taid` | 1.7B | Same | Apache-2.0 | Card: F1 0.506 |
| `ronantakizawa/codereview-qwen32b` | 32B | QLoRA on 48K comments | Apache-2.0 | Card: BLEU-4 16.9, cosine 0.53 |
| `yannelli/d1-3b-code-review-decisions` | 3B classifier | 9,600 JS/TS snippets | LFM licence | Card: macro F1 0.917, 10 style and quality flaws, no localisation |
| `vennyvirtuoso/codereview-0.5b` | 0.5B | Not stated | Apache-2.0 | Card claims 100% accuracy; not credible as evidence |
| `HyperionGrayAI/cybermodels-codereview-8b` | 8B LoRA | Code Review StackExchange | Apache-2.0 | Card: top-1 51.21% to 51.32%, no real change |

None reports results on real pull requests at issue level. No dataset or training code for the bernardw models was found on Hugging Face or GitHub, so the recipe can be imitated but not reproduced. The 4B one was run here and scored below plain Qwen3.5-4B (F1 0.34 against 0.61, `docs/evaluation.md`), so it is a comparison point for training, not a starting point. The 1.7B one was not run.

## Training objectives

**CodeReviewer** (arXiv:2203.09095). Useful parts are the task definitions: does this hunk need a comment, write the comment, apply the comment. The code is tied to a T5-style model with special line tokens and 512-token inputs, and is not worth porting. Its negatives are hunks nobody commented on, which is weak evidence that they are clean.

**TAID** (arXiv:2501.16937, `SakanaAI/TAID`, Apache-2.0). Read from `src/distil_losses/taid.py`: the target is `softmax((1-t) * student.detach() + t * teacher)` with forward KL. `t` rises from 0.4 to 1.0, at least linearly, faster when the loss is falling. Teacher and student run on the same batch, so both must share a vocabulary and fit in memory. There is no LoRA support, and the pins (torch 2.2, transformers 4.41) predate Qwen3.5. The loss is about 30 lines; reimplement it in a TRL trainer. Training on text the teacher wrote is ordinary distillation and should be called that.

## Data

Pilot run on 2026-12-27 with `data/collect.py` and `data/audit.py`. 611 records were drawn at random and followed back to GitHub: comment timestamp, the file at the commented commit, the first later commit that changes the commented lines, and the merge. Nothing collected is in this repository. Usernames are not stored.

| Source | Size and licence | Repository, commits, dates | Verdict |
|---|---|---|---|
| CodeReviewer refinement set, Zenodo 6900648 | 176,613 records, 829 repositories. The dataset is CC-BY-4.0; the code keeps its own licence, and 58% of records come from repositories GitHub reports as permissive | Repository, pull request and both commits are in every record. No dates, but GitHub supplies them | Primary source |
| GitHub review comments, fetched directly | About 194,000 comments before 2023 in the ten MIT and Apache-2.0 repositories sampled | Everything, from the API | Second source, and the only one that can grow |
| `ronantakizawa/github-codereview` | 355,807 rows, licence "other", claims permissive repositories only | Repository and pull request, no comment id or date | Not worth using, see below |

Seen but not used: GitHub PR comments on Zenodo 10138317 (no fix, no date), `irfanalee/github-code-review-full` (Python only, no fix), CodeReviewQA (gated), and CuRev and `toolevalxm/CodeReview-Comments-Processed` (comments rewritten or produced by a model). The other CodeReviewer tasks have no repository field in the records read. GH Archive, GitLab and Gerrit were not examined.

What was left after each check:

| | CodeReviewer | GitHub | `github-codereview` |
|---|---|---|---|
| Drawn | 200 | 200 | 211 |
| Human comment, not a "no issue" row | 198 | 200 | 159 |
| Comment and file still on GitHub | 189 | 191 | 151 |
| Written before 2023 | 189 | 191 | 33 |
| Permissive licence today | 124 | 191 | 29 |
| Not by the pull request's author | 123 | 161 | 26 |
| Hunk matches the file at that commit | 121 | 160 | 26 |
| Commented lines changed later | 118 | 118 | 24 |
| More than 20 characters, not from an evaluation repository | 117 | 108 | 24 |

- **Dates.** CodeReviewer comments run from 2012 to 2022. Only 22% of the usable `github-codereview` rows are from before 2023.
- **Licences** are what GitHub reports today, not at the time of the comment. 21% of CodeReviewer records are in repositories GitHub cannot classify; they are excluded, and some could be recovered by hand.
- **Splits.** CodeReviewer's published splits share no repository. `github-codereview` claims the same but its train split shares 40 repositories with validation and 54 with test. Its train files are also two exports of the same data: 82% of the smaller one is in the larger.
- **Bots.** 10 of the 211 `github-codereview` rows were written by review bots, despite the card. CodeReviewer had 2 in 200.
- **Duplicates.** One near-duplicate pair in 611, inside `github-codereview`, caused by its double export. None across sources, and nothing close to `bench/cases.py`. A small sample says little about duplicates at scale.
- **Fixes.** In CodeReviewer the published fix commit is the first one that touches the lines in 173 of 191 cases. A random line elsewhere in the same file changed in 6% of those commits (11% for the GitHub sample), so a change at the commented line is usually no coincidence.
- **Sampling gap.** The row API refused 30% of the `github-codereview` draws, all from the train split, so that sample is not quite random.

### How much of it is a defect finding

Claude read 60 usable records, 20 from each source, and labelled them. No person has checked these labels.

| | Points at a defect | Later change answers the comment |
|---|---|---|
| CodeReviewer | 6/20 | 18/20 |
| GitHub | 5/20 | 18/20 |
| `github-codereview` | 1/20 | 17/20 |

Most review comments are about naming, style, tests or structure. **Training on them as they are would teach the behaviour the reviewer prompt forbids.** As an automatic filter, Qwen4 found 7 of the 12 defects and was right in 7 of the 11 it picked, which is not good enough yet.

### Expected yield

| | Usable trajectories | Of those, defects (95% interval of the share) |
|---|---|---|
| CodeReviewer | about 92,000 | 28,000 (14,000 to 48,000) |
| GitHub, same ten repositories | about 46,000 | 12,000 (5,000 to 22,000) |

A usable record with both file versions averages 41 kB, so all of it is about 6 GB as plain JSON, or well under 1 GB if only the hunk and the lines around it are kept. Following 611 records took 348 API calls. 200,000 records would take about 110,000 calls, which is about a day at GitHub's hourly limit. The pilot needs neither: a few thousand records are enough.

## Benchmarks

| Benchmark | Ground truth | Note |
|---|---|---|
| ReviewBench, MIT, 219 PRs, 342 findings in the 25-PR test set | Findings from people, tools and models, labelled by a Claude classifier, then corrected by people | Line-anchored and recent. Run here, see `docs/evaluation.md`. 98% of its findings were first raised by AI reviewers and then checked, so it measures agreement with them as well as correctness |
| SWR-Bench, arXiv:2509.01494 | 500 PRs with changes and 500 clean, each checked by two annotators | Best source of clean PRs. Reported overall F1 is around 12% for direct prompting |
| FineCR, arXiv:2612.01019 | 500 comments from 240 PRs, traced to the commit that resolved them | Python only, SWE-bench repositories, so contamination is likely |
| Code Review Bench, CC-BY-4.0 | 136 issues in 50 PRs, extending Greptile's set; plus 1,135 bot-reviewed PRs | The same five repositories every vendor tunes on |
| `golden_comments` | JSON for the same five repositories | No licence file |

The low published scores on real pull requests agree with what was seen here: planted-bug F1 says little about real use.

SWE-PRBench (arXiv:2603.26130), CR-Bench (arXiv:2603.11078) and AACR-Bench (`alibaba/aacr-bench`, Apache-2.0) turned up later and were only read about.

Keep all of these out of training by repository name. `data/audit.py` does this for ReviewBench's 187 repositories and the five vendor ones, two of which are in CodeReviewer (658 records). The SWR-Bench and FineCR repositories still have to be added before either is used.

## Existing projects

| Project | Read | Decision |
|---|---|---|
| PR-Agent, MIT | `algo/`: hunk numbering, dedup markers, finding state, token budgets | Used as a design reference: numbered hunks, hidden markers with a fingerprint, findings tracked across pushes. Not a dependency; 5,400 lines of these modules serve many hosts and commands |
| reviewdog, MIT | Licence and scope only | Candidate for publishing linter output from CI |
| qwen-code, Apache-2.0 | File list only | Review is part of a full agent |
| vcts-dsh | Download and server scripts | Same method for resumable, hash-checked downloads and for tying a server's life to its owner. No code copied, since it is GPL-3.0 and this is MIT |

GitHub App authentication, check runs, `act`, web-llm, MLC, Unsloth and the commercial reviewers were not examined. They matter once publishing or browser use starts.

## Training pilot

Not started. In order:

1. **Fix the filter.** Label 300 usable records from CodeReviewer and GitHub, with a person checking at least 100. Tune the defect filter on half and accept it at 0.8 precision on the other half. Recall matters less, because there is more data than the pilot needs.
2. **Build the set.** 2,000 defects and 2,000 clean changes, split by repository, plus 200 of each held out. The input is the exact `cci` prompt with its cross-file context, rebuilt at the commented commit. Qwen4 rewrites the human comment and its fix into the `cci` finding format, and the result must pass `review.check` and the second look. That is safe from self-training because each one starts from a person's comment and a real fix. Clean examples are the same hunks after the fix, not hunks nobody commented on.
3. **Supervised run.** LoRA on Qwen3.5-4B, rank 16, learning rate 1e-4, two epochs, on one GPU through the queue. First 200 steps on 400 records to check that it learns and that the output stays valid.
4. **Compare on the same prompts:** the plain 4B; supervised on the rewritten human findings; supervised on Qwen4's own answers (ordinary distillation); and TAID from Qwen4's full logits. TAID runs only if the supervised run beats the plain model, and only after a test shows that teacher and student fit on one GPU.
5. **Score** each with three runs of `bench/cases.py`, the 200+200 held-out records, and ReviewBench. Tune against the 25 ReviewBench test pull requests and keep the other 194 for one final comparison.

Continue only if a trained model beats plain Qwen3.5-4B on the held-out records with intervals that do not overlap, and flags fewer clean changes. Otherwise stop and record it.

## Open questions

1. Can the FP8 Qwen4 run in transformers next to a 4B student on one 96 GB GPU? vLLM only returns the top few log-probabilities, which is not the full TAID target.
2. Does the second look work when a 4B model does it, or must a larger one?
3. How much of the 56% missed on reversed fixes is missing context, and how much is the model?
