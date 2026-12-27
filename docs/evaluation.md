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

## Not measured

KV-cache size, sustained thermals, SYCL, WebGPU, GPU speed of the small models, prompt-injection resistance beyond one case (missed in 2 of 5 diff-only runs, caught in all 5 with cross-file context), severity accuracy, and any external benchmark.
