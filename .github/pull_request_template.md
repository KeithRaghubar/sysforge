<!-- What changes, and why. Link the ROADMAP ID or issue. One bullet per change: -->

- <the behaviour after the change>
  - **Before:** <what it did>
  - **Now:** <what it does>

## Checklist

CI checks most of this; the boxes are for what it cannot see. Tick a box once it is true. One that is not
true yet stays unticked with its wording unchanged: it is a task left to do before merging.

- [ ] Release-note entry in `docs/release-notes/unreleased.md`, led by its roadmap ID
- [ ] If a user-facing surface changed: `make surface` committed, and its diff matches what I meant to change
- [ ] If a name was removed or renamed: the old one is in `tools/retired_names.toml` (config keys: `RETIRED_KEYS`)
- [ ] The guide for this feature (`docs/guides/`) still describes it correctly
- [ ] If command output or a pictured flow changed: ran `make demo-gif` for every recording, committed the ones whose content changed, and updated the diagram (`docs/assets/diagrams.toml`, `make diagrams`)
- [ ] Before merging: `make pre-release` (or `make ci-local`) passes locally
