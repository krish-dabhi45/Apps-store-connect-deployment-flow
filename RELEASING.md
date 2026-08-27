# Releasing

How to ship a new version of `asc-pipeline` to the machines that run it.

There is no package registry. `main` on GitHub **is** the release channel —
`asc-pipeline update` installs whatever is on `main` at that moment. Pushing to
`main` is publishing. There is no separate publish step, and no undo.

---

## The release procedure

### 1. Fix and test locally

Your dev machine should have an editable install so you test real code:

```bash
pip install -e .          # one time, on the dev machine only
```

After that every edit is live. Run it and confirm the fix before releasing:

```bash
asc-pipeline --port 8080
```

Releasing without running the code is how a broken version reaches every machine.

### 2. Bump the version

`pyproject.toml` reads the version from `asc_pipeline/__init__.py` via
`dynamic = ["version"]`. That file is the single source of truth.

```bash
sed -i '' 's/__version__ = "0.0.3"/__version__ = "0.0.4"/' asc_pipeline/__init__.py
grep __version__ asc_pipeline/__init__.py
```

Which number moves:

| Change | Bump | Example |
|---|---|---|
| bug fix only | patch | `0.0.3` -> `0.0.4` |
| new feature, nothing broken | minor | `0.0.4` -> `0.1.0` |
| breaking: renamed a command, changed `.env` keys | major | `0.1.0` -> `1.0.0` |

Never reuse a number. If 0.0.4 ships broken, the fix is 0.0.5.

Skipping the bump is the worst failure mode: pip reports "already satisfied",
does nothing, and the machine silently keeps running old code while reporting success.

### 3. Commit on `main`

```bash
git branch                # must show * main
git add -A
git status
git commit -m "0.0.4: <what you fixed>"
```

If you are not on `main`, stop and switch. See *Branch discipline* below.

### 4. Push — this is the moment it goes live

```bash
git push origin main
```

### 5. Tag it

```bash
git tag v0.0.4
git push origin v0.0.4
```

The tag is not what `update` installs. It is your rollback point. Without it
you cannot get back to a known-good version later.

### 6. Verify what actually shipped

Before touching other machines, confirm GitHub has what you think:

```bash
git show main:asc_pipeline/__init__.py | grep __version__
```

### 7. Update each machine

```bash
asc-pipeline update
asc-pipeline --version      # must print the new number
```

If it prints the old number the update did not take:

```bash
python -m pip install --force-reinstall \
  "git+https://github.com/krish-dabhi-beetonz/Apps-store-connect-deployment-flow.git@main"
```

If the dashboard was running during the update, stop and restart it — the old
code is still loaded in memory.

---

## Whole thing, once you know it

```bash
sed -i '' 's/__version__ = "0.0.3"/__version__ = "0.0.4"/' asc_pipeline/__init__.py
git add -A && git commit -m "0.0.4: <what you fixed>"
git tag v0.0.4
git push origin main --follow-tags
```

Then `asc-pipeline update` on each machine.

---

## Rollback

Shipped something broken and need a working version on a machine now:

```bash
python -m pip install --force-reinstall \
  "git+https://github.com/krish-dabhi-beetonz/Apps-store-connect-deployment-flow.git@v0.0.3"
```

That is what the tag in step 5 buys you. Then fix forward with a new version
number — do not force-push over a released commit.

---

## Branch discipline

`asc-pipeline update` runs `pip install --upgrade` against the repo URL with no
`@ref`, so pip takes GitHub's **default branch**, which is `main`. Work on any
other branch is invisible to every machine in the field.

Two failures already caused by this:

- Releases were committed to `package-setup` while `main` sat 6 commits behind.
  Machines installed the stale `main` and got a CLI without `--port`, which
  failed with `invalid choice: '8080'`.
- `git push origin main` was rejected non-fast-forward, because the *local*
  `main` was a stale leftover 7 commits behind `origin/main`. The work being
  released was on `package-setup` and never left the machine.

Work on `main`. If a stale local `main` shows up again:

```bash
git checkout -B main --track origin/main
```

To push work stranded on another branch without switching:

```bash
git push origin <branch>:main
```

---

## Gotchas

**Uncommitted files do not ship.** `git status` before every release. A fix
sitting unstaged is not in the release no matter how well it works locally.

**Do not paste `#` comments into zsh.** `interactive_comments` is off on this
machine, so `grep x file # note` passes `#` and `note` to grep as filenames.
Fix permanently in `~/.zshrc`:

```bash
setopt interactive_comments
```

**Repo URL is stale.** The GitHub account was renamed
`krishdabhibeetonz-dotcom` -> `krish-dabhi-beetonz`. `_REPO` in
`asc_pipeline/__main__.py` still hardcodes the old owner. It works only because
GitHub redirects; the redirect dies if anyone claims the old name, and then
`asc-pipeline update` breaks everywhere. Fix it in a release.

**Secrets never ship.** `secrets/` and `.env` are not in the package. Only
`.env.example` is. A new machine needs `asc-pipeline setup` and its own keys.

---

## Release log

Newest first. One line per release: what changed and why anyone should update.

| Version | Date | Commit | Change |
|---|---|---|---|
| 0.0.4 | 2026-08-27 | `aa0585e` | The dashboard config form now writes the LLM and pipeline tuning knobs (model, ASO writer model, request timeout, max tokens, repair attempts, temperature, RPM, ASO enable/timeout/cap/concurrency, ASC concurrency, deploy attempts, poll interval/timeout). Saves merge into the existing `~/.asc-pipeline/.env` instead of rewriting it from the template, so saving one knob no longer wipes credentials or resets the rest; every value is parsed and range-checked before anything is written. |
| 0.0.3 | 2026-08-26 | `7069769` | Session capture bug fixed. First release pushed to `main` after the branch fix — earlier versions were stranded on `package-setup`. |
| 0.0.2 | 2026-08-26 | `5a7b92d` | Baseline on `main` before the session capture fix. |

Add a row here in step 3, in the same commit as the version bump.
