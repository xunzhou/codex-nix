# Downstream behavior

Apply the default recipe in `build.json` in order. Preserve these behaviors when
upstream moves the code. A clean replay alone cannot establish equivalence.

| Patch | Behavior to preserve |
| --- | --- |
| `live-palette-refresh` | SIGUSR1 refreshes terminal colors and automatic highlighting. Wait for resume and queued input, preserve explicit themes and avoid probing on focus gain. |
| `double-esc-interrupt` | Interrupt on two separate Escape presses within 400 ms. Reset on other input or a turn boundary. Keep menus, Vim and Ctrl+C working. |
| `external-editor-reference` | Opt-in Ctrl+G includes the active conversation's last response. Import only the editable reply, never submit it, and preserve drafts on failure. |
| `runtime-add-dir` | Resolve relative paths from the session directory. Confirm the resolved local root before granting access on future turns. Respect managed policy, denials and protected paths. Reject changed symlinks. Grants expire on cold resume. |
| `toggle-turn-details` | F6 changes the owned transcript view without persisting settings or disturbing the draft. Leave overlays and browsing shortcuts intact. |
| `model-cycle` | Alt+M cycles through visible models between turns. Alt+Shift+M reverses. Wrap in both directions and keep the change session-local. |
| `permission-cycle` | Alt+P and Alt+Shift+P cycle permitted modes in both directions. Skip unavailable choices and always confirm Full Access before applying it. |
| `draft-stash` | F5 stores up to five drafts in memory. Restore newest first from an empty composer, preserving cursor, pastes, mentions and attachments. Never evict on overflow. |
| `relevant-details` | F6 cycles Compact, Relevant and Full from the configured initial view. Relevant retains failures, edits, approvals and the last successful non-exploration command with output. |
| `model-options` | `/model previous` swaps the last two model and effort choices. `/model once` affects one regular prompt, supports cancellation and restores after completion or interruption. Steering does not consume it. |
| `wezterm-sixel` | Fullscreen sidebar images in WezTerm use native tmux Sixel only with server and client support and measured cell dimensions. Fit the available cells up to 2048 pixels per edge without enlarging small images. Split large transfers at cell boundaries. Flush synchronized text before sending pixels. Replay cached pixels when transcript changes share rows with the preview. Invalidate the cache on placement changes and leave unrelated rows alone. Preserve Kitty placement rules, pets and transcript behavior. |
| `build-identity` | `-V` prints the base CLI version. `--version` adds `(codex-nix)`. Keep the upstream help text. `/status` reports the running local build and flags detected executable replacement on Linux. |
| `tmux-html` | On Linux, plain HTML transcript clicks in a single local tmux client use the system `xdg-open` with a guarded file URL. Keep location links, other file types, remote or ambiguous sessions and failed handoffs on their original paths. |

## Port and retire

1. Compare each affected behavior against upstream, including defaults, key
   conflicts and error paths. Keep historical recipes unchanged. Port only the
   remaining differences to a new version directory.
2. Maintain [the regression inventory](tests/patch-coverage.json) by patch
   basename and package-qualified test name. Update the nextest filter in
   `package.nix` when needed. The model cycling test lives in `model-options`
   to preserve historical recipes. Move it if that patch retires.
3. Run `python3 tests/nextest-flags.py` for fast filter validation. PR tests
   and release builds also check the compiled nextest inventory for missing,
   ignored or filtered tests. The build checks both version flags on the real
   CLI. Check visible changes with light and dark backgrounds.
4. Retire a patch only when an upstream-only implementation passes the same
   behavioral tests. Cite the upstream change and evidence in the PR, keep
   equivalent regressions and remove obsolete inventory entries. If behavior
   would change, ask the owner. For the separate Rust compatibility patch,
   confirm both compilation and tests with the pinned toolchain before dropping
   it for a new release.
