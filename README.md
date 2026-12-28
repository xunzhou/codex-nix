# codex-nix

Codex CLI patches and prebuilt binaries.

## Install

**npm:** from this checkout, run the installer. Requires Python 3.12+, curl, and npm.

```sh
python3 scripts/install-release.py --install-reviewed
```

**Nix:** import the prebuilt package, then install it.

```sh
nix run github:xunzhou/codex-nix#install
nix profile install github:xunzhou/codex-nix
```

For a manual download, get the `codex-native-…-linux-x86_64.tar.gz` or `codex-native-…-linux-aarch64.tar.gz` archive from
[Releases](https://github.com/xunzhou/codex-nix/releases).

## Patches

<details>
<summary>Open HTML reports from tmux on Linux</summary>

Click a local `.html` or `.htm` link in the transcript to open it with your
desktop's HTML handler through the system `xdg-open`. Choose your browser
as the default for HTML files.
Use a line link such as `report.html#L12` or the Files chooser to read source.

Codex checks that one client is attached to the active pane on the same
graphical login. It reads session and display markers from the tmux client's
process environment. Remote, shared or unverifiable sessions keep the sidebar,
as do failed launches. The browser reopens the file by path, so only click
reports you trust.

</details>

<details>
<summary>Live terminal colors — refresh without restarting</summary>

**Refresh**

Change your terminal theme, then run:

```sh
kill -USR1 "$(pgrep -n codex)"
```

This refreshes the most recent Codex process.

**Notes**

- Colors and automatic syntax highlighting follow the new background.
- An explicit `tui.theme` stays selected.
- Older terminal scrollback keeps its original colors.

</details>

<details>
<summary>Double Escape — interrupt a running turn</summary>

**Shortcut**

Press **Escape twice within 400 ms** to stop a turn.

**Notes**

- Menus and Vim mode keep their usual Escape behavior.
- Ctrl+C works as before.

</details>

<details>
<summary>/add-dir — grant write access to another directory</summary>

**Use it**

1. Between turns, enter `/add-dir <path>`.
2. Check the resolved directory and confirm.
3. Use the directory on the next turn.

**Scope**

- Relative paths start from the session's working directory.
- Grants last for the current runtime; grant again after a cold resume.
- Already-running processes keep their original permissions.

**Requirements**

- A local session with workspace write access.
- Managed policy and protected paths still apply.

</details>

<details>
<summary>Ctrl+G — include the last assistant response in your editor</summary>

**Enable once**

Add to `config.toml`:

```toml
[tui]
external_editor_include_reference = true
```

**Use it**

1. Press **Ctrl+G** to open your configured `VISUAL` or `EDITOR`.
2. Edit only between `BEGIN REPLY` and `END REPLY`.
3. Save and close to return your reply to the composer. It is not submitted.

**Notes**

- Keep the reference and reply markers unchanged.
- Failed edits preserve the original draft and retain the editor file for recovery.
- Editor backups or sync may retain copies of the reference text.

</details>

<details>
<summary>Alt+M and Alt+Shift+M — cycle models</summary>

Between turns, press **Alt+M** to select the next available model for the
current session. Press **Alt+Shift+M** for the previous model. Both shortcuts wrap around. To change the shortcut,
set the binding in your Codex configuration.

```toml
[tui.keymap.chat]
next_model = "alt-m"
previous_model = "alt-shift-m"
```

</details>

<details>
<summary>Alt+P and Alt+Shift+P — cycle permission modes</summary>

Press **Alt+P** to cycle through Read Only, Ask for approval, Approve for me,
and Full Access. **Alt+Shift+P** cycles in reverse. Unavailable modes are
skipped. Selecting Full Access opens the usual confirmation before it applies.

```toml
[tui.keymap.chat]
next_permission_mode = "alt-p"
previous_permission_mode = "alt-shift-p"
```

</details>

<details>
<summary>Image previews in WezTerm and tmux</summary>

Open an image in the fullscreen Codex sidebar. The preview uses native Sixel
when tmux reports Sixel support for both the server and the attached WezTerm
client and supplies pixel dimensions. No passthrough change is needed.
Previews fit the sidebar, preserve the original proportions, and resize with
the pane. Scrolling the conversation keeps the preview visible. The longest
edge is limited to 2048 pixels or the source size, whichever is smaller.

</details>

<details>
<summary>F5 — stash a prompt or restore the last draft</summary>

Press **F5** with a draft to set it aside. Ask a side question, then press
**F5** in the empty composer to bring the draft back. The composer keeps up
to five drafts in memory, newest first, including the cursor, pasted content,
images and mentions. If all five slots are full, the current draft stays in
the composer. Save anything you need before leaving the conversation.

</details>

<details>
<summary>F6 — cycle transcript detail</summary>

In the owned transcript, press **F6** to cycle through three views.

- **Compact** folds routine turn details.
- **Relevant** keeps failures, approvals, file changes and the last successful
  non-exploration command with output visible in completed turns.
- **Full** expands turn details.

The initial view follows your collapse setting. F6 changes the current view
without editing your configuration.

</details>

<details>
<summary>/model — switch back or choose a model for one prompt</summary>

Use `/model previous` to swap the current and previous model and reasoning
effort. Repeat the command to switch back.

- `/model once --reasoning=high` changes effort for your next regular prompt.
- `/model once <model> --reasoning=high` also changes the model. Omit
  `--reasoning` to use that model's default.
- `/model once cancel` clears a pending choice.

One-turn choices work with regular client-managed models. They exclude cloud
threads, specialty models and speed overrides. Steering a running turn does
not consume the choice.

</details>

<details>
<summary>Check the running build</summary>

`codex --version` includes `(codex-nix)`. Use `codex -V` for the original
machine-readable output. Inside a session, `/status` shows the local CLI
version. On Linux it also flags a replaced executable when the launch path
points to a different file. This local check cannot detect every launcher
or Nix profile change.

</details>

## Maintenance

- [Develop and test one feature](FEATURES.md)
- [Check the patch stack against an alpha](ALPHA.md)
- [Handle upstream release notifications](DOTS.md)

Run `just --list` for local shortcuts. The Python commands work without Just.
