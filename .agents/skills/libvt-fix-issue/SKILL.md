---
name: libvt-fix-issue
description: Use when asked to implement or repair a libvt issue or a failing libvt pull request. Reproduces the defect before editing and verifies the fix at the owning layer.
allowed-tools: ["Bash", "Read", "Grep", "Glob", "Edit", "Write"]
---

# Fix a libvt issue

Pass an issue number or root-cause description in `$ARGUMENTS`. Add
`--no-commit` to leave edits in the working tree.

Use [REVIEW.md](../../../REVIEW.md) for gate order and layer ownership.
Use the [shared references](../libvt-study-issue/references/layer-boundaries-and-sources.md) for
specification and provenance checks. Reuse a study receipt only when its
scope, revision and inputs match.

1. Pin the base and any PR head, and check which worktree owns the branch.
   Reuse a covering PR branch. If its worktree contains user edits, use an
   isolated checkout pinned to that head. Audit the public API, sibling entry
   points and real callers. State the contract flaw and the layer that owns it.
2. Establish the specification or documented contract and verify terms
   before reading external source. Run the regression on the pinned base
   before source edits. For a PR-only bug, also reproduce it on the
   untouched PR head.
3. Make the smallest complete repair at the owner. Check the sibling
   paths that share the invariant. Update examples and public change
   records where the contract changes.
4. Run the regression, break the repaired behavior in disposable work,
   and observe the intended failure. Restore and rerun it. Complete the
   applicable [project gates](../../../.github/CONTRIBUTING.md#the-gates)
   in review order. Keep later gates unverified after a failure until
   the repair passes the affected checks.
5. Review the complete change with `git diff <base> --`. List untracked
   files with `git ls-files --others --exclude-standard` and inspect their
   contents, including symlink targets. Record the base, head, worktree,
   reproduced failure, restored result and remaining gaps. Follow the
   caller's authorization for commits and external updates.
