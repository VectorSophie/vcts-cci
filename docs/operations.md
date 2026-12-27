# Operations

State lives in `~/.local/share/vcts-cci` (`CCI_HOME` or `root` in the config overrides it), mode 0700. Prompts are not stored. Findings are, and they quote source code, so treat `state.sqlite` as private.

| Path | Contents |
|---|---|
| `state.sqlite` | reviews, findings, feedback, artifact manifest, jobs |
| `models/` | GGUF files from `cci fetch` |
| `repos/` | bare clones for `cci pr` |

## Disk

`cci fetch URL SHA256` reads the size first and refuses if it would break the budget or the reserve, counting downloads already in flight. It resumes, checks the hash, and only then gives the file its real name. Models already on disk elsewhere can be used by path without copying them.

`cci gc` only considers rows in the manifest. It removes interrupted downloads after two days and the least recently used clones above 1 GB. It never removes a protected artifact, anything a running job may be using, a file it did not register, or a path that passes through a symlink. Without `--apply` it only lists.

Limits: `max_gb`, `reserve_gb`, `repo_cache_gb`, `partial_days`. The defaults of 8 and 10 GB were picked for a laptop with 24 GB free on a disk that is 90% full.

## Failures

| What you see | Meaning |
|---|---|
| `... is not loaded on the remote host` | Load it through the router yourself, then retry |
| `needs about N GB of RAM` | The local model would push the machine into swap |
| exit code 2 | Some model output was not valid JSON; those files are listed as not reviewed |
| `not reviewed:` | Files or lines the model never saw, with the reason |

## Not built

There is no timer, no training job and no posting to GitHub. Before nightly training is switched on it needs, at least: a lock and job record as `Store.job` has now, a stop time inside the 00:00 to 06:00 KST window, a GPU reservation through the host's existing queue, a promotion gate on held-out cases, and a rollback that has been exercised.
