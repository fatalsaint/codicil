# Codicil

Codicil helps you run a team of coding agents on a Git project. You describe what you want to build in a specification or a ticket. Codicil gives each implementation its own Git worktree, sends the result through independent review and approval, and checks the proposed merge before publishing it.

You don't have to keep track of which agent was doing what. Codicil records tickets, decisions, and work in progress in a local event journal and reads it back when the runner restarts.

## Try it locally

You'll need Python 3.11 or later and Git. This demo needs no API keys, model downloads, or terminal backend:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil
python3 scripts/demo_pilot.py
```

The demo creates a temporary project, runs a few tickets through simulated implementation, review, and merge, then removes the temporary files. It doesn't operate on the repository you cloned.

Ready to try it on your own project? Follow the [quick start](docs/quickstart.md). For real work, you'll also need Herdr, a supported coding agent CLI, and models you can access.

## How it works

```mermaid
flowchart LR
    A[Specification or ticket] --> B[Implementation in a Git worktree]
    B --> C[Independent review]
    C --> D[Approval]
    D --> E[Integration checks]
    E --> F[Merge and mark done]
```

Start with one small ticket and a check you can run locally. You can inspect progress with `codic board`, see what needs your attention with `codic blockers`, or follow an agent with `codic watch <name>`.

Codicil is designed for a single controller on one host. Git worktrees separate changes, but don't sandbox agent processes. Run agents only where you're comfortable granting them shell access. For device hooks and workers that need query access without journal access, see the [deployment guide](deploy/README.md).

## Documentation

| If you want to… | Start here |
|---|---|
| Run Codicil on a new project | [Quick start](docs/quickstart.md) |
| Look up model, resource, policy, or budget settings | [Configuration reference](docs/configuration.md) |
| Check progress, make a decision, or recover a stalled run | [Operating Codicil](docs/operations.md) |
| Bring tickets over from Codicil 1 | [Migration guide](docs/migration.md) |
| Understand the state model or agent roles | [Technical specification](codicil-v2/SPEC.md) |

`main` is the primary branch for Codicil 2. If you're using an older installation, read the migration guide before pointing the new CLI at its state.

## Contributing

Bugs, documentation fixes, and examples are welcome. If something didn't work, tell us which command you ran, what you expected, and what happened. The [contributing guide](CONTRIBUTING.md) explains how to run focused checks and share diagnostics without posting private project data.

Codicil is licensed under the [MIT License](LICENSE).
