# Development Notes

## Repository Boundary

`SloppyLogExplorer/` is the implementation repository. The parent `EthosLua`
workspace is orchestration-only, and sibling repositories are read-only
references unless explicitly targeted.

## Core Commands

- Install for development:
  `python -m pip install -e .[dev]`
- Run tests:
  `python -m pytest`
- Run the app from source:
  `python main.py`
- Source smoke test:
  `python main.py --smoke-test`
- Validate a log from the package entry point:
  `python -m sloppy_log_explorer --validate-log "{LOG_PATH}"`
- Build the Windows release executable:
  `.\build_windows.bat`

## GitHub Issue Workflow

1. Match the issue URL to the intended repository. Review the live issue,
   comments, related PRs and any relevant [packet](../prompts/issues/README.md).
   Check the PR head repository and branch, including forks. Resolve conflicts
   with the requested target before editing. Skip completed work unless the
   user requests a regression investigation.
2. Check `git remote -v` and `git worktree list`. Use the verified branch's
   checkout. For a new branch, start from the intended repository's current
   `main`. Use `{prefix}/{N}-{short-slug}` with `feature` for enhancements,
   `fix` for bugs, `docs` for documentation and `chore` for maintenance.
   Leave unrelated edits in place and use a separate worktree if needed.
3. Run preflight in the selected checkout before editing. Set `{kind}` to
   `enhancement`, `bug`, `docs` or `chore`. Set `{verified-branch}` from
   the evidence above.

   `python tools/session_preflight.py --mode issue --issue-number {N} --issue-kind {kind} --slug {short-slug} --target-branch "{verified-branch}"`

   Without an explicit target the tool requires the conventional branch
   from step 2. It checks local state only. It blocks `main`, detached HEAD,
   branch mismatches and uncommitted changes. To resume, inspect staged,
   unstaged and untracked files. Append `--resume` only if all changes
   belong to this issue. The flag acknowledges your review and cannot
   override branch checks or apply to a release.
4. When sharing a fix, target `main` and use a closing keyword such as
   `Closes #{N}` for the issue resolved. Let the merge close it.

## Release Workflow

Update `pyproject.toml` and `CHANGELOG.md` on `release/v{version}`.
Follow the [Windows release procedure](../prompts/templates/RELEASE_RESOLUTION_TEMPLATE.md)
for local preparation, including recording the clean source, exercising the
packaged executable, and verifying the ZIP. It also covers readback after
authorized publication.

For a local onedir archive, pass the directory explicitly:
`python tools/package_release.py --dist-dir dist/SloppyLogExplorer`.

## Versioning

- `[project].version` in `pyproject.toml` is the only release version source.
- Use semantic versioning.
- Do not add a separate `VERSION` file.

## Generated Files

The following are local outputs and should remain ignored:

- `.venv/`, `build/`, `dist/`, `validation_artifacts/`
- `*.spec`, `*.log`, `*.zip`, `*.wav`, `*.egg-info/`
