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
| `ci.py` | CI queue, scheduler, workers, logs, artifacts, caches |
| `app.py` | GitHub App tokens, polling, check runs, fetching commits |

## Decisions

**Python, standard library only.** Training has to be Python. The CLI and the CI controller spend their time waiting for git, ssh and the model, so Rust or Go would add a second language for no measured gain.

**git instead of Tree-sitter.** `git diff -W` gives the enclosing function and `git grep` finds definitions and callers. On the benchmark that takes bugs that need another file from 4/20 to 20/20. It matches names as text, so it misses indirect calls: one real false positive came from a helper that was two calls away. That is the case to use when judging Tree-sitter or an LSP.

**No embeddings.** Nothing measured so far needs them.

**The model's own port, never the router.** The GPU host runs a router that evicts one model to load another. `cci` tunnels to the port of the model itself, so if the model is not loaded the review fails with a message and nobody's job is disturbed. The one exception is asked for by a person: `cci ci review off` or `halt` tells the router to unload the review model, when the profile names the address for that.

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

A small student is worth training because of the measured gap: the 4B model scores F1 0.61 where Qwen4 scores 0.92 on the same planted bugs without the second look. On real pull requests both are far weaker, about 0 and 7% recall, so the first goal is a better teacher signal and not a smaller model. Qwen4 as `reviewer-general` would leave little to gain and needs a GPU all the time.

## CI

```
GitHub <- poll, fetch, check runs -> controller (credentials, SQLite queue, logs, artifacts)
                                         | ssh, one direction
                                     worker VM (no credentials) -> one throwaway container per job
```

**The controller has the secrets, the worker has the risk.** The controller fetches a commit with a token limited to one repository, packs it as a shallow git repository and sends it over ssh. The worker never sees a GitHub token. It returns a log and an artifact tar, which the controller stores without unpacking; for a release it reads the regular files out of the tar and nothing else. A job's own secrets do go to the worker, but only with a trusted commit, inside the bundle of that one job, and never to a Windows worker.

**A VM, then a container.** Jobs run other people's code: dependencies, build scripts, test fixtures. A container on the shared GPU host would put a kernel bug between that code and everyone's research data, so the containers live in a VM. Inside it each job has its own container, network and user namespace, and CPU, memory, disk, process and time limits. The network filter sits on the host side of the virtual network card, where root in the VM cannot reach it.

**Polling, not webhooks.** A webhook needs a public endpoint. Polling costs up to a minute of delay, and unchanged answers do not count against GitHub's rate limit.

**Check runs from a GitHub App.** They show up on commits and pull requests like Actions results do and need no workflow to start. Only an App may create them.

**Own job file, not workflow YAML.** `act` runs workflow files but does not support `services`, `concurrency`, Windows or macOS, so results would differ from GitHub without saying so. Most of the Linux jobs surveyed are a setup action or two and a few shell lines. `.cci/ci.toml` holds those lines.

**Windows workers trade the container for an account.** Windows has no podman with Linux namespaces, and a Windows container for an MSVC toolchain is many gigabytes. A Windows job runs in a fresh directory as a dedicated account without administrator rights, which is weaker than a container: what a job leaves in that account's home outlives it. Only repositories on the controller's list run at all, and forks never run by themselves.

**Forks do not run by themselves.** The controller watches branches and tags, so pull requests from the same repository are covered by their branch. That tests the branch head, not the merge with the base. A fork's commit runs only when someone starts it by hand.

**Only the default branch writes the build cache.** Otherwise a branch could plant something that the default branch later builds with.

**One controller, many workers.** The queue is a table. A job starts on the first worker with enough free CPU and memory for its profile, and smaller jobs may pass a large one for up to ten minutes. A second worker is another `[worker.NAME]` table. If the controller dies, its running jobs are queued again once.

**The fallback.** Self-hosted Actions runners did start in a private repository while hosted jobs there were refused for billing. An ephemeral runner in this VM would therefore also work, at the price of depending on Actions. The earlier one for a research repository was a container on the GPU host itself, limited to 2 CPUs and 4 GB, which was reasonable for one trusted script and is not for general CI.

Woodpecker was the closest existing tool. It needs a public webhook endpoint, a server and agents, and isolates jobs with containers, so the VM, network filter and job files would still have been ours. Buildbot was not examined in detail.
