# Contributing to Codicil

Thanks for taking a look. A clearer example, a reproducible bug report, or a better explanation is as welcome as a code change.

## Report a problem

Please include the Codicil version, the backend you used, the command you ran, and what you expected to happen. A short reproduction in a disposable Git repository is especially helpful. Before sharing logs or journal entries, remove credentials, private paths, prompts, and project data. For a security issue, contact the maintainers privately before posting details.

## Make a change

Start from `main`. The CLI entry point is `bin/codic`; the implementation is in `lib/codic/`, and tests are in `tests/`. Python 3.11 or later and Git are enough for the offline checks below. You don't need a model provider account or Herdr.

```sh
./bin/codic --version
python3 scripts/demo_pilot.py
python3 tests/test_m0.py
```

For a code change, run the test file closest to the behavior you changed. Many tests are standalone scripts, so you can run them without installing a test framework. For a documentation change, try any command you added in a disposable project and check that links point to the right guide.

In your pull request, describe what changes for a reader or operator, and list the checks you ran. If a setup step needs special hardware, credentials, or an external service, call that out so reviewers know what they can reproduce locally.
