# Moving from Codicil 1 to Codicil 2

Codicil 2 is the version on `main`. It uses an event journal instead of the old queue files. Checking out `main` doesn't convert an existing installation.

## Preview the import

Stop the old runner and keep a backup of its `.codic` directory. Use a separate destination in your managed Git repository, and keep that destination out of version control. Don't run `codic init` there before applying the import if you want the importer to supply its own capacity and policy files.

```sh
codic --codic .codic-v2 migrate --legacy /path/to/old/.codic
```

Without `--apply`, Codicil prints a report and does not write the import. Look for skipped tickets, dropped dependencies, unsupported roles, and model or provider assumptions. In particular, confirm the generated cost classes before running real agents.

## Apply and review

```sh
codic --codic .codic-v2 migrate --legacy /path/to/old/.codic --apply
codic --codic .codic-v2 board
```

The importer reads the old installation without changing it. It maps open tickets to proposed tickets and preserves their scope and acceptance criteria. Completed tickets stay in the old installation; Codicil 2 does not treat a legacy status as evidence of an accepted merge. Old runs, evidence, and dispatch state stay behind too. If a held or blocked ticket should remain on hold, hold it again before you start the new runner.

The importer maps the old agent settings where it can and imports the current laws as guidance for agents. It does not overwrite existing capacity, policy, or law files unless you pass `--force`. Keep the old state until you've checked the new board and reviewed your [configuration](configuration.md). Use the destination path explicitly in future commands if it isn't `.codic`.

If you have a ticket export instead of an installation, see `codic migrate --help` for `--from`.
