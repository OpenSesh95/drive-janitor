# Drive Janitor

🎯 **TL;DR** — A consent-first janitor for Google Drive: it censuses everything, auto-moves only the obvious, and turns everything else into a numbered proposal for your approval. Dry-run by default. It cannot delete anything — there is no destructive call in the code, and the test suite proves it.

## 🧭 What it does · 3 commands
- **Census** (read-only) — full metadata enumeration; duplicates by checksum, probable duplicates, orphans, protected-tree counts, folder-depth findings (cap 3). Checkpoints after every page; an interrupted run resumes.
- **Janitor** (bounded writes) — auto-moves only files that are loose at root or in staging, match exactly one taxonomy rule, land in a live unprotected folder at depth ≤ 3, are unshared and owned, need no rename, and have no same-named sibling at the destination. Everything else proposes.
- **Digest** — one summary email per cycle, composed from metadata only.

## 🏗️ Architecture

Every command reads Drive metadata through one `DriveClient`; the janitor turns each candidate into either a bounded move or a numbered proposal, and all of it lands in local state files that the digest summarizes.

```mermaid
flowchart LR
  D[("Drive API v3")] -->|files.list pages| C["census<br/>read-only"]
  C -->|checkpoint every page| S[("state.json<br/>census-latest.json")]
  D -->|candidates| J["janitor<br/>dry-run default"]
  M["taxonomy.json<br/>target-map.json"] --> J
  J --> K{"classify()"}
  K -->|"obvious · map approved"| MV["move<br/>≤50 per run"]
  K -->|everything else| P[("proposals.md<br/>numbered PENDING")]
  S -->|"gate_pass required for --live"| J
  MV --> L[("execution-log.jsonl")]
  P --> G["digest"]
  L --> G
  S --> G
  G -->|Gmail API send| E["summary email"]
```

- `census`, `janitor`, `digest`, `setup` — subcommands in `src/drive_janitor.py`
- `classify()` and `JanitorConfig` — routing rules; unapproved target map holds everything propose-only
- State files are written by `FurnitureStore` (local state dir, mirrored to a Drive folder)

Two implementations of one scheme: Python (`src/drive_janitor.py`, Drive API v3) and the original Apps Script pair (`apps-script/census`, `apps-script/janitor`).

## 🛡️ Safety model
- `DRY_RUN=true` ships on. Live needs **both** `--live` and `DRY_RUN=false`, plus a passed census gate.
- Target map ships **unapproved** — every routing candidate is a proposal until you review and approve it.
- Blast-radius cap: **50 auto-moves per run**; would-moves count in dry-run, excess degrades to proposals.
- **No delete/trash call exists** in either implementation. Destruction is only ever a proposal row.
- Folders are propose-only, never auto-moved. Shared files and duplicate-pair members propose, never move.
- **Your hold list, your config** — protected folder names and pinned folder IDs come from environment/config and ship generic/empty. Set them before any live run; unresolvable ancestry fails closed to propose-only.
- Credentials are never hardcoded: `DRIVE_CREDENTIALS` env var or `--credentials` (service-account or OAuth JSON). See `.gitignore` — credential and state files are excluded by default.

## 🚀 Usage

```bash
pip install -r requirements.txt
cp config/taxonomy.example.json config/taxonomy.json     # your rules, your folder IDs
cp config/target-map.example.json config/target-map.json # stays unapproved until you say so
export DRIVE_CREDENTIALS=/path/to/credentials.json
export JANITOR_PROTECTED_FOLDER_NAMES="protected,do not touch"   # your hold list
export JANITOR_PINNED_FOLDER_IDS=""                              # optional pinned folder IDs

python3 src/drive_janitor.py setup     # one-time: pin protected trees, create furniture
python3 src/drive_janitor.py census    # read-only report
python3 src/drive_janitor.py janitor   # dry-run: shows would-moves + proposals
python3 src/drive_janitor.py digest    # summary email
# live, only when you mean it:
DRY_RUN=false python3 src/drive_janitor.py janitor --live
```

Optional baseline gate: after your first census, set `JANITOR_BASELINE_TOTAL`, `JANITOR_PRE_FLOOR`, `JANITOR_FOLDER_LOW/HIGH` so later censuses must sanity-check against it before the janitor arms.

## 🧪 Tests

Mocked Drive client, no live calls, no Google libraries needed:

```bash
python3 tests/test_drive_janitor.py
```

## 📄 License

Placeholder; see `LICENSE` (owner decision pending before public release).
