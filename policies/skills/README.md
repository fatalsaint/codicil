# Default role skills

Policy-pack content per ADR 0001 §2: these files are the generic,
project-agnostic role discipline Fleet appends to each role's launch prompt
when the file exists at `policies/skills/<role>.md` in the project repo. A
project overrides a role by placing its own file at the same path; Ninox's
pack layers on top of this one. Core never reads these files.

## Provenance and license

Structure and discipline derived from two MIT-licensed reference stacks, per
the mapping in `docs/design/role-skills.md`:

- `github.com/mattpocock/skills` (MIT)
- `github.com/cursor/plugins` `pstack/skills` (MIT)

The text here is original, written from the derivation mapping; it adopts the
small-composable-discipline pattern and credits the named source skills. No
skill text is bulk-copied. Anything that would prescribe engineering
methodology Core must not impose (Amendment B) was deliberately dropped:
these files carry no file-scope language, no mandatory workflow steps, and no
tool-specific procedure.

Open-question decisions from the Phase 5 review (recorded in
`docs/validation/PHASE5-ACCEPTANCE.md`): adapted text vendored here rather
than referenced upstream (self-contained launches, attribution headers carry
provenance); the user-invoked/model-invoked split does not survive as a
mechanism, because Fleet launches are already role-scoped.
