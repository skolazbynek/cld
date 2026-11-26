---
name: code-checks
description: >
  Run the container's formatters and linters (black, isort, flake8, prettier)
  and the repo's mypy on the files of a change. Invoke before any commit, when
  the user asks to lint, format or type-check code, or when CI reports a
  formatting or lint failure.
user-invocable: true
---

# Format and lint before committing

Every container has `black` (26.10.1), `isort` (9.0.2), `flake8` (7.5.0) and
`prettier` (3.10.1) on PATH. `mypy` is not in the image: it comes from the
repo's Poetry environment. Every Bash call is a fresh shell, so each block
below is complete on its own -- paste one block, from any directory. Replace
`<slug>` with this ticket's directory under `/workspace` and `<repo>` with your
repo (the repo column of the anchor table in the ticket `CLAUDE.md`). The
anchor comes from `<REPO>_ANCHOR` (repo name upper-cased, dashes as
underscores), exported by `container-init.sh`; in a task-agent container
replace the whole `/workspace/<slug>/<repo>` path with `/workspace/current`,
and the jj block falls back to `$AGENT_ANCHOR_HASH`.
Scope every run to the files of your change: a formatter that rewrites a file
you did not touch is a bug in your run. `jj diff --name-only` alone sees only
the current working-copy change -- a file committed earlier with `jj commit`
drops out -- so both blocks diff from the anchor. The listing includes
deleted paths, which black (2), prettier (2) and flake8 (E902) reject
while isort only warns, so each block keeps only existing files. Paths are
read line by line (NUL-delimited for git), so a space, a quote or a non-ASCII
name survives. A failed jj listing is fatal (`ERROR: jj diff failed`, exit
1); for git, `rev-parse --verify` guards the ref. With nothing left the block
exits 0 without calling any tool. On a shared-mode ticket the anchor is the
base, so the file list can include files changed by others: review the diff
before rewriting one.

## jj workspaces

One block runs all four tools; each prints one status line, a skipped tool
says why, and the block exits non-zero if any tool failed. Every tool runs in
check mode -- drop `--check` / `--check-only` to rewrite.

```bash
cd /workspace/<slug>/<repo> || exit 1
anchor_var="$(printf '%s' "${PWD##*/}" | tr '[:lower:]-' '[:upper:]_' | tr -cs 'A-Z0-9_' '_')_ANCHOR"
anchor=${!anchor_var-}
[ -n "$anchor" ] || anchor=${AGENT_ANCHOR_HASH-}
[ -n "$anchor" ] || { echo "ERROR: $anchor_var is not set -- see the anchor table in the ticket CLAUDE.md" >&2; exit 1; }
names=$(jj diff --name-only --from "$anchor") || { echo "ERROR: jj diff failed for anchor '$anchor'" >&2; exit 1; }
files=(); while IFS= read -r f; do [ -n "$f" ] && [ -e "$f" ] && files+=("$f"); done <<<"$names"
[ ${#files[@]} -gt 0 ] || { echo "No changed files."; exit 0; }
py=(); for f in "${files[@]}"; do case "$f" in *.py) py+=("$f");; esac; done
failed=()
run() { local name=$1; shift; if "$@" >&2; then echo "$name: ok"; else echo "$name: FAILED (exit $?)"; failed+=("$name"); fi; }
skip() { echo "$1: skipped ($2)"; }
if [ ${#py[@]} -eq 0 ]; then skip isort "no Python files"
elif [ -f .isort.cfg ] || grep -Eqs '^\[(tool\.)?isort\]' pyproject.toml setup.cfg tox.ini; then
  run isort isort --filter-files --check-only "${py[@]}"
else
  skip isort "no isort config; add .isort.cfg or [tool.isort] to pyproject.toml"
fi
if [ ${#py[@]} -eq 0 ]; then skip black "no Python files"
elif grep -Eqs '^\[tool\.black\]' pyproject.toml || [ -f .black ] || grep -qs black .pre-commit-config.yaml; then
  black_force=$(python3 -c 'import tomllib;b=tomllib.load(open("pyproject.toml","rb")).get("tool",{}).get("black",{});print("|".join(v for k,v in b.items() if k in ("exclude","extend-exclude") and isinstance(v,str)))' 2>/dev/null)
  black_args=(); [ -n "$black_force" ] && black_args=(--force-exclude "$black_force")
  run black black --check "${black_args[@]}" "${py[@]}"
else
  skip black "no black config; add [tool.black] to pyproject.toml or a black pre-commit hook"
fi
if [ ${#py[@]} -eq 0 ]; then skip flake8 "no Python files"
elif [ -f .flake8 ] || grep -Eqs '^\[flake8\]' setup.cfg tox.ini || grep -qs flake8 .pre-commit-config.yaml; then
  run flake8 flake8 "${py[@]}"
else
  skip flake8 "no flake8 config; add .flake8, [flake8] to setup.cfg, or a flake8 pre-commit hook"
fi
has=0; for p in prettier.config.* .prettierrc .prettierrc.*; do [ -e "$p" ] && has=1; done
grep -qs '"prettier"' package.json && has=1
grep -qs prettier .pre-commit-config.yaml && has=1
if [ "$has" = 1 ]; then run prettier prettier --check --ignore-unknown "${files[@]}"; else skip prettier "no prettier config; add .prettierrc or a prettier pre-commit hook"; fi
[ ${#failed[@]} -eq 0 ] || { echo "FAILED: ${failed[*]}" >&2; exit 1; }
```

isort needs `--filter-files` when files are passed by name, or it ignores the
skip lists its own pre-commit hook honors. It runs only with a repo config
(`.isort.cfg`, or an `[isort]` / `[tool.isort]` section); with none the block
skips instead of guessing a profile. If isort and black disagree, set
`profile = black` in the repo's isort config -- the profile, not the order,
settles them.

black is called with `--force-exclude` built from the repo's `[tool.black]`
`exclude` and `extend-exclude`, so a named generated file is skipped just as
a directory walk would skip it. The image's flake8 carries only mccabe,
pycodestyle and pyflakes and reads only `setup.cfg`, `tox.ini` and `.flake8`
-- never `pyproject.toml`, and a bare `setup.cfg` without a `[flake8]` section
is packaging or pytest config, not evidence. With no such section and no
flake8 entry in `.pre-commit-config.yaml` the block skips; the repo's own
environment (pre-commit hook or venv) wins, so say so instead of reporting
the image's findings. Prettier needs `--ignore-unknown`, or an explicit path
whose type it cannot infer makes it exit 2.

## git workspaces

When the Backend column of the ticket `CLAUDE.md` says `git`, use this block.
It goes to the worktree root, so paths are root-relative and a run from a
subfolder still sees the whole change. `--diff-filter=d` drops deleted files,
`ls-files -z -o --exclude-standard` adds untracked ones, and `-z` with a
NUL-delimited read keeps every name intact. The `rev-parse --verify` guard
makes a wrong or missing ref fail loudly.

```bash
cd /workspace/<slug>/<repo> || exit 1
toplevel=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "ERROR: not in a git worktree" >&2; exit 1; }
cd "$toplevel" || exit 1
anchor_var="$(printf '%s' "${PWD##*/}" | tr '[:lower:]-' '[:upper:]_' | tr -cs 'A-Z0-9_' '_')_ANCHOR"
anchor=${!anchor_var-}
git rev-parse --verify -q "$anchor^{commit}" >/dev/null || { echo "ERROR: $anchor_var='$anchor' is not a commit in this repo" >&2; exit 1; }
files=(); while IFS= read -r -d '' f; do [ -e "$f" ] && files+=("$f"); done < <(git diff -z --name-only --diff-filter=d "$anchor" --; git ls-files -z -o --exclude-standard)
[ ${#files[@]} -gt 0 ] || { echo "No changed files."; exit 0; }
py=(); for f in "${files[@]}"; do case "$f" in *.py) py+=("$f");; esac; done
failed=()
run() { local name=$1; shift; if "$@" >&2; then echo "$name: ok"; else echo "$name: FAILED (exit $?)"; failed+=("$name"); fi; }
skip() { echo "$1: skipped ($2)"; }
if [ ${#py[@]} -eq 0 ]; then skip isort "no Python files"
elif [ -f .isort.cfg ] || grep -Eqs '^\[(tool\.)?isort\]' pyproject.toml setup.cfg tox.ini; then
  run isort isort --filter-files --check-only "${py[@]}"
else
  skip isort "no isort config; add .isort.cfg or [tool.isort] to pyproject.toml"
fi
if [ ${#py[@]} -eq 0 ]; then skip black "no Python files"
elif grep -Eqs '^\[tool\.black\]' pyproject.toml || [ -f .black ] || grep -qs black .pre-commit-config.yaml; then
  black_force=$(python3 -c 'import tomllib;b=tomllib.load(open("pyproject.toml","rb")).get("tool",{}).get("black",{});print("|".join(v for k,v in b.items() if k in ("exclude","extend-exclude") and isinstance(v,str)))' 2>/dev/null)
  black_args=(); [ -n "$black_force" ] && black_args=(--force-exclude "$black_force")
  run black black --check "${black_args[@]}" "${py[@]}"
else
  skip black "no black config; add [tool.black] to pyproject.toml or a black pre-commit hook"
fi
if [ ${#py[@]} -eq 0 ]; then skip flake8 "no Python files"
elif [ -f .flake8 ] || grep -Eqs '^\[flake8\]' setup.cfg tox.ini || grep -qs flake8 .pre-commit-config.yaml; then
  run flake8 flake8 "${py[@]}"
else
  skip flake8 "no flake8 config; add .flake8, [flake8] to setup.cfg, or a flake8 pre-commit hook"
fi
has=0; for p in prettier.config.* .prettierrc .prettierrc.*; do [ -e "$p" ] && has=1; done
grep -qs '"prettier"' package.json && has=1
grep -qs prettier .pre-commit-config.yaml && has=1
if [ "$has" = 1 ]; then run prettier prettier --check --ignore-unknown "${files[@]}"; else skip prettier "no prettier config; add .prettierrc or a prettier pre-commit hook"; fi
[ ${#failed[@]} -eq 0 ] || { echo "FAILED: ${failed[*]}" >&2; exit 1; }
```

## mypy

`mypy` is never in the image; it comes from the repo's Poetry environment.
Ticket containers install that only for a repo with `bootstrap = true`,
task-agent containers install the project automatically, and `cld run` never
does.

```bash
cd /workspace/<slug>/<repo>/<project_dir> || exit 1
poetry run mypy <target>
```

Run poetry from the folder that holds `pyproject.toml`; from the root it
exits 1 with "Poetry could not find a pyproject.toml file". `<project_dir>`
is the `project_dir` that `cld broker config` prints (default `.`, the repo
root; it is host-local, so the container cannot read `.cld/config.toml`).
Pass an explicit target: without one mypy exits 2 unless
the repo config sets `files`. A missing mypy makes `poetry run` exit 1
("Command not found: mypy") -- same as a type error, so read the message;
report it, install nothing.

## Exit codes

- `black`: `0` clean (write mode too -- look at the diff); `1` a file would be
  reformatted (`--check`); `123` a parse or internal error; `2` a missing path
  or a bad flag.
- `isort`: `0` clean; `1` a file would be reformatted (`--check-only`).
- `flake8`: `1` findings, or flake8's own failure (bad config value, missing
  plugin); `2` a bad command-line flag.
- `prettier`: `0` clean; `1` a file would be reformatted (`--check`); `2` a
  file or path it cannot handle, or a flag it rejects.
- `mypy`: `0` clean; `1` type errors, or `poetry run` found no command; `2` a
  blocking error (syntax error, bad config) or a usage error (no target,
  unknown flag).

Fix the code on `1`; on `2` fix the command, the config or the syntax error.

## Version mismatch

The image pins black, isort, flake8 and prettier; the repo pins its own in
`.pre-commit-config.yaml` or `pyproject.toml`, and they can differ. If the
container reformats a file CI accepts, that is a mismatch. Never `jj restore`
or `git checkout` that file: it also deletes your edits. Review the diff; if
only reflow, undo that hunk by hand or report the mismatch.

To check the whole tree, replace both file arrays with `files=(.)` and
`py=(.)`: prettier accepts a directory, and black and isort need no file list.
