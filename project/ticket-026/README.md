# Ticket 026 — Governed ticket allocation for Taskinity Python

- **ID**: ticket-026
- **Owner**: agent:codex
- **Status**: IN_PROGRESS
- **Workflow state**: PUBLICATION
- **Created**: 2027-01-01

## Goal and scope

Adopt the published ticket allocator in Taskinity Python while keeping all existing branches, local content and the test matrix. The first adoption uses the published revision `b29554389ba633e16f59b988178a98a5dcc9c2ff` of wellmanifest/new-project. The Python package stays at 0.4.5.

## Acceptance criteria

- [x] AC-01 — Verify the annotated release, the 130 pinned files and the complete 144-path installer receipt. Preserve all 26 original branches and local content.
- [x] AC-02 — Confirm all four Python checks and both governance jobs match the protected registry. Check the owner setting for newly merged branches.
- [ ] AC-03 — Run the product suite and governance checks, then verify independent approval and the actual merge against the submitted head.

## Package checks

The packaging controller added only `pyproject.toml` to this ticket. The pytest plugin runs the pinned gate. All 89 existing Python files keep their previous formatting rules. Black and isort leave the named upstream files unchanged because the lock verifies their exact content. Flake8 still checks the entire checkout.

## Authorization and limits

The owner authorized this migration under [PLF-44526](https://github.com/taskinity/python/issues/43). The local release and terminal worktree records remain intact. The independent Validator controls approval and publication. Package publishing and production changes stay on HOLD.
