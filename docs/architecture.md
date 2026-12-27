# Architecture

```
git change -> files and numbered hunks -> context within a token budget -> model -> checks -> second look -> terminal / JSON / payload
                                                                                                  |
                                                                                   SQLite: reviews, findings, feedback, artifacts, jobs
```

| File | Job |
|---|---|
| `diff.py` | Runs git, numbers lines, skips lockfiles, binaries, data and secret files, redacts tokens |
| `context.py` | Six context strategies, budget, splitting |
| `model.py` | Chat requests; ssh tunnel or llama-server as a child process |
| `review.py` | Prompt, schema, validation, second look, fingerprints |
| `github.py` | Fetches a pull request, builds the review payload |
| `store.py` | State, disk budget, garbage collection, jobs |

## Decisions

**Python, standard library only.** Training has to be Python. The CLI spends its time waiting for git and the model, and nothing runs permanently, so Rust or Go would add a second language for no measured gain. Revisit if a long-running webhook service appears.

**git instead of Tree-sitter.** `git diff -W` gives the enclosing function and `git grep` finds definitions and callers. On the benchmark that takes bugs that need another file from 4/20 to 20/20. It matches names as text, so it misses indirect calls: one real false positive came from a helper that was two calls away. That is the case to use when judging Tree-sitter or an LSP.

**No embeddings.** Nothing measured so far needs them.

**The model's own port, never the router.** The GPU host runs a router that evicts one model to load another. `cci` tunnels to the port of the model itself, so if the model is not loaded the review fails with a message and nobody's job is disturbed.

**Servers are children of the review.** There is no daemon and no pid file. The tunnel or llama-server ends with the command, and the kernel stops it if the command is killed. A lock file keeps two local models from loading together.

**Model output is a claim.** The JSON schema guarantees shape only. `review.check` rejects a finding when the file is not in the change, the full quote is not in the file, or no changed line is within three lines. If the quote is real but the line number is not, the number is corrected. The full quote matters: a model "proved" a missing import by quoting the import block without that line.

**Confidence is not used.** Wrong findings came with 0.92 to 0.95. The second look replaces it.

**Repository text is untrusted.** It goes between random boundary lines, the model has no tools, rules are read from the base side so a pull request cannot change them, and text meant for GitHub has mentions, HTML and issue references neutralised. ext-diff and textconv are off, and only analyzers that do not execute project code are allowed.

**Identity without line numbers.** A finding's fingerprint is file, category and quoted code, so it survives later pushes. A finding labelled rejected, false positive, irrelevant or already known stays hidden in that repository.

## Planned models

| Name | Plan |
|---|---|
| `general` | Qwen4-35B-A3B FP8, unchanged, as served today |
| `reviewer-general` | LoRA on Qwen3.5-4B, distilled from `general` |
| `reviewer-personal` | A second LoRA on the same base, trained with replay |

One base plus two adapters is a few hundred MB on top of the base, and llama.cpp and vLLM can both pick an adapter per request. Adapter switching has not been tested here.

A small student is worth training because of the measured gap: the 4B model scores F1 0.61 where Qwen4 scores 0.92 on the same cases without the second look. Qwen4 as `reviewer-general` would leave little to gain and needs a GPU all the time.

CI builds and tests are not part of this package. When they come, they belong in a disposable VM with no access to the GPU host.
