# Developing one Codex feature

Run the commands in your codex-nix topic worktree. Use Python 3.11.4 or newer,
Git and curl. For tests, install cargo-nextest and the upstream Rust toolchain
and build dependencies. Only run tests on trusted source. The first build can
be expensive. Subsequent checkouts share a local Cargo target directory, pinned
V8 assets and the verified source archive under `.scratch/features/`.

## Edit a patch

```sh
python3 scripts/feature.py edit draft-stash
tree=.scratch/features/draft-stash/tree
git -C "$tree" log --oneline
# Edit Rust files in "$tree/codex-rs" and add regression tests.
python3 scripts/feature.py test draft-stash
git -C "$tree" add -p
git -C "$tree" diff --cached
python3 scripts/feature.py export draft-stash
```

The checkout contains the current pinned source and one commit per active
patch, in recipe order. Supply `--archive PATH` to `new` or `edit` for an
offline source archive. Both paths check the manifest SHA-256. The local
Cargo lock normalization matches the source installer.

Tests use the feature's library test names from `tests/patch-coverage.json`.
The command checks that nextest actually includes every requested test before
running it. Use repeated `--test package::test_name` options on **both**
`test` and `export` to add more required tests. Existing coverage is retained.
The special build-identity patch requires manual installed-binary checks.

## Add a feature

```sh
python3 scripts/feature.py new session-bookmarks
tree=.scratch/features/session-bookmarks/tree
# Implement the feature and its test, then stage only the intended files.
git -C "$tree" add -p
# Use git -C "$tree" add FILE for new files.
python3 scripts/feature.py test session-bookmarks --test codex-tui::bookmark_restores_session
python3 scripts/feature.py export session-bookmarks --test codex-tui::bookmark_restores_session
```

## Review and submit

Export requires staged changes and no other visible edits. Leave the scratch
checkout's HEAD intact. The command refuses a stale recipe or a staged
lockfile change. It folds edits into the selected slot or appends a new patch,
then replays the suffix in a temporary index and compares the complete tree.
If the edit depends on a later patch, port the overlapping changes manually.

Export writes a new patch under `patches/VERSION/DIGEST/`, updates only the
default recipe in `build.json` and updates the coverage inventory. Review
the new file and both JSON diffs. Update the behavioral contract in PATCHES.md,
user instructions and nextest selectors in package.nix. Run
`bash tests/package-policy.sh` and `python3 tests/nextest-flags.py` before
committing the reviewed files in **codex-nix**. Host tests complement the full
PR and release checks.

The CLI preserves existing scratch checkouts. Before starting a new iteration,
move the finished feature directory (including its state file) somewhere safe
under `.scratch/`. Changes in that ignored directory are local only.

The optional Just shortcuts are `just feature-new NAME`, `just feature-edit NAME`,
`just feature-test NAME` and `just feature-export NAME`. Pass extra options
after the name as in `just feature-test session-bookmarks --test codex-tui::bookmark_restores_session`.
