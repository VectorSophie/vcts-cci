# Evaluation

Measured on 2026-12-26 and 2026-12-27. Laptop: i5-1035G7, 7.4 GB RAM, Iris Plus. Remote: Qwen4-35B-A3B FP8 on vLLM, one RTX PRO 6000 shared with other work.

## Planted bugs

`bench/cases.py` has 15 bugs and 9 clean changes in Python, Go, Rust, JavaScript and C. Several come in pairs that differ only in whether the change is right. A hit needs the right file, a line within two of the fault, and prose that matches a pattern for that fault. The cases were written by hand for this project by Claude, which also tuned the pipeline on them, so read the scores as a development set.

Qwen4 is not deterministic at temperature 0 under concurrent load. Identical prompts gave 11, 11 and 12 hits, so rows below are pooled over repeats.

### Context, without the second look

| Context | Runs | Precision | Recall | Prompt tokens |
|---|---|---|---|---|
| Diff only (`-U0`) | 5 | 0.96 | 0.60 | 378 |
| Enclosing symbols | 5 | 0.90 | 0.76 | 438 |
| Symbols plus definitions and callers | 5 | 0.88 | 0.96 | 493 |

Recall by where the evidence is:

| Context | In the diff | In the same file | In another file |
|---|---|---|---|
| Diff only | 32/35 | 9/20 | 4/20 |
| Enclosing symbols | 33/35 | 19/20 | 5/20 |
| Plus definitions and callers | 33/35 | 19/20 | 20/20 |

Eight surrounding lines scored recall 0.80 in a single run. `static` and `rules` are implemented but were not evaluated: ruff and shellcheck are not installed here, and no case has rules.

### Second look

| | Runs | Hits | False alarms | Clean cases flagged | Median latency |
|---|---|---|---|---|---|
| Off | 6 | 87/90 | 11 | 11/54 | 2.3 s |
| On | 3 | 43/45 | 1 | 1/27 | 4.6 s |
| On, full quote required | 3 | 44/45 | 0 | 0/27 | 4.1 s |

### Models, without the second look

| Model | Where | Precision | Recall | F1 | Clean flagged |
|---|---|---|---|---|---|
| Qwen3.5-0.8B Q4_K_M | laptop CPU | 0.16 | 0.20 | 0.18 | 7/9 |
| Qwen3.5-2B Q4_K_M | laptop CPU | 0.29 | 0.40 | 0.33 | 7/9 |
| Qwen3.5-2B Q8_0 | laptop CPU | 0.32 | 0.47 | 0.38 | 8/9 |
| Qwen3.5-4B Q4_K_M | server CPU | 0.52 | 0.73 | 0.61 | 24/27 |
| Qwen3.5-9B Q4_K_M | server CPU | 0.73 | 0.73 | 0.73 | 3/9 |
| Qwen4-35B-A3B FP8 | server GPU | 0.88 | 0.96 | 0.92 | 10/45 |

The 4B row pools three runs; the other Qwen3.5 rows are one run each. The 0.8B, 9B and Qwen4 rows used the earlier rule that checked only the first line of a quote. 2B Q4 returned unusable JSON once in 24 cases; no other model did.

Q8 found one more bug than Q4 at 2B, which one run cannot tell from noise. It took 40% longer on the speed probe and used 12% more memory. Both had two findings rejected by the checks.

### An existing 4B reviewer

`bernardw/qwen3-4b-codereview-taid` (revision 64424899, bf16, vLLM) is Qwen3-4B distilled from Qwen3-8B for code review. Three runs per row, against the pooled Qwen3.5-4B row above:

| Setup | Precision | Recall | F1 | Clean flagged |
|---|---|---|---|---|
| Plain Qwen3.5-4B Q4, `cci` prompt | 0.52 | 0.73 | 0.61 | 24/27 |
| Checkpoint, `cci` prompt | 0.30 | 0.40 | 0.34 | 26/27 |
| Same, checkpoint also does the second look | 0.26 | 0.33 | 0.29 | 24/27 |
| Checkpoint, its own format, numbered file | 0.19 | 0.31 | 0.24 | 27/27 |
| Checkpoint, its own format, diff with cross-file context | 0.24 | 0.38 | 0.29 | 27/27 |

It did worse than an untrained model of the same size, even though that model was quantized to 4 bits. With its own format enforced it never returned an empty list. Its second look removed almost none of its false alarms. The card's repetition penalty of 1.15 lowered F1 by 0.02 to 0.04, so the table shows runs without it. Without enforced JSON, 48 outputs per mode could not be parsed, and those runs are not in the table.

This does not show that distillation hurt it: plain Qwen3-4B was not run, and the two models have different bases. The exact training prompt is not published, so the last two rows use one reconstructed from the description on a sibling card. The card reports F1 0.562 on its own planted bugs, which are different cases.

### Large changes

The 15 bugs were buried among 64 kB of unrelated new files, about 27,000 prompt tokens. With a budget of 16,000 tokens per call Qwen4 found 15/15. At 6,000 the half that finished in time was 7/7 and slower. An earlier version skipped files larger than the budget; this test exposed it.

## External benchmark: ReviewBench

The 25 test pull requests of `review-bench/ReviewBench` (commit 64281f3) hold 342 confirmed findings. `bench/reviewbench.py` runs `cci` with cross-file context and a 16,000-token budget over all of them, then matches findings with the benchmark's own prompt.

| Model | Second look | Findings | Match a confirmed one | Recall | 95% interval |
|---|---|---|---|---|---|
| Qwen3.5-4B Q4_K_M | off | 65 | 2 | 0.006 | 0.000 to 0.016 |
| Qwen3.5-4B Q4_K_M | on | 15 | 0 | 0.000 | |
| Qwen4 | off | 67 and 91 | 27 and 30 | 0.070 and 0.085 | 0.033 to 0.130 |
| Qwen4 | on | 42 and 31 | 24 and 20 | 0.067 and 0.061 | 0.028 to 0.114 |

Qwen4 has two runs per row, the 4B one. The intervals resample pull requests.

**The planted bugs badly overstated both models.** Qwen4 finds 0.96 of them and about 0.07 of these. The 4B finds 0.73 and almost nothing here. `bench/cases.py` is still useful for catching regressions, but not for predicting real use.

- What `cci` with Qwen4 does report is mostly sound. Of the 18 unmatched findings in one run with the second look, Claude judged 8 right, 4 true but trivial and 6 wrong or unsupported. With the 24 matches that makes about 32 of 42 worth reading.
- The second look cut unmatched findings from 40 and 61 to 18 and 11, at almost no cost in recall for Qwen4. For the 4B it removed both correct findings, so a 4B should not check its own work.
- Low recall is partly by design. The prompt asks only for defects, while 52% of the benchmark is low severity and a third is about tests, documentation, maintainability and similar. But Qwen4 also finds only 10 to 17 of the 127 correctness bugs and 1 of 27 security ones.
- It stops early. Qwen4 returned no finding for 14 and 15 of the 25 pull requests, all of which have confirmed ones. Four runs together found 45 different findings against 21 to 29 in any one, so repeated passes are the cheapest thing to try next.

### Lenses and thinking, 2027-01-01

Run on the GPU host itself against Qwen4's own port, second look on, 16,000-token budget, one run each. The 408-file pull request is left out of this table because the thinking run could not finish it in an hour; the other 24 hold 336 confirmed findings.

| Setup | Findings | Match a confirmed one | Confirmed ones found | Pull requests with no finding | Calls | Model time |
|---|---|---|---|---|---|---|
| One pass, as before | 29 | 19 | 18 (5.4%) | 16 | 134 | 746 s |
| Five lenses (`""`, logic, failure, boundary, contract) | 59 | 37 | 32 (9.5%) | 12 | 451 | 3,419 s |
| One pass with thinking on, 16,000 output tokens | 36 | 26 | 27 (8.0%) | 12 | 108 | 6,931 s |

With all 25 pull requests the first two rows are 36 findings, 19 matched, 18 of 342 found, and 72, 38 and 33 of 342.

- **Lenses nearly double what is found and the share that matches stays the same** (66% and 63%). The plain pass still produces most of what is shown, 40 of 72, because it runs first and later passes that land on the same lines count as duplicates. `contract` showed nothing of its own. The live profile runs the other four.
- **Thinking helps about as much per finding and more per call, and is not usable yet.** 72% of its findings matched. But 21 of its 108 calls used all 16,000 tokens before answering, so those files were not reviewed at all, and it took nine times the model time of the plain run.
- Both still miss nine confirmed findings in ten. One prompt over a piece of the diff is the limit here more than the pass count is.
- Lenses with thinking, a second model, and repeated runs to measure noise were not done. Earlier pairs of identical runs differed by 3 to 4 matches, so the lens gain is outside that and the thinking gain is only probably so.

Limits: Qwen4 was its own judge for matching. Of 12 matches read by hand, 10 were right, so recall may be slightly overstated. The official scoring also classifies unmatched findings with a much larger model; that was not done, and these numbers cannot be compared with the leaderboard. The pull requests are public, so either model may have seen the code. For one 408-file pull request the 4B needed a longer context than first configured, and dropped connections were retried.

That pull request also took `cci` 109 seconds just to gather context, before any model call.

## Real code

**False alarms.** The last five or so commits of eight repositories, about 680,000 prompt tokens. The first pass showed two findings and a rerun of one repository showed a third. All three were wrong when checked against the code. The first is now rejected by the full-quote rule. The other two were a prefix stripped in a helper that was not in context, and a toggle read as a bug.

**Real bugs.** `bench/reverted_fixes.py` reviews a fix commit backwards, which puts the original bug back. 34 fixes from 9 repositories:

| | Count |
|---|---|
| Named the bug the commit fixed | 15 |
| Said something else | 1 |
| Said nothing | 18 |

The match was judged by Claude from the commit subject and the finding, not by the author of the code. 44% is an upper bound for normal use, because a reversed fix visibly deletes a guard and sometimes the comment explaining it. At least one of the 18 had a plausible match that the second look refuted.

## Speed

One prompt of about 1,200 tokens and up to 96 tokens of output.

| Model | Load | Prefill tok/s | Generation tok/s | First token | Total | Peak RSS |
|---|---|---|---|---|---|---|
| 0.8B Q4, CPU | 1.4 s | 128 | 25 | 9.3 s | 13.2 s | 994 MB |
| 0.8B Q4, Vulkan iGPU | 2.0 s | 91 | 12 | 13.1 s | 21.1 s | 697 MB |
| 2B Q4, CPU | 3.1 s | 47 | 10 | 25.6 s | 34.9 s | 1993 MB |
| 2B Q8, CPU | 1.6 s | 32 | 8 | 37.3 s | 48.8 s | 2234 MB |
| Qwen4, remote | 0.1 s | | | | 0.5 s | |

The package reached 77 to 81 °C in these short runs. Repeating a prompt saved little locally (30.0 s against 34.9 s for 2B). The Qwen4 time includes the ssh tunnel; prompts of 3,800 and 10,900 tokens took 0.7 and 0.5 s, but parts of them may have been in the server's cache.

The iGPU is slower than the CPU, so local profiles use the CPU. A 2B model is too slow and too weak for reviews on this laptop. Remote Qwen4 is the default.

## CI

Measured on 2026-12-27 in the worker VM, running the Linux jobs of public repositories on commits GitHub had also tested. Test counts were compared, not just the result.

| Job | GitHub | Here | Tests |
|---|---|---|---|
| vcts-dsh offline | 150 s | 152 s | 71 of GitHub's 72 passes; one check skips without jinja2 |
| upstage-cli test | 40 s | 78 s | same, 963 passed and 2 skipped |
| hgit-native Linux | 27 s | 53 s, 10 s with a warm cache | same, 19 packages |
| anatomiae | 9 s | 20 s, 10 s with a warm cache | same, 96 passed and 37 skipped |
| vcts-rayui Linux / sanitizers / mingw | 123 / 64 / 83 s | 86 / 86 / 99 s | same, 6 and 6 |

Times are single runs with other jobs beside them. Downloads are the main cost: the host's connection tops out near 6 MB/s.

**Commits that should fail.** Of seven commits GitHub had marked as failed, four failed here at the same kind of step. One failed on GitHub only on Windows and passes on Linux in both places. One passed here and in GitHub's push run, and failed only in GitHub's merge with the base branch, which `cci` does not test. One passed because its failing test needs Chrome and skipped itself; the image has Chrome now.

Four private repositories that Actions refuses to start for billing reasons were also run. Two of their five Linux jobs passed. Of the other three, two found build or lint errors in current code and one a missing test file.

**Hostile jobs.** Each was stopped by the limit it aimed at:

| Job | Result |
|---|---|
| Allocates 6 GB with 2 allowed | killed, and the note says why |
| Starts 3,000 processes | refused at 512 |
| Writes 20 GB with 10 allowed | disk full at 10 GB |
| Sleeps past its timeout | stopped after 1 minute |
| Prints 200 MB | log kept at 20 MB |
| Connects to the host, its LAN, its VPN and its model server | all closed; the internet is open. The host itself could reach the ones that were listening |
| Changes a cache from an untrusted run | next run still sees the trusted version |
| Controller killed during a job | job queued again and finished |

**Mistakes these runs exposed.** The VM's disk wrote 84 MB/s with libvirt's default cache mode and 1.4 GB/s with `cache=none,io=native`. Podman's DNS helper lost lookups in 9 of 24 jobs when others started or stopped; without it 48 of 48 were clean. Shallow history was packed so that `git log` failed inside jobs.

**On GitHub, 2026-12-28.** A pushed commit in a public repository was noticed, run and reported through the App with no manual step: the check started 49 s after the commit (Actions: 10 s) and took 15 s (Actions: 9 s), with the same 96 passed and 37 skipped. Two private repositories that Actions refuses to start got their first checks, one passing in 237 s and one failing on a real lint error; those two were queued by hand, not by a push. Killed with `kill -9` while idle, the service was back after 31 s.

Not tested: a host reboot, a second worker, a full worker disk, days of continuous use.

## Not measured

KV-cache size, sustained thermals, SYCL, WebGPU, GPU speed of the small models, prompt-injection resistance beyond one case (missed in 2 of 5 diff-only runs, caught in all 5 with cross-file context), severity accuracy, the `static` and `rules` contexts, and ReviewBench's other 194 pull requests.
