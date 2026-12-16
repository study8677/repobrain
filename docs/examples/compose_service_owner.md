# Map a Compose service name to a checkout without guessing

A web client calls `http://payments:8080/refund`. The code that serves it lives
in a checkout whose repository id is `billing-api`. `payments` is a Compose
service name, so it is not evidence of a repository by itself. `rb-context`
already reports the client host as the record's `scope` and links the call to
`POST /refund` only as a `candidate` ("service routing unverified").

This example adds one piece of trusted evidence: a Compose `build.context` that
is exactly a member root from the project manifest. It stays read-only. It does
not run Docker, open a network connection or walk sibling directories.

## Fixture

```text
shop/
  project.json
  deploy/compose.json
  web/                    # member "web"
    src/refund.py
  services/billing-api/   # member "billing-api"
    src/server.py
    worker/run.py
  services/ledger/        # member "ledger"
    src/ledger.py
  vendor/fraud/           # a Git checkout that is NOT in the manifest
    src/score.py
```

`project.json`:

```json
{
  "project": "shop",
  "members": [
    {"id": "web", "root": "web"},
    {"id": "billing-api", "root": "services/billing-api"},
    {"id": "ledger", "root": "services/ledger"}
  ]
}
```

The Compose file, shown as YAML. The script reads the same model as JSON, which
Compose also accepts and which `docker compose config --format json` prints.
Paths are relative to the Compose file's directory (`deploy/`).

```yaml
services:
  payments:
    build:
      context: ../services/billing-api
    networks:
      default:
        aliases: [accounts]
  ledger:
    build: ../services/ledger
    networks:
      default:
        aliases: [accounts]
  cache:
    image: redis:7
  fraud:
    build:
      context: ../vendor/fraud
  worker:
    build:
      context: ../services/billing-api/worker
```

`web/src/refund.py` calls `requests.post("http://payments:8080/refund", ...)`
and `services/billing-api/src/server.py` declares `@app.post("/refund")` on
line 4.

## Result

```bash
python docs/examples/compose_service_owner.py \
    --project shop/project.json --compose shop/deploy/compose.json \
    --host payments:8080 --host accounts:9000
```

| Service | Repository | Build context | Reason |
| --- | --- | --- | --- |
| cache | unresolved | - | image only; no build context in this project |
| fraud | unresolved | ../vendor/fraud | build context is outside the project manifest |
| ledger | ledger | ../services/ledger | build context is the member root |
| payments | billing-api | ../services/billing-api | build context is the member root |
| worker | unresolved | ../services/billing-api/worker | build context is inside a member, not its root |

```json
{"host": "payments", "repo": "billing-api", "services": ["payments"], "reason": "build context is the member root"}
{"host": "accounts", "repo": null, "services": ["ledger", "payments"], "reason": "ambiguous alias; several services answer to this name"}
```

So `POST http://payments:8080/refund` in `web:src/refund.py` resolves to
`billing-api:src/server.py:L4`, the `@app.post("/refund")` handler.

What stays unresolved, and why:

- **Image-only service** (`cache`): nothing in the project says which source
  built `redis:7`.
- **Out-of-scope context** (`fraud`): `vendor/fraud` is a real Git checkout on
  disk, but it is not a manifest member. The manifest is the trust boundary, so
  the example does not add it.
- **Ambiguous alias** (`accounts`): two services answer to the same network
  alias. The example lists both and picks neither.
- **Nested context** (`worker`): the context is inside `billing-api` but is not
  its root. That is probably the same repository, but it is not an exact match,
  so the example reports it rather than guessing.

## Why a Kubernetes Service selector is not enough

A Service selector such as `app: payments` only matches labels on running Pods.
Labels are free text set by whoever wrote the Deployment, and the Pods run an
image reference, not a source tree. Two repositories can build images with the
same labels, and one image can be retagged. To prove ownership you need build
provenance that points back to a checkout, for example an exact build context
like the one above, or an image label such as
`org.opencontainers.image.source` together with the revision it was built from.
The selector can tell you which Pods receive traffic, not which repository
wrote the code.

## Validate

```bash
pytest -q engine/tests/test_compose_service_owner.py engine/tests/test_project_pipeline.py
```

The test builds this fixture with temporary Git checkouts, resolves members with
`resolve_scope`, checks every row above, locates the client and server records
with `extract_relations`, and confirms the checkouts stay clean.
