# Safety & consent model
- Dry-run is the default everywhere; live mode needs two independent
  signals (--live AND DRY_RUN=false) plus a passed census gate.
- The target map ships unapproved: routing is proposals-only until the
  owner reviews and approves it.
- No destructive Drive call exists in the Python or Apps Script code;
  tests grep for forbidden tokens and must stay at zero.
- Hold list (protected folder names + pinned IDs) is owner config,
  enforced fail-closed: unresolvable ancestry proposes, never moves.
- Blast-radius cap 50 auto-moves/run; folders propose-only; shared
  files and duplicate-pair members propose, never move.
- Provenance: every action lands in execution-log.jsonl; proposals are
  numbered and PENDING until approved.
- MITYA note: code changes land only with a recorded MITYA pass
  (verifier != builder) before any public push.
