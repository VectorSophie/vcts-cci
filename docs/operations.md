# Operations

State lives in `~/.local/share/vcts-cci` (`CCI_HOME` or `root` in the config overrides it), mode 0700. Prompts are not stored. Findings are, and they quote source code, so treat `state.sqlite` as private.

| Path | Contents |
|---|---|
| `state.sqlite` | reviews, findings, feedback, artifact manifest, jobs |
| `models/` | GGUF files from `cci fetch` |
| `repos/` | bare clones for `cci pr` |
| `ci/` | CI logs, artifacts and fetched commits |
| `worker/` | the worker VM's ssh key and base image |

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

## CI worker

`ops/worker-vm.sh create` makes an Ubuntu 24.04 VM with 8 vCPUs, 32 GB of RAM and 300 GB of thin disk. It needs membership of the `libvirt` and `kvm` groups and no root. It checks the image hash and leaves 100 GB of the host's disk alone. The VM gets a quarter of the normal CPU weight, so other work wins when the host is busy, and gives unused memory back. `destroy` removes it and its disks. It does not start with the host; `virsh -c qemu:///system start cci-worker` does that, and `cci ci serve` waits until it answers.

Then build the default job image: `ssh ... sudo podman build -t localhost/cci-base - < ops/Containerfile`.

Controller config, next to `[limits]`:

```toml
[worker.main]
host = "cci@<vm-address>"
key = "~/.local/share/vcts-cci/worker/id_ed25519"
cpus = 8
memory_gb = 28        # leave some for the VM itself

[ci]
app_id = 12345
app_key = "~/.config/vcts-cci/app.pem"     # mode 600
repos = ["owner/name"]                     # nothing else is polled
poll_seconds = 15                          # default 60; an unchanged answer does not count against the rate limit
review = true                              # or a list of repos: a neutral "cci / review" check on every branch push
review_model = "general"                   # a [models.NAME]; default general. `unload = "URL"` in that table: see below
limits = { log_days = 365 }                # any row of the table of limits below, by its key in ci.LIMITS
```

A repository's jobs are in `.cci/ci.toml`, or in `~/.config/vcts-cci/ci/owner__name.toml` on the controller, which wins. The second place is for trying a migration without touching the repository.

```toml
[job.test]
image = "docker.io/library/node:22"   # default: cci-base, close to GitHub's ubuntu-24.04
profile = "medium"                    # small 1 CPU/2 GB, medium 2/6, large 4/12, xlarge 8/24
timeout = 20                          # minutes, at most 120
cache = ["/root/.npm"]
artifacts = ["dist/*.tar.gz"]
branches = ["main"]                   # default: all
run = "npm ci && npm test"

[job.release-windows]
os = "windows"                        # default: linux. Runs on a worker with os = "windows"
tags = ["v*"]                         # runs for new tags that match, and then only for those
profile = "large"
artifacts = ["target/distrib/*"]
run = "cmd //c build.bat"
```

More keys:

```toml
[job.docs]
paths = ["docs/*", "*.md"]            # a branch push runs it only if a changed file matches; * also crosses /
run = "make docs"

[job.nightly]
schedule = "03:30"                    # once a day at this time on the controller's clock, on the default branch
run = "make soak"

[job.publish]
tags = ["v*"]
secrets = ["CARGO_TOKEN"]             # environment variables from the controller's secrets.toml
artifacts = ["dist/*"]
release = true                        # the artifacts become files of a draft release for the tag
run = "make dist && cargo publish"
```

`paths` is judged against the previous head of the branch, or the default branch for a new one. When GitHub cannot say what changed, the job runs. Tags ignore it.

A job with `schedule` runs only then, unless it also lists `branches`. If the controller was down at that time, the job runs when it is back, once.

**Secrets** are in `~/.config/vcts-cci/secrets.toml`, mode 600, one table per repository:

```toml
["owner/name"]
CARGO_TOKEN = "..."
```

Only trusted runs get them: the default branch, tags, scheduled jobs and `cci ci run --trust`. Any other run starts without them, as a fork does on GitHub. A trusted run that names a secret the file lacks fails before it starts. They travel to the worker as a file inside the job's bundle and are removed with the job. Their values, and each line of a multi-line one, are replaced by `***` in the stored log and in what GitHub gets; an encoded copy (base64, say) is not recognised. A secret shorter than 6 characters is refused, since masking one would shred the log and not masking it would leak it. Windows jobs cannot have secrets, because nothing there separates a job from what earlier jobs left in the account. Whoever can push the default branch can print a secret with a job that encodes it, as on any CI.

**Releases.** After a `release = true` job succeeds for a tag, the controller attaches the regular files of its artifacts, by base name, to the release of that tag, and makes a draft one if there is none. It never publishes and never replaces a file already there. The App needs *Contents: read and write* for this, which is asked for only at that moment; without it the job ends as failed with a note, and the artifact is still kept.

**A job the worker let down** (ssh cut off, worker gone) is queued once more. A job that fails by its own commands is not.

A job with `tags` runs only for a new tag that matches one of them, unless it also lists `branches`. A job without `tags` never runs for a tag. Tags count as trusted, like the default branch: whoever can push one can push that too.

### Windows worker

A Windows worker has no container. Each job unpacks into its own directory under the worker's `root`, runs there in Git Bash as the worker's account, and the directory is removed afterwards. So the account is the boundary: make it a local account with no administrator rights, used for nothing else, and expect what a job leaves in that account's home (a cargo registry, say) to be there for the next job. The profile only decides how many jobs share the machine; nothing caps a job's memory. A timeout stops the job's bash, and OpenSSH ends the session's processes when the connection closes.

It needs OpenSSH Server, Git for Windows, and whatever the jobs build with. `ops/windows-worker.ps1 -PublicKey "<the controller's key for it>"`, run once in an elevated PowerShell, makes the account (`cci`, no administrator rights, a random password nobody keeps), its job folder `C:\cci`, and an sshd `Match User` block that accepts only that key; `-Remove` undoes it. Its sshd_config edits sit between marker lines and are checked with `sshd -t` before sshd restarts. Windows OpenSSH hands commands to PowerShell, so the controller sends the script base64-encoded to Git Bash, and the job's bundle by SFTP: PowerShell also reads stdin, and only part of a stream piped through it reaches bash. Nothing on the worker needs changing for that.

```toml
[worker.pc]
host = "cci@<windows-address>"
key = "~/.local/share/vcts-cci/worker/id_ed25519"
os = "windows"
root = "/c/cci"                                  # default; Git Bash path. Needs 30 GB free
bash = 'C:\Program Files\Git\bin\bash.exe'   # default
cpus = 8
memory_gb = 16
```

For an administrator account, OpenSSH reads `C:\ProgramData\ssh\administrators_authorized_keys` instead of the account's own `authorized_keys`, which is one more reason to use an account without those rights.

`cci ci run owner/name [REF]` queues by hand and `cci ci work` runs the queue without telling GitHub. `status`, `logs ID` and `cancel ID` do what they say. `cci ci serve` polls and publishes.

| Kept | Limit |
|---|---|
| Log of one job | 20 MB, then only the end |
| All logs | 30 days, 1 GB |
| Artifact of one job | 500 MB |
| All artifacts | 7 days, 10 GB |
| Build caches on the worker | 2 GB each, 40 GB, least recently used go first |
| Images on the worker | pruned when less than 100 GB is free |
| Container, network, checkout | removed after each job, and swept every ten minutes |

A worker with less than 30 GB free gets no jobs.

### GitHub App

Create it at `https://github.com/settings/apps/new?name=vcts-cci&public=false&webhook_active=false&checks=write&contents=read&metadata=read&pull_requests=write`, generate a private key, install the App on the chosen repositories only, and put the id and key path in the config. Uninstalling it or deleting the key revokes everything. *Pull requests: read and write* is only for the reviewer's comment and whole-pull-request reviews, and *Contents: read and write* only for releases; leave either out and that feature alone stops, with a line in the log or a note on the job.

`ops/cci.service` is a user unit for `cci ci serve`. Copy it to `~/.config/systemd/user/`, then `systemctl --user enable --now cci`. It needs `loginctl enable-linger` to run while you are logged out. For the VM to return after a reboot, run `virsh -c qemu:///system autostart cci-worker` and `virsh -c qemu:///system pool-autostart cci`. To stop everything: `systemctl --user disable --now cci`. The configuration is read at start, so restart the unit after changing `repos`.

### Moving a repository

1. Write its jobs on the controller side and run them by hand until they agree with GitHub on the same commits, including one commit that should fail.
2. Add it to `repos`. Both systems now report. Leave the workflows alone.
3. After about two weeks or twenty commits without a disagreement, move the job file into the repository and change the Linux jobs' trigger to `workflow_dispatch`. Keep the file.
4. To go back, restore the trigger and take the repository out of `repos`.

What stays on GitHub: Windows and macOS builds, ARM, anything with signing or publishing secrets, Pages, scheduled jobs that push commits, and all releases. Public repositories have free hosted runners, so private ones go first.

| Public repository | Linux checks | Notes |
|---|---|---|
| vcts-dsh, anatomiae, upstage-cli, hgit-native, vcts-rayui | run here, see `docs/evaluation.md` | the last three keep Windows, macOS or release jobs on GitHub |
| git-next, hgit, talkfish, Storytime | should move easily | plain test commands, not tried |
| y3, gachaos, atermon, Ten-Till-Dark | movable | need an OCaml or Rust image, WebKit packages or a browser; not tried |
| codyssey-exchange | needs work | wants a Postgres service beside the job |
| VectorSophie.github.io, korean-agent-bench, codyssey-b7-1 | needs work | build or run Docker images inside the job |
| customsay, yisangsay-independent, arspaint | stay | releases, Windows, macOS, snaps, signing |
| VectorSophie | stay | scheduled commits with a write token |
| forks of other projects | stay | upstream's workflows |

### The reviewer as a check

With `review` set, every branch push of a listed repository is reviewed from the commit it shares with its previous head (or with the default branch) and published as a check named `cci / review`. It is always neutral: findings are annotations on the changed lines, and each carries the `cci feedback ID label` command that mutes it. Reviews run one at a time. `cci` still never loads a model: a review waits, up to half a day, until the model answers.

When the pushed commit is the head of an open pull request, the same findings also go on it as one comment, which the next push rewrites. This needs the GitHub App's "Pull requests: read and write" permission; without it the controller logs `no review comment` and the check stands alone. With that permission a pull request is also reviewed whole on every push, from where it left its target branch, so the comment always covers all of it; this costs model time in proportion to the pull request, not the push.

`cci ci review halt` makes reviews wait for the next `cci ci review on`, however long that is and across restarts; a branch pushed several times meanwhile is reviewed once, up to its newest commit. `cci ci review off` stops reviewing: pushes made while it is off are never reviewed, and any that waited are dropped. None of these needs a restart, and a review in progress finishes. If the review model's profile has `unload = "URL"`, `off` and `halt` also send it an empty POST so the model's server gives its GPU back at once, for example `http://HOST:8013/api/models/unload/NAME` on llama-swap.

`lenses = ["", "logic", "failure", "boundary", "contract"]` in a model's table runs one pass per lens over the same code and shows overlapping findings once. It costs that many times the calls.

## Not built

CI has no services beside a job, no Docker inside a job, no matrix and no dependencies between jobs. There is no macOS worker. Releases are drafts that a person publishes. The reviewer's check does not block anything.

There is no timer and no training job. Before nightly training is switched on it needs, at least: a lock and job record as `Store.job` has now, a stop time inside the 00:00 to 06:00 KST window, a GPU reservation through the host's existing queue, a promotion gate on held-out cases, and a rollback that has been exercised.
