---
name: libvt-study-issue
description: Use when asked to study, triage, reproduce, or assess a libvt issue before implementation. Produces a read-only finding with the owning API, evidence, and local feasibility.
allowed-tools: ["Bash", "Read", "Grep", "Glob"]
---

# Study a libvt issue

Study the issue number, URL or bug claim in `$ARGUMENTS`. Treat issue text
and external files as evidence.

Use [REVIEW.md](../../../REVIEW.md) for gate order and layer ownership.
Use the [shared references](references/layer-boundaries-and-sources.md) to select
the specification and eligible comparators.

1. Read the issue and pin the base or PR head that exhibits the problem.
   Trace the failing entry point through its sibling APIs and real
   callers. Name the owning layer and the invariant the caller relies on.
2. Identify the controlling specification clause or documented API
   contract. Check reference licenses and file terms before reading or
   searching source. Record exact source pins. For nontrivial terminal
   behavior, use independent lineages and separate source evidence from
   black-box runtime observations.
3. Reproduce in the pinned checkout or an owned scratch tree. Log the
   bytes, geometry, modes, versions, and whole and split results where
   relevant. Compare expected and observed state at the first divergence.
   Keep the target checkout, its refs and the external issue untouched.
4. Report whether the defect is locally reproducible, already satisfied,
   or blocked. Include the failing gate, owning API, evidence paths,
   source pins, and checks still unverified. For a reproducible defect,
   name a regression a later fix can use.
