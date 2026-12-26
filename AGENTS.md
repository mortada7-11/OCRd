# OCRd — Agent Instructions

## Agent skills

### Issue tracker

Issues and specs live as local markdown files under `.scratch/`, which Git ignores. See `eval/agents/issue-tracker.md`.

### Triage labels

Uses the default triage labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `eval/agents/triage-labels.md`.

### Domain docs

Single-context layout: root `GLOSSARY.md` and `docs/adr/`. See `eval/agents/domain.md`.

### Architecture

Read `ARCHITECTURE.md` before exploring code: it maps the entry points, the document and API request flows, every module, and the boundaries between them. When you add, move or remove a module, update its code map in the same change.

### Development environment

In a new environment, or when a command or test fails or is skipped because a tool or package is missing, follow `eval/agents/dev-environment.md`: it checks what is installed and sets up the rest.

### Docker

When a `docker` command reports the engine is unreachable (e.g. `failed to connect to the docker API`), run `docker desktop start --timeout 300`, which returns once the engine is up, then retry. The tests skipped on Windows (LibreOffice, bubblewrap, prlimit, veraPDF, `promtool`, simultaneous finalizes, and S3 without `OCRD_TEST_S3_ENDPOINT_URL`) run in the Linux container described in `tools/linux-tests/Dockerfile`. The tests in `tests/test_deployment.py` that check the Compose files need the `docker compose` command, but no running engine. That container does not have it and skips them, so run them on Windows or in WSL.

### Engineering workflow

Before evaluating an OCR change or adding a skill pack, read [Engineering workflow](eval/agents/engineering-workflow.md).
