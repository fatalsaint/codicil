# Codicil Board (web)

A dark, kanban-style web interface for a Codicil project: backlog
arrangement, ticket editing, and hold/resume, backed by the normal
controller transacts. Built with [Blood](https://github.com/anomalyco/blood)
and [blood-web](https://github.com/anomalyco/blood-web) (pinned in each
package's `package.blood`/`package.lock`).

## Layout

- `app/` — the `codic_board` WASM island (kanban UI, fetch-driven)
- `site/` — the static site builder (one page mounting the island)
- `server.py` — stdlib-only API + static server (no dependencies)
- `styles.css` — the theme (dark first, light via the header toggle)

## Build

Requires the Blood toolchain (0.0.28):

```sh
curl -fsSL https://blood-lang.org/install.sh | sh
export PATH="$HOME/.blood/bin:$PATH"
```

From the repository root:

```sh
cd web && blood build codic_board.bw_call -o ../target/codic-board.wasm \
  --emit cdylib --target wasm32-unknown-unknown --opt z --lto full
blood build codic_site.main -o ../target/site-build
cd .. && ./target/site-build target/dist
```

## Run

```sh
python3 web/server.py --codic .codic          # http://127.0.0.1:8765
```

The server binds localhost only and has no authentication; do not
expose it beyond your own machine. Mutations (priority moves, ticket
amends, holds) go through the same validated controller transacts as
the CLI, as the maintainer actor.

## API

- `GET /api/board` — columns: backlog (proposed, priority order),
  active (implementing/merging/integration_conflict), review
  (review_ready/approval_ready/merge_ready), done (newest first).
  Cancelled tickets are not shown.
- `GET /api/tickets/<id>` — one ticket's board payload.
- `POST /api/tickets` `{id, title, question, acceptance, role?,
  files?, deps?, labels?, objective?}` — create a backlog ticket
  (role defaults to `implementer`; labels accept a list or one
  comma-separated string).
- `POST /api/board/move` `{id, dir: "up"|"down"|"to:<index>"}` — swap
  a backlog ticket with its neighbor, or move it to an insertion index
  in the pre-removal backlog list (pointer drag-and-drop), then
  renumber backlog priorities.
- `POST /api/tickets/<id>/amend` `{question?, acceptance?, files?,
  labels?}` — amend the contract (files replaces the list and labels
  replaces the label list when provided; labels may be a list or one
  comma-separated string). Labels are search metadata stored in the
  contract outside its digest, so relabeling changes no contract
  identity.
- `POST /api/tickets/<id>/hold` `{reason?}` / `.../resume` — explicit
  hold and release, independent of any advisory scoping opt-in.
