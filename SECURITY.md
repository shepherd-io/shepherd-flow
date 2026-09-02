# Shepherd Security Policy

Shepherd takes security seriously. This document describes how to report a vulnerability and what is in scope.

## Reporting a Vulnerability

**Do not open a public issue for security vulnerabilities.** Report privately via:

- [GitHub Security Advisories](https://github.com/shepherd-io/shepherd-flow/security/advisories/new) (preferred)
- Email: `security@mumu.studio`

You should receive an acknowledgement within 72 hours. We do **not** currently operate a bug bounty program.

A useful report includes:

- A concise description and severity assessment.
- The affected component, identified by file path and line range (e.g. `src/shepherd/security/self_guard.py:120-145`).
- Environment details (version, commit SHA, OS, Python version).
- A minimal reproduction against `main` or the latest release.
- Whether the issue crosses a declared security boundary (see below).

## Security Model (Brief)

Shepherd is a multi-agent framework whose agents can execute tools on the host. The following are load-bearing boundaries:

1. **SelfGuard** (`src/shepherd/security/self_guard.py`) — tool-level interception of self-restart, self-modification, and protected-directory writes. Bypasses or escapes are in scope.
2. **Approval engine** — P0/P1/P2 risk-graded approval cards for sensitive operations. Fail-open or authorization bypasses are in scope.
3. **Credential handling** — `.env` / credential files must never be committed or logged. Exfiltration of secrets via tool output or logs is in scope.
4. **Gateway external surfaces** — Feishu / CLI / Flute adapters must enforce their documented authorization model. Unauthorized access to agent dispatch or approvals is in scope.

In-process heuristics (keyword filters, pattern scanners) are **not** treated as security boundaries on their own — defeating a heuristic without crossing one of the boundaries above is generally out of scope, though still welcome as a regular issue.

## Disclosure

- **Coordinated disclosure window:** 90 days from report, or until a fix is released, whichever comes first.
- **Channel:** the GitHub Security Advisory thread or email correspondence.
- **Credit:** reporters are credited in release notes unless anonymity is requested.

## Out of Scope

- Prompt injection per se, without a chained security outcome (e.g. arbitrary tool execution or data exfiltration).
- Reports that require pre-existing write access to operator-owned configuration or credential files.
- Public exposure of a gateway without authentication/VPN/firewall — that is an operator configuration choice.
