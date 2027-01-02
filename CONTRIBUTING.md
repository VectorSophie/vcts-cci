# Contributing

## Set up and run

You need Python 3.12 or newer (`requires-python = ">=3.12"`, no upper bound), git, and the OpenSSH client (`ssh`), which one test starts. There are no Python dependencies and nothing to install for the tests.

```bash
PYTHONPATH=src python3 -m vcts_cci.cli --help   # run from the checkout
uv tool install -e .                            # or install the `cci` command, as in the README
```

## Test

```bash
python3 -m unittest discover tests    # 49 tests, no network, no model
python3 -m unittest discover data     # 5 tests for the data-pilot scripts
```

Run them from the repository root. Known behaviour at b0147e7:

- Without `ssh` on `PATH`, `test_server_failure_is_an_error_not_a_clean_review` errors with `FileNotFoundError: 'ssh'`; everything else passes.
- `test_ci.Features.test_a_pull_request_is_reviewed_whole_and_off_makes_reviews_wait` depends on timing and fails now and then on a busy machine (`seen.wait(5)` times out). Run the suite again before looking for a cause.

Checked on Ubuntu 24.04 with Python 3.12.3 and 3.13.18 (git 2.43.0, OpenSSH 9.6p1).

No formatter or linter is configured or run by CI; follow the style of the surrounding code.

## Checks on pull requests

There are no GitHub Actions workflows. Jobs run on the project's own controller (`cci ci`, see [docs/operations.md](docs/operations.md)), which reports them through its GitHub App:

- **`cci / tests`** must pass. The controller polls the branches of this repository and runs it on the new head of each pushed branch, in a container on the project's worker; its published logs show the unit suite above running under Python 3.12. Its job is defined in the controller's own job file for this repository (`~/.config/vcts-cci/ci/VectorSophie__vcts-cci.toml` on the controller), not in the repository: there is no `.cci/ci.toml` here. Pull requests from forks are not run automatically; the maintainer can queue one by hand after reading it.
- **`cci / review`** is the reviewer's own advisory check. It is always neutral and never blocks a merge.

## Proposing a change

Work on a branch and open a pull request against `master`. Describe what changed and how you tested it. The maintainer reviews pull requests and merges them; there is no other reviewer.

Commits made with a coding agent end with an `Assisted-by: <tool>` trailer; do not add `Co-authored-by` lines for tools.

Contributions are accepted under the repository's licence, MIT.
