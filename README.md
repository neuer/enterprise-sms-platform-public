# Enterprise SMS Management Platform

**`Self-hosted`** · **`Security-First`** · **`Built with OpenAI Codex`** · **`v1.6.0`**

A self-hosted enterprise SMS governance platform for API-based and operator-initiated messaging. It centralizes credentials, policy enforcement, approvals, quotas, delivery processing, audit evidence, and operational controls between internal systems and an SMS provider.

The API accepts verification codes and notifications. Operators can send notifications by entering or pasting recipients. File-based recipient imports, trial sends, and marketing sends have been retired. Existing installations should follow the [upgrade checks](docs/runbooks/send-retirement.md) before migration.

The [Qingluan notification gateway](docs/d132/README.md) adds REST v2, MCP, and notification approvals. All gateway features default to off. The current release allows synthetic traffic in isolated development and test environments only.

> **AI-native development showcase — This entire system was developed 100% from the ground up with OpenAI Codex. It demonstrates how a senior data-center information-security administrator and cybersecurity architect, without a traditional software-development background, can use Codex to build a complex, security-sensitive system with production-grade engineering controls.**

The repository is a reference implementation and an engineering case study. Its source, tests, and deployment contracts do not by themselves certify any specific installation for production use; each operator remains responsible for infrastructure hardening, external TLS, secret custody, network policy, backup validation, and acceptance testing.

## AI-Native Showcase

This project treats AI-assisted development as a controlled engineering process rather than unrestricted code generation. Codex was used throughout requirements analysis, architecture, implementation, testing, security review, documentation, and release automation. The maintainer supplied the operational threat model, compliance constraints, failure semantics, and final approval for every security-sensitive decision.

The working model is deliberately evidence-driven:

- Requirements, API contracts, database schema, vendor protocol details, and security invariants are versioned alongside the code.
- Changes are isolated in short-lived Git worktrees and evaluated with targeted tests, static analysis, contract checks, and risk-based CI gates.
- High-risk behavior—especially irreversible message delivery, credential handling, authorization, and personal-data processing—is designed to fail closed when state cannot be verified.
- AI output is treated as untrusted until it is reviewed against repository policy and supported by repeatable evidence.

The result is intended to be a practical example of how infrastructure and security professionals can translate domain expertise into maintainable software with Codex while retaining human accountability.

## Enterprise Security Features

| Control area | Implemented approach |
| --- | --- |
| Personal-data protection | Phone numbers are persisted as an AES-256-GCM ciphertext, an HMAC-SHA256 lookup value, a masked display value, and a key version. Plaintext phone numbers are prohibited in databases, files, queues, caches, logs, metrics, and audit payloads. |
| Sensitive-content handling | With the default verification-message policy, the stored display text masks standalone 4–8 digit OTPs. Billing and delivery use the original content. The platform encrypts consume-on-read report and reply payloads before parsing. Recovery checks capture integrity and replay eligibility before retrying a failed parse. |
| Secret containment | Runtime credentials are file-backed secrets by default. API, workers, migration jobs, database roles, and Redis broker/auth/control domains receive only the credentials required for their responsibilities. |
| Injection and untrusted-input defenses | FastAPI/Pydantic request validation, SQLAlchemy-bound persistence, constrained template rendering, request size limits, sensitive-word controls, and spreadsheet-formula neutralization reduce injection exposure. Callback, LDAP, and vendor egress paths apply explicit target policy, redirect restrictions, response limits, and DNS/private-address checks. |
| Reliable, non-duplicating delivery | PostgreSQL is the system of record. Transactional Outbox events, stable idempotency keys, leases, and fencing tokens coordinate asynchronous work. A provider timeout or network failure becomes `uncertain` and is never automatically resent. |
| Authentication and authorization | API clients use scoped API keys; operators use explicit local or AD providers, JWT sessions, server-authoritative account state, role and ownership checks, login throttling, and step-up authentication for high-risk actions. Self-approval is prohibited. |
| Auditability and least privilege | Security-relevant writes and sensitive reads produce correlated audit facts. Runtime database roles cannot update, delete, or truncate the audit log and do not own the schema. Audit records exclude phone numbers, message bodies, tokens, and secrets. |
| Runtime hardening | Long-running containers are non-root, read-only, capability-dropped, resource-bounded, and configured with `no-new-privileges`. Production traffic is expected to enter through an approved external TLS terminator. |
| Supply-chain controls | CI includes Python and frontend tests, coverage gates, Bandit SAST, Trivy vulnerability/misconfiguration/secret/license scanning, contract checks, protected-path review, and independently scanned final images for release candidates. |

These controls reduce risk; they are not a claim of immunity from data leakage, injection, supply-chain compromise, misconfiguration, or implementation defects. See [SECURITY.md](SECURITY.md) for the authoritative threat model, invariants, review scope, and private disclosure process.

## Architecture & Tech Stack

```mermaid
flowchart LR
    Systems["Internal systems<br/>API Key"] --> API["FastAPI API"]
    Users["Operators<br/>Local or AD identity"] --> Web["Vue 3 Web UI"]
    Web --> API
    API <--> PG["PostgreSQL 16<br/>authoritative state"]
    API <--> AuthControl["Redis 7<br/>auth and control domains"]
    PG --> Outbox["Transactional Outbox dispatcher"]
    Outbox --> Broker["Redis 7<br/>broker domain"]
    Broker --> Realtime["Celery realtime worker"]
    Broker --> Bulk["Celery bulk worker"]
    Broker --> Callback["Celery callback worker"]
    Broker --> Report["Celery report worker<br/>realtime-report"]
    Beat["Single-instance scheduler"] --> Broker
    PG -->|Startup schedule| Beat
    Realtime --> Adapter["SMS vendor adapter"]
    Bulk --> Adapter
    Report --> Adapter
    Report <--> PG
    Adapter --> Provider["Current SMS provider"]
    Callback --> Applications["Application webhooks"]
    Realtime <--> PG
    Bulk <--> PG
    Callback <--> PG
```

| Layer | Technology and responsibility |
| --- | --- |
| Backend | Python 3.12, FastAPI, Pydantic, SQLAlchemy 2.x async, asyncpg, Alembic |
| Asynchronous processing | Celery 5, Redis broker, PostgreSQL Transactional Outbox, dedicated realtime, bulk, report-polling, and callback workers, single-instance scheduler |
| Data | PostgreSQL 16 as the authoritative state and usage ledger; Redis 7 for isolated broker, authentication, and reconstructable control projections |
| Frontend | Vue 3, Vite, TypeScript, Pinia, Element Plus, ECharts |
| Identity | Local credentials with Argon2id, configurable AD/LDAP via ldap3, scoped API keys, JWT session controls |
| Cryptography | AES-GCM authenticated encryption, HMAC-SHA256 indexes and signatures, versioned key handling |
| Deployment | Docker Compose, Nginx, non-root containers, file-backed secrets, cold-standby runbooks |
| Verification | pytest, pytest-asyncio, Hypothesis, coverage gates, Vitest, mypy, vue-tsc, Ruff, Bandit, Trivy |

The current release integrates one SMS provider behind a single adapter boundary. A safe routing contract now persists vendor identity and attempts, and forbids automatic failover after `uncertain` or `submitted`. A second production provider is still not onboarded.

## Roadmap

The roadmap distinguishes existing foundations from the next engineering milestone:

| Milestone | Current baseline | Planned outcome |
| --- | --- | --- |
| **Asynchronous message queues integration.** | Baseline implemented with PostgreSQL Outbox, Redis broker, Celery workers, queue isolation, retries, leases, and fencing. | Continue failure-recovery validation, back-pressure controls, observability, and high-availability deployment guidance. |
| **Multi-vendor failover routing.** | Routing decisions and vendor attempts are persisted; failover is allowed only on a deterministic pre-invoke failure or an explicit rejection marked safe to fail over. `uncertain` never switches providers. | Onboard a second production adapter with isolated credentials, QPS, balance and receipt domains; keep dual-control resend as the only manual vendor change after unknown results. |
| **Automated vulnerability reviews & comprehensive unit testing.** | CI already runs risk-based tests, coverage checks, SAST, dependency, secret, license, and configuration scans. | Expand recurring vulnerability review, adversarial test coverage, property/concurrency/fault-injection suites, and regression evidence for security-critical paths. |
| **Infrastructure-as-code (IaC) deployment documentation.** | Host provisioning, secret bootstrap and storage initialization tools ship alongside Docker Compose, the release manager, backup tools and recovery runbooks. See the [host provisioning guide](docs/runbooks/host-iac-provisioning.md). | Validate each installation’s TLS and network policy, backup recovery, and disaster recovery against its approved topology. |

Roadmap items describe intent, not release commitments. Security invariants and compatibility requirements take precedence over delivery dates.

## Open Source Philosophy

The project's long-term commitment is to remain permanently free and open source. Its purpose is to give traditional IT infrastructure, data-center operations, and cybersecurity professionals a concrete reference model for adopting AI-assisted coding without abandoning operational discipline, security review, or human accountability.

Contributions should improve reusable engineering knowledge as well as code: clear requirements, explicit trust boundaries, tests for failure behavior, reproducible deployment evidence, and documentation that an operator can audit.

> **License:** This repository's own source code and documentation are licensed under the OSI-approved **Apache License 2.0** ([LICENSE](LICENSE) and [NOTICE](NOTICE)). Third-party runtime, build, and container dependencies remain subject to their respective upstream open-source licenses. Adopting or deploying this software does not transfer operational or compliance responsibility; each operator remains accountable for host hardening, secret custody, TLS termination, and regulatory acceptance.

## Local Mock Environment

To start the local stack, use Docker Engine with Compose v2 and Buildx, Python 3, OpenSSL, curl, and the standard host shell utilities. The containers supply the application runtimes. Local development checks also use Python 3.12, `uv`, and Node.js 24.

```bash
scripts/local_test.sh prepare
scripts/local_test.sh up
scripts/local_test.sh status
```

The script permits only development settings with the mock AD provider and a mock SMS provider. It generates random local credentials into Git-ignored files with restrictive permissions and does not print them to the terminal. See [docs/LOCAL_TESTING.md](docs/LOCAL_TESTING.md) for the full procedure.

## Verification

Enable this repo's git pre-commit / pre-push hooks once, then run the
change-aware development gate before committing:

```bash
scripts/install_git_hooks.sh
scripts/dev_check.sh --changed
```

The complete G2 verification stack is reserved for protected changes, release candidates, or explicit reproduction of CI failures:

```bash
bash scripts/verify_all.sh
```

Passing repository checks is evidence for a specific source revision; it is not proof that an external deployment is correctly configured or production-ready.

## Documentation

- [PRD.md](PRD.md) — product requirements and current scope
- [openapi.yaml](openapi.yaml) — HTTP API contract
- [schema.sql](schema.sql) — canonical database schema
- [docs/vendor-api.md](docs/vendor-api.md) — provider protocol and mock contract
- [docs/TRACEABILITY.md](docs/TRACEABILITY.md) — requirement-to-implementation traceability
- [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) — executable acceptance matrix
- [MAINTENANCE.md](MAINTENANCE.md) — development, CI, test deployment, and release workflow
- [CONTRIBUTING.md](CONTRIBUTING.md) — contribution requirements
- [SECURITY.md](SECURITY.md) — security policy and private vulnerability reporting

## Responsible Disclosure

Do not report unpatched vulnerabilities in a public Issue. Use GitHub's private **Report a vulnerability** workflow and follow [SECURITY.md](SECURITY.md). Never include real phone numbers, credentials, customer data, internal addresses, or production evidence in a report.
