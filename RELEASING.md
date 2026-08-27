# Releasing

How to ship a new version of `asc-pipeline` to the machines that run it.

There is no package registry. **`main` on GitHub is the release channel.**
`asc-pipeline update` runs `pip install --upgrade` against the repo URL with no
`@ref`, so pip takes GitHub's default branch, which is `main`. Pushing to `main`
is publishing. There is no separate publish step and no undo.

Facts this document depends on, verified 2026-08-27:

| Thing | Value | Where |
|---|---|---|
| Version source of truth | `__version__` | `asc_pipeline/__init__.py` |
| Version read by build | `dynamic = ["version"]` -> that attr | `pyproject.toml` |
| Install URL used by `update` | `_REPO`, owner `krish-dabhi-beetonz` | `asc_pipeline/__main__.py:177` |
| Default branch on GitHub | `main` | `git ls-remote --symref origin HEAD` |
| Repo visibility | private | anonymous `curl` returns 404 |
| Dashboard default port | `8787` | `--port` default in `main()` |

---

## The release procedure

Set the new version once and reuse it. Every command below uses `$V`.

```bash
V=0.0.6
```

### 1. Test the actual code you are about to ship

The dev machine needs an editable install so edits are live:

```bash
pip install -e .          # one time, on the dev machine only
```

Run it and confirm the change works:

```bash
asc-pipeline --port 8787
```

Releasing without running the code is how a broken version reaches every machine.

### 2. Bump the version

```bash
sed -i '' "s/^__version__ = .*/__version__ = \"$V\"/" asc_pipeline/__init__.py
grep __version__ asc_pipeline/__init__.py
```

Which number moves:

| Change | Bump | Example |
|---|---|---|
| bug fix only | patch | `0.0.5` -> `0.0.6` |
| new feature, nothing broken | minor | `0.0.6` -> `0.1.0` |
| breaking: renamed a command, changed `.env` keys, changed `input.json` shape | major | `0.1.0` -> `1.0.0` |

Never reuse a number. If `0.0.6` ships broken, the fix is `0.0.7`.

Skipping the bump is the worst failure mode: pip reports "already satisfied",
does nothing, and the machine keeps running old code while reporting success.

### 3. Add the release-log row and commit

Add a row to the table at the bottom of this file in the same commit as the
bump, so the log can never drift from the code. Commit subject is the version
and one concrete sentence — name the command, flag, or file that changed:

```
0.0.6: <one concrete sentence>
```

Not "fixes", not "improvements", not "various changes".

```bash
git add -A
git status                # anything unstaged does not ship
git commit -m "$V: <one concrete sentence>"
```

### 4. Confirm the push will fast-forward

```bash
git log --oneline HEAD..origin/main       # must print nothing
```

Output here means `origin/main` has commits you do not. Pull or rebase them in
first; pushing over them is rejected non-fast-forward, and forcing over a
released commit breaks every machine that already installed it.

### 5. Push — this is the moment it goes live

Working on a feature branch is normal. Publishing means moving `main`:

```bash
git push origin package-setup             # back up the branch itself
git push origin package-setup:main        # <- the release
```

Replace `package-setup` with whatever branch you are on. On `main` already:

```bash
git push origin main
```

### 6. Tag it

```bash
git tag -a "v$V" -m "$V"
git push origin "v$V"
```

Use `-a`. A lightweight `git tag v0.0.5` is skipped by `--follow-tags`, which
pushes annotated tags only — that is how a release ends up untagged while the
push looks successful.

The tag is not what `update` installs. It is the rollback point. Without it you
cannot get back to a known-good version later.

### 7. Verify what actually reached GitHub

Read the remote ref, not the local one — a stale local `main` will happily show
you a version that was never pushed:

```bash
git show origin/main:asc_pipeline/__init__.py | grep __version__
```

It must print `$V`.

### 8. Update each machine

```bash
asc-pipeline update
asc-pipeline --version      # must print the new number
```

If it prints the old number, pip resolved to a cached build:

```bash
python -m pip install --force-reinstall --no-cache-dir \
  "git+https://github.com/krish-dabhi-beetonz/Apps-store-connect-deployment-flow.git@main"
```

If the dashboard was running during the update, stop and restart it. The old
code is still loaded in the running process.

---

## Whole thing, once you know it

```bash
V=0.0.6
sed -i '' "s/^__version__ = .*/__version__ = \"$V\"/" asc_pipeline/__init__.py
# add the release-log row to RELEASING.md now
git add -A && git commit -m "$V: <one concrete sentence>"
git log --oneline HEAD..origin/main            # must be empty
git push origin package-setup:main
git tag -a "v$V" -m "$V" && git push origin "v$V"
git show origin/main:asc_pipeline/__init__.py | grep __version__
```

Then `asc-pipeline update` on each machine.

---

## Rollback

Shipped something broken and need a working version on a machine now:

```bash
python -m pip install --force-reinstall \
  "git+https://github.com/krish-dabhi-beetonz/Apps-store-connect-deployment-flow.git@v0.0.4"
```

That is what the tag in step 6 buys you. Then fix forward with a new version
number. Do not force-push over a released commit — machines that already
installed it will never see the correction.

---

## Branch discipline

`asc-pipeline update` installs GitHub's default branch. Work on any other branch
is invisible to every machine in the field until `main` moves.

Two outages already caused by this:

- Releases were committed to `package-setup` while `main` sat 6 commits behind.
  Machines installed the stale `main` and got a CLI without `--port`, which
  failed with `invalid choice: '8080'`.
- `git push origin main` was rejected non-fast-forward because the *local*
  `main` was a leftover 7 commits behind `origin/main`. The work being released
  was on `package-setup` and never left the machine.

Both are prevented by step 4 (fast-forward check) and step 7 (read
`origin/main`, not `main`).

Stale local `main` shows up again:

```bash
git checkout -B main --track origin/main
```

---

## Gotchas

**Machines on 0.0.4 or older still update through the old owner.** `_REPO` was
corrected to `krish-dabhi-beetonz` in 0.0.5, but a machine only gets the new
constant *after* it has updated once — and that update runs the old
`krishdabhibeetonz-dotcom` URL baked into the copy it is replacing. That still
works, because GitHub redirects renamed accounts, and the redirect only dies if
someone registers the old name. So: get every machine onto 0.0.5 or later.
Until then the fix is not in force on that machine, only in the repo.

**The repo is private.** `pip install git+https://...` only works on a machine
with GitHub credentials in its git credential helper. A fresh machine that has
never authenticated to GitHub gets a 404 from pip, not an auth prompt.

**Never run `asc-pipeline update` on the dev machine.** It replaces your
`pip install -e .` editable install with a fixed snapshot of `main`, and your
local edits stop taking effect with no error message. Re-run `pip install -e .`
to undo.

**Uncommitted files do not ship.** `git status` before every release. A fix
sitting unstaged is not in the release no matter how well it works locally.

**Do not paste `#` comments into zsh.** `interactive_comments` is off on this
machine, so `grep x file # note` passes `#` and `note` to grep as filenames.
Fix it permanently:

```bash
echo 'setopt interactive_comments' >> ~/.zshrc
```

**Secrets never ship.** `secrets/`, `.env`, `runs/`, and `output/` are
gitignored and not in the package. Only `.env.example` is. A new machine needs
`asc-pipeline setup` and its own keys.

---

## Release log

Newest first. One row per release, added in step 3, in the same commit as the
version bump. The Ref column is the tag, because that is what you install to
roll back.

| Version | Date | Ref | Change |
|---|---|---|---|
| 0.0.5 | 2026-08-27 | `v0.0.5` | `asc-pipeline update` now installs from `krish-dabhi-beetonz` instead of the renamed-away `krishdabhibeetonz-dotcom`, so it no longer depends on GitHub's account-rename redirect staying alive. Same fix in the README install line. Each clone's `origin` is separate — fix it with `git remote set-url`. |
| 0.0.4 | 2026-08-27 | `v0.0.4` | LLM model is configurable from the dashboard instead of hardcoded. |
| 0.0.3 | 2026-08-26 | `7069769` | Session capture bug fixed. First release pushed to `main` after the branch fix — earlier versions were stranded on `package-setup`. |
| 0.0.2 | 2026-08-26 | `5a7b92d` | Baseline on `main` before the session capture fix. |
