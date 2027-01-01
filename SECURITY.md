# Security Policy

## Scope

Mendicant is an authorized security testing platform. Vulnerabilities in
Mendicant itself (the framework, CLI and web console, persistence layer,
authorization and approval gates, sandbox containment, or packaging) are in
scope for private disclosure.

Vulnerabilities you find in other systems while using Mendicant belong to
those systems' owners; follow your engagement rules and their disclosure
policies. Read the [Threat model and boundaries](docs/SECURITY.md) before
running an engagement.

## Reporting a vulnerability

Use GitHub private vulnerability reporting on
`https://github.com/MendicantLabs/Mendicant`: go to the **Security** tab and
choose **Report a vulnerability** (or open
`https://github.com/MendicantLabs/Mendicant/security/advisories/new`).

Do not file a public issue for a security problem, and do not include
credentials, real assessment data, engagement scopes, or unauthorized
target information in any report.

## What to include

- Mendicant version (`mendicant admin status --json` output helps).
- Python version, operating system, SQLite version, and deployment mode
  (Docker Compose or host Python).
- A minimal reproduction using fixture mode where possible.
- Impact assessment, especially anything touching authorization, approval
  gates, evidence integrity, containment, or engagement isolation.

## Supported versions

Only the latest pre-1.0 release receives security fixes. There are no
long-term support branches yet.
