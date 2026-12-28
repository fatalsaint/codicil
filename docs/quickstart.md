# Quick start

If you want to see the ticket lifecycle before configuring a model, run the [offline demo](../README.md#try-it-locally) first. For real work, use a Git repository with at least one commit, Python 3.11 or later, Herdr, and a supported coding agent such as OpenCode. Make sure the agent can already run the models you intend to use.

## Install and initialize

From your Codicil checkout, install into an environment you can keep active while you work:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
codic --version
```

In the Git project you want Codicil to work on, run:

```sh
codic init
```

Add `.codic/` to your project's `.gitignore`. `codic init` creates starter files if they're missing and leaves existing files alone. Edit `SPEC.md` to explain the outcome, which files or behavior should stay unchanged, and how someone can tell it's done. A small change with one repeatable check is a good first job.

## Choose the lifecycle

New projects start in generic **declared** mode: a ticket moves `proposed ->
active -> done` with no gates until you declare them. Decide which gates you
want before wiring up agents:

- **No gates** (the default): leave `[preconditions] mode = "declared"` with no
  rules. Good for a first run or a project that trusts its agents to just
  finish work.
- **A review/approval/integration pipeline**: either set `mode = "v2-compat"`
  to get the classic V2 gates, or copy a policy pack into `.codic/`
  (`packs/ninox/policy.toml` and `packs/ninox/capacity.toml` reproduce
  qualification + independent review + approval + scope check + integration),
  or declare your own `[[preconditions.rule]]` entries. See the
  [configuration reference](configuration.md#preconditions-and-policy-packs).

The rest of this guide assumes you want the review/approval pipeline, so the
reviewer and approver roles below matter. In no-gates mode you can skip them.

## Choose the agents and checks

Open `.codic/capacity.toml` and adapt the commented example. Set the model route and launcher for the implementer, reviewer, and approver. The names in `[roles.*].models` refer to entries in `[models.*]`. Each real model needs an `agent_model` value that its coding agent accepts. Configure an integrator if you're using objective acceptance gates.

If a role model is missing its model route or launcher, Codicil refuses to
start with the Herdr backend rather than substituting a simulated agent.

Keep the first run small. Set `[integration].branch` to your project's target branch and set `gates` to a command that's already green on that branch. Codicil runs integration gates on the proposed merged tree. Choose models you can use within your budget. Metered models need explicit spending authority; see the [configuration reference](configuration.md).

Start a dedicated Herdr server in another terminal:

```sh
herdr --session codic-demo server
```

Set `backend = "herdr"` and `herdr_session = "codic-demo"` under `[harness]` in `capacity.toml`. Using a dedicated session keeps your everyday terminal panes separate from the project.

## Review the plan, then start

```sh
codic boot --from SPEC.md --backend herdr --no-run
codic board
```

`--no-run` still runs the planner and applies its proposals. It doesn't start the runner. Review the resulting tickets and adjust their scope or checks before starting work:

```sh
codic run --backend herdr
```

That command stays in the foreground. In another terminal, from the same project and environment, use `codic status`, `codic agents`, and `codic blockers` to see what's happening. Press Ctrl-C to stop the foreground runner. Use `codic runner status` and `codic runner stop` for a background runner started by `codic boot` without `--no-run`.

If the run stalls, see [Operating Codicil](operations.md). If you're bringing over a Codicil 1 installation, use the [migration guide](migration.md) instead of initializing over the old state.
