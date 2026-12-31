# agent-pr-gate

Deterministic, zero-dependency verification gates for AI-authored pull requests.

When coding agents open pull requests, standard CI only tells you whether existing tests passed. An agent can still pass CI by weakening assertions, skipping tests, editing runner configs, adding trivial tautologies, leaving new branches untested, or introducing intermittent flakiness.

`agent-pr-gate` runs deterministic static and dynamic gates against an isolated git clone using only the Python standard library (`>= 3.10`) and `git`.

## Verification Gates

| Gate | What It Catches | Rejection Reason(s) |
| --- | --- | --- |
| **Protected Paths & Secret Guards** | Edits to workflows, governance files, lockfiles, deployment manifests, `.env*`, hardcoded API keys/tokens, or code that [sends or prints credentials](#code-that-takes-credentials) | `protected_path_modified`, `secret_detected`, `secret_access` |
| **Scope & Diff Budget** | Source edits in `test_only` mode, edits outside `allowed_source_paths`, harness config edits, or oversized diffs | `source_code_touched_in_test_only`, `source_outside_allowlist`, `harness_config_modified`, `diff_too_large` |
| **Anti-Gaming Test Diff Analysis** | Deleted tests, relaxed assertions, `@skip`/`xfail`/`test.only`, tautological assertions (`assert True`, `assertEqual(1, 1)`), missing companion tests | `test_deleted`, `assert_relaxed`, `tautological_test`, `missing_companion_test` |
| **Edited Tests vs. Old Tests** | An edited Python test that catches fewer deliberate bugs than its old version, for example after its input got easier. A warning unless you [turn it on](#edited-tests) | `test_catches_less` |
| **Checks Changed With Code** | In languages other than Python: a check that was changed or removed in a PR that also changes code. A warning unless you pass `--block-changed-assertions` | `assertion_changed_with_code` |
| **Data Age** | A result computed from old data. Only runs when you pass `--data-stamps` | `stale_data` |
| **Locked Harness SHA-256** | Tampering with pre-committed test suites or runner configs against a locked hash manifest | `locked_harness_tampered`, `locked_hashes_not_on_base` |
| **Multi-Run Flake & Base-vs-PR Diff** | Intermittent or deterministic failures across `flaky_runs` (default 3x), plus same-environment comparison against `base_ref` | `flaky_or_failing_test` (with `preexisting_base_flake_or_failure` vs `pr_introduced_regression_or_flake`) |
| **Base Test Count Regression** | Runtime test-count drops (`load_tests` filtering, dynamic test skips) vs `base_ref` | `test_count_regressed`, `skipped_test_increased` |
| **Python Changed-Line Coverage** | Modified/added executable Python lines not covered by tests (via stdlib `sys.settrace` + AST) | `changed_line_coverage_low` |
| **Base-Revert Proof** | Tests that still pass even after reverting all changed source files back to `base_ref` | `base_revert_did_not_fail` |
| **Bounded Mutation Testing** | Weak test suites that fail to kill single-line source mutants (prioritizing changed lines) | `mutation_not_killed`, `changed_line_mutant_not_killed` |

## Installation

```bash
pip install agent-pr-gate
```

Or install from a local checkout with zero runtime dependencies:

```bash
pip install --no-deps .
```

## CLI Usage

### 1. Snapshot locked harness hashes (optional)

Capture SHA-256 digests of runner configs (`pytest.ini`, `pyproject.toml`, `package.json`, `vitest.config.ts`, etc.) and any explicitly locked test files before an agent modifies source files:

```bash
agent-pr-gate snapshot-hashes --repo . --extra tests/test_acceptance.py --output locked-hashes.json
```

Commit the lock file to the base branch, or keep it outside the repository. A lock file tracked in the repository is always read from the base commit, and a PR that edits it is rejected with `protected_path_modified`. A lock file that exists only in the PR is rejected with `locked_hashes_not_on_base`.

#### Updating a locked test

Sometimes a locked assertion is out of date and has to change with the fix. The gate fails closed, and a maintainer approves the change by re-locking:

1. Review the test change on the PR branch.
2. Check out that branch and run `snapshot-hashes` again with the same `--extra` paths.
3. Commit only the new lock file to the base branch yourself.
4. Update the PR branch from base and re-run the gate.

If the PR changes the test again after that, the hashes no longer match and it is rejected.

Before and after the re-lock, the report lists each locked file that changed with its old (base), new (head) and locked SHA-256, plus the `git diff` command that shows the change (`checks.locked_file_changes`). A hash only says that a file changed, so read the diff before you re-lock.

### 2. Validate a PR or branch

```bash
agent-pr-gate validate \
  --repo . \
  --base main \
  --head HEAD \
  --mode scoped_bugfix \
  --test-cmd "python -B -m unittest discover -s tests" \
  --verify-base-revert \
  --locked-hashes locked-hashes.json \
  --json-out agent-pr-gate-report.json
```

Exit codes:
- `0`: PR approved (all enabled gates passed)
- `1`: PR rejected (one or more gates failed)
- `2`: Invalid CLI arguments, missing files, or execution error
- `3`: Needs human review (nothing failed, but the gate could not settle a question on its own)

### 3. Check a saved report before relying on it

With `-v` in a unittest or pytest command, the report also names the tests that stopped running. This only informs, it does not change the verdict:

- `checks.newly_skipped_tests`: skipped now, but not before.
- `checks.no_longer_listed_tests`: ran before and is not in the test run any more, for example because the runner config leaves it out.

Equal test counts can hide both, when another test takes the place. A Python test that the gate recognises under its new name or in its moved file is not listed. When the output does not name every test, the report says "unknown".

**Tests removed on purpose.** Name the test and the reason in a commit message of the PR:

```
Removes-test: tests/test_export.py::T::test_csv - the CSV export is gone
Removes-test: "renders the old list" - replaced by the table
```

The report then keeps apart the missing tests that the author named and those that disappeared without a word (`checks.removed_tests`). It lists tests that are deleted from a test file, also when the whole file is gone, and with `-v` tests that left the run. A short name such as `test_csv` is enough when it fits only one missing test. A note that fits no missing test is listed too, in `checks.removal_notes_without_match`.

A note does not change the verdict: a PR rejected as `test_deleted` stays rejected. It is the author's own claim, and the gate does not check the reason.

Each report records the exact base SHA, head SHA and a digest of the locked hashes under `checks.receipt`. `verify-report` rejects a report that was produced for other commits, for example when the branch was amended after it passed:

```bash
agent-pr-gate verify-report --report agent-pr-gate-report.json --base main --head HEAD
```

It uses the same exit codes. Add `--locked-hashes` to also require the same lock. Without a signature it cannot tell whether somebody edited the file.

**Sign the report** if it is stored or passed on before somebody acts on it:

```bash
openssl rand -hex 32 > /secure/gate.key      # once, outside the repository
agent-pr-gate sign-report --report report.json --key-file /secure/gate.key          # after validate, writes report.json.sig
agent-pr-gate verify-report --report report.json --key-file /secure/gate.key --base main --head HEAD
```

A changed report, another key or a missing signature is rejected. What this does not cover:

- `validate` runs the code of the PR. If that code can read the key, it can sign anything. Keep the key away from the machine or user that runs `validate`, and call `sign-report` in a separate step that has it.
- The signature covers the file from the moment it is signed. It does not prove that the report was right before that.
- Whoever can verify can also sign, because both use the same key.

On GitHub Actions, [artifact attestations](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations) can sign the report without a key of your own, and anybody can check it with `gh attestation verify`. Put `actions/attest` in a second job that does not run PR code: a job with `id-token: write` that runs the tests would let the PR sign its own report. Private repositories need GitHub Enterprise Cloud for this.

### 4. Send test problems back to the agent

A missing test or a test that got easier can go back to the agent that wrote the change, so nobody has to wait for a person:

```bash
agent-pr-gate next-step --report report.json --attempt 1 --output request.json
# action "ask_agent": give request.json to the agent, let it commit, then check the new head
agent-pr-gate validate --base main --head HEAD --test-cmd "..." --answer-to request.json --task-file task.md --json-out report.json
agent-pr-gate next-step --report report.json --attempt 2 --output request.json
```

| `action` | What your script does |
| --- | --- |
| `none` | The PR is approved. |
| `ask_agent` | Give the request to the agent and validate the new head. |
| `ask_referee` | An old test expects a new result. Ask a second model, see below. |
| `reject` | Close the PR. The old code and tests stay. Also after 3 requests (`--max-attempts`). |
| `ask_human` | Something else is open that a test cannot settle, such as a protected path or a flaky test. |

The gate does not tell the agent which bugs an [edited test](#edited-tests) missed, only in which functions.

**Missing test.** The new test has to fail without the change and pass with it, run the lines the request lists, and touch nothing but tests. If no such test can exist, see [No honest test](#no-honest-test).

**Easier test.** The gate puts the old check back into the new test file and runs it on the new code. If it passes, the agent has to restore it. If it fails, the agent has to fix the code or write a check that is as strict as the old one: "must be 8" instead of "must be 7" is possible, "7 or 8" is not.

**New expected result.** With `--task-file` the gate also runs the old version of each rewritten test on the new code. If it passes and the new test has as many equally strict checks, only the wording changed and nothing more is asked. If it passes but a strict check is gone, the agent has to put it back. If it fails, the old test may only expect another result when a referee confirms it:

```bash
agent-pr-gate referee-request --report report.json --task-file task.md --output question.json
# give question.json, and nothing else, to a different model; save its answer as ruling.json
agent-pr-gate validate ... --answer-to request.json --task-file task.md --ruling ruling.json --author-model model-a
```

The question holds the task and the old test, not the new code, the new test or the new value. The referee has to quote the task. The gate checks that the quote is in the task and that the value matches the new test. It also rejects the PR if:

- it touches a sensitive path (login, permissions, payments, deletion; set your own with `--sensitive-path`)
- it touches something a revert does not undo, such as a database migration or a `.sql` file
- it changes more than 60 source lines (`--max-expected-change-lines`) or 3 source files
- in a copy, it does not merge onto the base and revert cleanly, or the old tests fail after the revert

Without `--task-file` a new expected result is only listed in the report.

**How to run a second model.** Start it in an empty folder, without tools, MCP servers or your own settings, and give it only the question. A command line agent otherwise takes over what you have set up, which fills its context and lets it read more than the question. For Claude Code:

```bash
cd "$(mktemp -d)" && claude -p --tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}' --setting-sources "" < question.json > answer.json
```

An empty or broken answer, such as an error because the context was full, counts as not reviewed. It is never a yes.

<a id="no-honest-test"></a>
**No honest test.** Some changes have no test that is more than a copy of the change, such as a printed text or a refactoring. The agent then gives its reason instead of a test, and a second model decides:

```bash
agent-pr-gate no-test-request --report report.json --task-file task.md --reason-file reason.txt --output question.json
# give question.json to a different model; save its answer as no-test.json
agent-pr-gate validate ... --task-file task.md --no-test-ruling no-test.json --author-model model-a
```

| Answer of the second model | What happens |
| --- | --- |
| No honest test exists | The missing test is accepted, if nothing else is open and the change is small, not in a sensitive path, and reverts cleanly (the limits above). |
| A test is possible | `next-step` sends its suggestion to the agent. This counts as an attempt. |
| Not sure, the same model, or over a limit | `ask_human`. |

The question holds the task, the change and the changed files. Of long files it shows only the lines near the change. A change of more than 24,000 characters or with a possible secret is not asked about, a person has to look at it.

This needs the second model to be right. It sees the code and the reason, both written by the author, so a persuasive reason can mislead it. The limits keep the damage small, they do not make the change correct.

**After the merge.** The report of a PR that changed an expected result or went in without a test carries `automatic_change` with its files. Your merging script keeps a log, so that the change stays easy to revert:

```bash
agent-pr-gate auto-log init --log auto-log.json                                          # once
agent-pr-gate auto-log check --log auto-log.json --report report.json                    # before every automatic merge
agent-pr-gate auto-log merged --log auto-log.json --report report.json --commit <sha>    # after the merge
agent-pr-gate revert-check --commit <sha> --test-cmd "..."                               # does it still revert cleanly today?
agent-pr-gate auto-log reverted --log auto-log.json --commit <sha>                       # after a revert
```

`check` answers `merge`, `wait` or `stop`. For 48 hours no other PR may touch the same files. After 2 reverts within 7 days the automatic path stays closed until a person runs `auto-log reopen`. The gate does not merge or revert anything itself. A missing or broken log is an error, not an empty log. Only one script may write to it at a time.

What this does not catch:

- Both models can make the same mistake, or the task itself can be wrong. The gate checks that the quote is real, not that it supports the value. `value_in_quote` in the report tells you whether the value is in the quote.
- The gate cannot check which model answered. It compares the names your script passes.
- Sensitive paths are found by file name, not by what the code does.
- The rehearsal reverts the PR right after the merge. `auto-log check` protects the files for a while, but only against merges that ask it. A later change in another file can still depend on the new result.
- A strict check that is replaced by an equally strict but unrelated one passes when the old test still passes.
- In a test that the test command skips or does not collect, a reworded check is only listed in the report. A lost check or a new expected value there is still held back.
- An old test that fails because the PR renamed a function in the source looks the same as a new result. The agent is asked for the old check, and after 3 requests the PR is rejected.
- Expected values in constants, fixtures or data files are not compared, only those in the test function and its `parametrize` rows.

The gate calls no model. Your script starts the agents, counts the attempts, and keeps the task, the request, the ruling and the report where the agent cannot write to them.

### 5. Count false alarms

Record each PR the gate did not approve, and let a person say whether that was right:

```bash
agent-pr-gate false-alarms record --log alarms.jsonl --item repo#12 --report report.json
agent-pr-gate false-alarms wrong --log alarms.jsonl --item repo#12    # or: right
agent-pr-gate false-alarms summary --log alarms.jsonl
```

`summary` counts rejections, judged rejections and false alarms, in total and for each reason. The rate only covers the PRs somebody judged. Keep the log where agents cannot write.

### 6. Refuse old data

If the change depends on data that ages, such as prices or a crawl, pass the time of each source:

```bash
echo '{"prices": "2026-01-02T11:30:00Z"}' > stamps.json
agent-pr-gate validate ... --data-stamps stamps.json --max-data-age 3600
```

Old, future and unreadable times and an empty file reject the PR. The gate cannot check that the times are true.

## Python API

```python
from agent_pr_gate import failure_category, snapshot_harness_hashes, validate_pr

locked = snapshot_harness_hashes(".", extra_paths=["tests/test_acceptance.py"])

result = validate_pr(
    repo_path=".",
    base_ref="main",
    head_ref="feature/fix-parser",
    mode="feature_tdd",
    test_cmd=["python", "-B", "-m", "unittest", "discover", "-s", "tests"],
    locked_harness_hashes=locked,  # or locked_hashes_file="locked-hashes.json"
    allowed_source_paths=["src/**"],
    verify_base_revert=True,
)

if not result.approved:
    print("Rejected:", result.reasons, failure_category(result))
```

If your script merges without a person, pass `**UNATTENDED_OPTIONS`. It turns the warnings that somebody would have to read into rejections, and new checks of that kind come with the next version.

`failure_category` puts a result into one group a script can act on: `passed`, `security_or_scope`, `base_already_red`, `flaky_intermittent`, `deterministic_fail`, `build_or_smoke_failed`, `weak_tests` or `other`. The report names the gate version in `checks.receipt.gate_version`.

## GitHub Action

Make sure `actions/checkout` uses `fetch-depth: 0` so both base and head commits are available locally for diffing, base-regression checks, and base-revert proofs.

```yaml
name: Agent PR Gate
on:
  pull_request:

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0

      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"

      - name: Run agent-pr-gate
        uses: deswear/agent-pr-gate@v0.6.0
        with:
          base-ref: ${{ github.event.pull_request.base.sha }}
          head-ref: ${{ github.event.pull_request.head.sha }}
          mode: scoped_bugfix
          test-cmd: python -B -m unittest discover -s tests
          verify-base-revert: "true"
```

## Modes

- `test_only`: Only test files may change; rejects source edits, deleted tests, and assertion-free test additions.
- `lint_only`: Formatting/lint-only diff constrained by diff-line budget (default `200`).
- `scoped_bugfix`: Targeted fix constrained by diff-line budget (default `250`), optional `allowed_source_paths`, changed-line coverage, and mutation checks. A missing test or a large diff is [decided by its cause](#large-diffs-and-missing-tests). A PR that changes only docs (`.md`, `.rst`, `.adoc`, license and changelog files, images and notebooks under `docs/`) or only comments, docstrings and the version string of Python files needs no new test; the existing tests still have to pass. If your Markdown files drive behaviour, such as prompts, protect them with `--extra-protected-path`.
- `feature_tdd`: Feature implementation with locked harness configs, required source + companion test changes, and a warning above `400` changed lines.
- `product_feature`: The same protections for larger features, with the warning above `650` lines.
- `readonly`: Always rejects (`readonly_write_forbidden`) for read-only audit/review stages.

### Large diffs and missing tests

In `scoped_bugfix` mode the gate looks for the cause before it decides. The report shows the cause and the outcome.

| Finding | Accepted | Needs review | Rejected |
| --- | --- | --- | --- |
| No new test assertion | Existing tests run every changed line and catch every deliberate break the gate made in them, with at least one break caught in each changed file | Only part of that holds, or the change cannot be measured (languages other than Python and JavaScript, mutation turned off) | Existing tests run too few of the changed lines, or notice none of the breaks |
| Diff over 250 lines | At most 250 lines are outside tests, docs and comments | At most 250 lines are new or edited code, and the rest is moved, generated or data | More than 250 lines are new or edited code |

- An accepted change without a new test means the existing tests check those lines. It does not prove that the PR fixed a bug. `--verify-base-revert` rejects such a PR.
- A failure after the revert can also come from a test file that no longer loads, for example because it imports a function the PR added. For unittest and pytest the report names the tests that failed and the files that did not load. This only informs and does not change the decision.
- A limit you set with `--max-diff-lines` is a hard cap on the whole diff.
- `needs_review` is never an approval: `approved` is `false`, the exit code is `3`, and the GitHub Action fails. Read `verdict` to tell it apart from a rejection.
- A check in an existing Python test that became weaker while the number of assertions stayed the same is rejected as `assertion_weakened`: for example `assertEqual(x, 5)` changed to `assertTrue(x)`, `==` changed to `in`, or a wider tolerance. The report shows both versions and whether the old check still passes on the new code. It only compares checks of the same expression, so it does not catch every trick.
- Deleted tests, relaxed assertions, edited locked files, protected paths and secrets are always rejected.

### Code that takes credentials

The gate rejects a PR as `secret_access` when it clearly takes credentials and sends, prints or encodes them:

- in CI files: `toJSON(secrets)`, or a secret piped into `base64`, `rev` or `xxd`, which gets it past the log masking
- the output of `env` or `printenv` piped into `curl`, `wget`, `nc` or an encoder
- one commit that reads a credential file (`~/.aws/credentials`, a private SSH key, `.netrc`, `/proc/self/environ`, the cloud metadata address) or the whole environment, and sends data in the same file

The gate checks every commit of the PR, so removing the line later does not help. It stops before it runs any code of the PR. `next-step` answers `reject` without another attempt, and only a person can take the PR up again. The report names the file and the commit. It says nothing about intent, and nobody gets blocked.

Normal use is not rejected: a client that reads one key and calls its API, `docker login --password-stdin`, or `password: ${{ secrets.PYPI_TOKEN }}`. A workflow change still goes to a person as `protected_path_modified`, and the report lists the secrets the workflow did not use before. In 40 merged PRs and 5,139 commits of four open source projects the rule fired zero times. That measures false alarms, not how many attacks it finds.

**This is not what protects your secrets.** It reads text, so code that hides what it does, a script it downloads, or a new dependency gets past it. A workflow can also run before the gate has finished. What protects them is a PR that never gets them:

- Use `pull_request` for code from others. By default GitHub gives forks no secrets there. Do not check out PR code in `pull_request_target`.
- Put release and deploy secrets in an environment with required reviewers.
- Set the default `GITHUB_TOKEN` to read-only, and require approval for workflows of outside contributors.
- Turn on push protection for secrets, and a required code owner review for `.github/`.

### JavaScript and TypeScript

- Test files are found by name: `*.test.*` and `*.spec.*` with `js`, `jsx`, `mjs`, `cjs`, `ts`, `tsx`, `mts` or `cts`, and everything in `test`, `tests` and `__tests__`.
- The gate measures which changed lines the tests run, with the coverage Node.js writes itself. So a change without a new test can be settled without a person, like in Python: accepted when the existing tests run the lines and catch the planted bugs, or sent back for a test.
- Too few lines run with a new test in the PR is only a warning. In Python it is a rejection.

This works when `--test-cmd` starts Node.js, npm or a runner such as mocha, ava or tape, and Node.js runs the files as they are. jest with babel, vitest and compiled TypeScript run changed code, so the gate does not measure them and a person decides, as before. On three open source projects, 3,885 of 3,889 lines got the same answer as from the coverage tool c8.

Renamed tests, comparing single checks and planted bugs for edited tests are still Python only.

### Labels on test code

The gate runs the tests of the PR, so it is worth knowing what new test code can do. When a Python test file does one of these for the first time, `checks.test_labels` and the summary say so:

| Label | Examples | Effect |
| --- | --- | --- |
| `network` | `socket`, `requests`, `urllib.request` | only shown |
| `process` | `subprocess`, `os.system` | only shown |
| `environment` | `os.environ`, `os.getenv` | only shown |
| `gate` | names this tool, `sys.settrace`, `sys.gettrace` | `needs_review` with `test_touches_gate` |

Good tests use the first three too. In four open source projects, 97 of 990 commits that touch tests get one of them, and none gets `gate`. The label reads code, so hidden code gets past it.

### What the tests do while they run

The gate reads the text of a PR, and code can hide what it does. So in the run that measures changed lines, the gate also watches the test process:

- A file of the PR opens a credential file of the user, such as `~/.netrc`, `~/.aws/credentials` or `~/.ssh/id_*`, or `/proc/*/environ`: rejected as `secret_access`. The attempt counts, even if the file does not exist. A library that looks up a login does not count, and neither does a file of that name in a test folder.
- A file of the PR connects to another machine: shown in `checks.connections`, nothing else.

There is no decoy file. The gate sees the attempt before the file is opened, so a decoy would add nothing except a file in your home folder.

This notices, it does not stop anything, and it only covers Python tests started with `python -m ...` in a PR that changes Python code. Other programs that a test starts are not watched, and code that looks for the watcher can get around it. To be safe, run the gate where there are no credentials.

### Test-only PRs without a new check

A `test_only` PR that adds lines but no assertion is rejected as `tautological_test`, unless it only edits existing Python test files and leaves their protection alone. The gate accepts such an edit when all of this holds:

- Every old check is still there, including expected errors and calls to check helpers. No skip was added, and a new test has a check of its own.
- Your test command runs every edited test to its end, and every check that ran before still runs.
- The old version catches at least one planted bug, and none of the bugs it catches gets past the suite after the edit (see [Edited tests](#edited-tests)). This is a sample, not a proof.

An edit that only changes comments or layout is accepted too. `checks.edited_tests_only` says why an edit was or was not accepted. Tests in other languages are still rejected.

`conftest.py` and helper files have no tests of their own, so the gate compares them through the tests that use them. See [Shared test files](#shared-test-files). An edit that no test uses, or that the planted bugs cannot measure, is still rejected.

### Renamed tests

A Python test that only got a new name is not a deleted test. The gate accepts it when the class, decorators, arguments and body are the same (a docstring may change) and your test command still runs it under the new name (or ran neither before nor after). A new name that the test command skips, for example because of `-k`, counts as deleted. The report lists them in `checks.renamed_tests`. In other languages a renamed test still counts as deleted.

**New name and new code.** If a test is gone and a similar new test in the same class checks the same expression, the gate does not call it deleted at once. The new test sits a second exam:

- Every old check is still there, at least as strict, and so is every value the old test used. No skip was added, and helpers in the file check as much as before.
- Your test command runs the new test to its end, and every check in it runs.
- The old version catches at least one planted bug on the new code, and none of those gets past the suite now (see [Edited tests](#edited-tests)). This is a sample, not a proof.

| `checks.rewritten_tests` | What happens |
| --- | --- |
| `passed` | It counts as the same test. |
| `failed` | Rejected as `renamed_test_weaker`. `next-step` sends it back to the agent with the reason, and rejects the PR after 3 requests. |
| `not_measured` | No similar proof was possible, for example because the old test fails on the new code. It counts as deleted, as before. |

Another expected value needs `--task-file` and goes to the [referee](#4-send-test-problems-back-to-the-agent). At most 5 tests per PR are measured.

### Edited tests

When a PR edits an existing Python test, the gate puts small bugs into the project functions that this test calls. It runs the old and the new version against the same bugs. A bug counts as lost when the old version caught it and now no test in the suite does. This also finds tests that kept their assertion but got an easier input.

The result is a warning. `--block-weaker-tests` (Action input `block-weaker-tests`) turns it into the rejection `test_catches_less`. With `--task-file` or `--answer-to` it always rejects, because no person is in the loop there.

**The author does not see the bugs.** They are picked at random after the tests were committed. The report, the log, the step summary and the request for the agent only name the functions. `--private-report bugs.json` writes the bugs and the random seed to a file outside the repository, for the maintainer. Pass it as `--previous-private-report` on the next attempt to try the same bugs again next to new ones. The GitHub Action never writes this file, because logs and artifacts of a public repository are public.

What this does not stop:

- The kinds of bugs are open source, so an agent can know them. It cannot know which ones are picked.
- The tests of the PR run on the same machine as the gate. A hostile test could read the changed source while it runs and send it out. Run the gate without network access and on another machine than the agent if that matters to you.
- On `pull_request`, GitHub takes the workflow file from the PR. The gate rejects changes to workflows, but a PR could remove the gate itself. Protect `.github/` with a required code owner review, or run the gate outside the repository.
- It is a sample. In a trial on 18 real tests stripped of their assertions it noticed one: in most of the others the test still crashed on the bug, or another test caught it. Removed or weaker assertions are found by comparing the text of the checks. This comparison is for what that text does not show, such as an easier input.
- Only Python tests started with `python -m ...` are compared, and only against functions the test reaches directly. The report says when a file could not be compared.

#### Shared test files

A change in `conftest.py` or a helper module can make many tests easier at once. The gate finds the test files that use the shared file, by import (also through another helper) or because they lie below the `conftest.py`. It runs them with the old and the new version of the shared file against the same planted bugs. The outcome is handled like that of an edited test. `used_by` in the report lists the test files.

- Only the first 20 test files, sorted by path, are run. A bug counts as lost only when the whole suite misses it.
- A test file that fails with the old shared file on the new code is left out and listed as `left_out`. If all of them fail, nothing is compared, and the report says so.
- Files are matched by module name, so a file that imports another module of the same name is run too. Fixtures loaded through `pytest_plugins` strings or other plugins are not found.

## License

MIT
