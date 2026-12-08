# ADR 0007 — A claude-cli Archon runs on its spec alone, and a granted tool works by any path

- **Status:** Accepted (2026-12-08)
- **Amends:** ADR 0006 (its last consequence, on `Read`/`Grep`/`Glob` reach)

## Context

The claude-cli adapter shells out to `claude -p` with its cwd pinned to the scaffold directory.
Two things about that invocation were measured to be wrong on claude 2.1.335, during an
operator's admission gate for a design Archon:

1. **The Archon ran on the operator's context, not only its spec.** The CLI loads, by default:
   the operator's user-level `~/.claude/CLAUDE.md`; every `CLAUDE.md` in a directory above the
   cwd (a scaffold usually sits inside the operator's own repository, so that repo's operating
   guide loaded too); the operator's per-project auto-memory; user-level settings, including
   their hooks and plugins; every skill on the machine (over three hundred in that run); the git
   status and recent log of the enclosing repository; and, when the spec grants no MCP server, the
   account's MCP connectors. All fifteen gate runs carried them, and one Archon's output cited the
   operator repo's `CLAUDE.md` as its authority. An admission gate run that way measures the
   operator's instructions, not the Archon's charter, and a delegation run that way is not the
   Archon that was admitted.
2. **A granted Bash tool worked only by the literal text of its grant.** The CLI matches a
   `Bash(...)` rule as text. A spec granting `Bash(python archons/x/tools/shoot.py *)` refused the
   same tool called as `python "archons/x/tools/shoot.py"`, by its absolute path, through the real
   path behind a junction, or with backslashes: of twelve spellings of one command, one ran. The
   Archon spent up to twelve refused calls per task finding the one spelling that worked.

ADR 0006 also said that, because the cwd is the scaffold, a `Read`/`Grep`/`Glob` grant "only
reaches files under the scaffold". That was not true: a pre-approved, unscoped `Read` in
`--allowedTools` reads any path. Only Bash's read-only commands are held to the working
directories.

## Decision

- **Isolated by default.** Every delegation runs with `--setting-sources project,local` (the
  scaffold's own `.claude/settings.json` still applies; the operator's user settings do not),
  `--disable-slash-commands` (no skills or commands), `--strict-mcp-config` even when the spec
  grants no MCP server (so it gets none), and the CLI env switches
  `CLAUDE_CODE_DISABLE_CLAUDE_MDS`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY` and
  `CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS`. The Archon's instructions are its charter, passed as
  `--append-system-prompt`, as before. An operator who decides an Archon should see their
  context sets `CLAUDE_CLI_OPERATOR_CONTEXT=1` for that deployment. The `ANTHROPIC_API_KEY` scrub
  is unchanged and is not part of that opt-out.
- **Path twins for Bash grants.** When a `Bash(...)` grant names a file by a path relative to the
  scaffold and that file exists, the adapter also pre-approves the same rule with that path
  spelled every other way: quoted, absolute under the scaffold, absolute after resolving links,
  and on Windows with backslashes and as a Git Bash `/c/...` path. Every twin names the one file
  the spec granted; nothing else is widened. A grant with no such path passes through unchanged.

## Consequences

- A deployment scaffolded after this change runs without the operator's context. A running
  deployment keeps its old `server.py` until it is re-scaffolded, so nothing changes under an
  Archon mid-tenure; the operator decides when each one moves.
- An Archon that depended on something in the operator's context (a convention from a
  `CLAUDE.md`, a skill) loses it. That dependency belonged in its charter, where admission can see
  it; re-gating an admitted Archon after re-scaffolding is the operator's call.
- The operator's user-level hooks no longer run inside an Archon's session. Guards an operator
  needs there belong in the scaffold's project settings.
- Confining `Read`/`Grep`/`Glob` to particular directories is still not something this adapter
  does: a path-scoped grant in the spec, or the operator's project settings, is where that lives.
