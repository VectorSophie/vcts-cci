# vcts-cci

Cucked Continuous Integration: a self-hosted code reviewer that runs on models you already have.

`cci` takes a git change, adds the definitions and callers the change touches, asks a model for defects, and then tries to throw the answers away. A finding is shown only if the code it quotes exists, it lands on a changed line, and a second pass over the same code agrees. Anything the model did not get to see is listed.

Expect it to miss most problems. On 25 real pull requests from an external benchmark it found about 7% of the confirmed issues with Qwen4, and roughly three quarters of what it did report was worth reading. A clean result does not mean the change is fine. See [docs/evaluation.md](docs/evaluation.md).

Run by hand, the reviewer prints. Run by the CI controller, it can also put its findings on each push as a neutral check and as one comment on the pull request. It never blocks a merge or edits code.

`cci ci` is the other half: it runs a repository's builds and tests in throwaway containers on a VM you own and can report them to GitHub as check runs, without Actions. Running jobs works. Reporting works too, on nine repositories as of 2027-01-01. See [docs/operations.md](docs/operations.md).

## Use

```bash
uv tool install -e .          # or: PYTHONPATH=src python3 -m vcts_cci.cli
cci review                    # everything uncommitted
cci review --staged
cci review main...HEAD
cci pr owner/repo#12          # dry run: prints the review payload, sends nothing
cci feedback 22 false_positive --note "the toggle is meant to use the old value"
cci status                    # disk, memory, artifacts, running jobs
cci gc                        # list what can go; --apply removes it
cci ci run owner/repo main    # queue that commit's jobs by hand
cci ci work                   # run the queue; publishes nothing
cci ci status
cci ci review halt           # pushes wait for `cci ci review on`; `off` skips them. Both free the model's GPU
```

Python 3.12 or newer, git, and `gh` for pull requests. No Python dependencies.

## Models

Models are named in `~/.config/vcts-cci/config.toml`. `general`, `reviewer-general` and `reviewer-personal` are the intended names; only `general` exists so far.

```toml
[limits]
max_gb = 8          # everything under ~/.local/share/vcts-cci
reserve_gb = 10     # never let the disk drop below this

[models.general]    # an OpenAI-compatible server on another machine, reached through ssh
model = "Qwen4-35B-A3B"
ssh = "user@gpu-host"
remote_port = 8014
budget = 16000      # context tokens per call

[models.local]      # llama-server, started for the review and stopped after it
gguf = "~/.local/share/vcts-cci/models/Qwen3.5-2B-Q4_K_M.gguf"
server = "~/llama.cpp/llama-server"
args = ["-t", "4"]
budget = 4000
```

House rules go in `.cci/rules.md` in a repository, or in `rules.md` next to the config file, and are used with `-c rules`.

## How good is it

With Qwen4-35B-A3B it finds 44 of 45 planted bugs in small synthetic changes with no false alarms. On real code it is worse. It recognised 15 of 34 old bugs when their fixes were reversed, and three findings it raised across eight repositories' recent commits were all wrong. [docs/evaluation.md](docs/evaluation.md) has the numbers.

- [Research](docs/research.md)
- [Architecture](docs/architecture.md)
- [Evaluation](docs/evaluation.md)
- [Operations](docs/operations.md)
- [Contributing](CONTRIBUTING.md)

MIT licensed.
