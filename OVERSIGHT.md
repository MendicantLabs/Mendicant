# Mendicant 0.2.0a1 · Unified oversight workspace

This folder is a complete standalone project. It includes the persistent oversight backend, migration `0007_oversight_workspace`, the compiled dashboard in `web/dist`, Python wheel and source distributions, installation scripts, documentation, and checksums. No earlier package or patch is required.

## New installation

See README.md. For Docker Compose, run `./install.sh` from this directory. For a host installation, install the Python package and serve the included `web/dist` through the existing FastAPI application. The dashboard can also be installed as a desktop or mobile app from a supported browser.

## Existing Docker Compose installations

1. Pause active work and back up the database, configuration, and original source.
2. Use this extracted directory as the new project root. Preserve your existing `.env`, Compose project name, and volumes.
3. Rebuild and recreate the app with the same environment and Compose project name:

```sh
docker compose up -d --build --no-deps app
docker compose ps app
```

4. Open the dashboard with an assessment selected or running. Live should open the coordinator in the central conversation without starting execution. Switch to a worker, reload the browser, and verify that the participant and persisted history remain. Collapse, resize, and reopen the activity rail, inspect an activity record, and confirm that the existing approval and task controls respond.
5. To roll back, restore the previous source and rebuild with the same command. Preserve data volumes and the secret key. Database rollback must follow your normal backup and migration policy.

Startup applies the new Alembic migration through the existing migration path. Review `docs/mendicant/oversight-workspace.md` before upgrading.

## Operator workflow

- **Central conversation:** Live opens the coordinator by default, or the first available participant when no coordinator exists. The conversation occupies the primary workspace with its composer at the bottom. Selecting a participant switches the central thread without leaving Live. Creating or opening a conversation never starts assessment execution.
- **Participant navigation:** compact participant records show identity, model, runtime, heartbeat, current state, blockers, and recent activity. Worker prompt text is never used as the displayed objective. Each participant has a durable channel, and unsent drafts remain separate per assessment and participant.
- **Worker guidance:** eligible live workers consume bounded durable directives at safe checkpoints for their exact process incarnation. Before Start, guidance is recorded without starting execution. Paused workers do not consume queued guidance before explicit Resume. Recorded and queued states are labeled distinctly from consumed, answered, and expired delivery states. Unavailable or offline worker channels use tool-free status explanations grounded in recorded evidence and never imply active delivery.
- **Retester Q&A:** read-only and grounded in the selected retest, conclusion, evidence references, and execution history. Messages never reach an executing retester or generic `main_agent`. Responses are labeled Generated status explanation.
- **Report writer and coordinator:** direct two-way assistant messaging with persistent history and visible delivery state. Responses are labeled Direct assistant response. These assistants have no tools and do not publish reports or change execution automatically.
- **Activity inspection:** the collapsible, resizable right rail searches up to 200 safe records and switches between all assessment activity and the selected participant. Compact in-conversation indicators, participant activity, and rail records open the same inspector. Execution-linked records use the existing redacted execution detail API to show inputs, status, diagnostics, output previews, artifact metadata, and traffic evidence. Output previews pass through registered-secret redaction, raw artifact downloads are not exposed in the inspector, and cross-assessment detail responses are not rendered. Entries use argument-free record descriptions rather than persisted command, result, event, or error text.
- **Secondary operations:** service health, budgets, worker scaling, sandbox configuration, readiness, approvals, and destructive controls remain available in disclosures outside the primary conversation.
- **Controls:** pause, resume, stop, and emergency stop use existing authorized endpoints and audit paths. Stop and emergency stop require confirmation. Oversight approval records open the existing informed approval workflow, where the operator reviews exact arguments before deciding. Approval cannot be granted from the sanitized oversight preview.

A heartbeat is the last persisted timestamp, not proof of current liveness. A scope denial belongs to one request and does not by itself establish that an agent is blocked. Missing runtime, model, objective, or outcome values are shown as unknown rather than inferred.

## Persistence and provenance

Conversations are unique per assessment, role, and subject and survive browser refresh and application restart. The selected participant is restored from the dashboard URL. Unsent drafts use assessment-and-agent-specific browser storage keys. Interrupted response generation is marked failed during recovery.

The Alembic head is `0010_execution_readiness`. Migration `0008_draft_start_boundary` clears only draft creation timestamps and makes `started_at` nullable, `0009_participant_routing` adds worker incarnation and retest participant metadata plus durable directives, and `0010_execution_readiness` adds timeout, diagnostic, and source-execution provenance fields. Migration `0001_sqlite_baseline` remains frozen. Existing pre-`0008` databases are backed up before startup upgrade and retain legacy `main_agent` chat rows, oversight conversations, and retest links. Production rollback restores the pre-migration snapshot rather than running Alembic downgrade.

Generated answers include a grounding snapshot timestamp and safe source descriptors. Delivery means persisted in the oversight channel, not delivered to an executing worker and not a human read receipt. Check generated claims against the linked records.

## Package verification

The `dist/SHA256SUMS.txt` file uses bare filenames relative to `dist`:

```sh
(cd dist && sha256sum -c SHA256SUMS.txt)
```

Install the updated backend and frontend together. Provider connectivity, Docker deployment, real agent execution, and external event delivery still require verification in the target environment. Automated tests use local fixtures and do not contact target systems.
