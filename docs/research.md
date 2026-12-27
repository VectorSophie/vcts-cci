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

| Source | What a record holds | Use |
|---|---|---|
| CodeReviewer, Zenodo 6900648, CC-BY-4.0, 4.8 GB | Old file, hunk, comment, refined hunk. Published March 2022, so all of it predates 2023 | Primary corpus. The refinement records read so far have no visible repository id; check before promising per-repository splits |
| GitHub PR comments, Zenodo 10138317, CC-BY-4.0, 3.3 GB zipped | `html_url`, `path`, `line`, `diff_hunk`, `commit_id`, `body`, `user`, association. No timestamp, no fix | Fixes must be recovered from the commit and later history. The comment id increases with time, so it can bound the date |
| `ronantakizawa/github-codereview`, licence "other" | 167K before/comment/after triplets, 51K negatives, permissively licensed repositories, split by repository | Closest to what is needed. No dates, so the pre-2023 rule needs a lookup by PR number |

GH Archive, GitLab, Gerrit and Tufano et al. were not examined. The first two rows are enough for a pilot.

## Benchmarks

| Benchmark | Ground truth | Note |
|---|---|---|
| ReviewBench, MIT, 219 PRs, 342 findings in the 25-PR test set | Findings from people, tools and models, labelled by a Claude classifier, then corrected by people | Line-anchored and recent. First external benchmark to run |
| SWR-Bench, arXiv:2509.01494 | 500 PRs with changes and 500 clean, each checked by two annotators | Best source of clean PRs. Reported overall F1 is around 12% for direct prompting |
| FineCR, arXiv:2612.01019 | 500 comments from 240 PRs, traced to the commit that resolved them | Python only, SWE-bench repositories, so contamination is likely |
| Code Review Bench, CC-BY-4.0 | 136 issues in 50 PRs, extending Greptile's set; plus 1,135 bot-reviewed PRs | The same five repositories every vendor tunes on |
| `golden_comments` | JSON for the same five repositories | No licence file |

The low published scores on real pull requests agree with what was seen here: planted-bug F1 says little about real use.

Keep all of these out of training by repository name.

## Existing projects

| Project | Read | Decision |
|---|---|---|
| PR-Agent, MIT | `algo/`: hunk numbering, dedup markers, finding state, token budgets | Used as a design reference: numbered hunks, hidden markers with a fingerprint, findings tracked across pushes. Not a dependency; 5,400 lines of these modules serve many hosts and commands |
| reviewdog, MIT | Licence and scope only | Candidate for publishing linter output from CI |
| qwen-code, Apache-2.0 | File list only | Review is part of a full agent |
| vcts-dsh | Download and server scripts | Same method for resumable, hash-checked downloads and for tying a server's life to its owner. No code copied, since it is GPL-3.0 and this is MIT |

GitHub App authentication, check runs, `act`, web-llm, MLC, Unsloth and the commercial reviewers were not examined. They matter once publishing or browser use starts.

## Open questions

1. Can the FP8 Qwen4 run in transformers next to a 4B student on one 96 GB GPU? vLLM only returns the top few log-probabilities, which is not the full TAID target.
2. Does the second look work when a 4B model does it, or must a larger one?
3. How much of the 56% missed on reversed fixes is missing context, and how much is the model?
