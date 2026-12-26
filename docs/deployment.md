# Production Deployment Guide

This guide covers deploying the `orrery-assistant` agent platform to
Kubernetes with a shared Postgres session store, rolling updates, and
autoscaling. For local development, see [`getting-started.md`](getting-started.md)
and the `docker compose --profile demo up -d --build` demo stack instead.

---

## Prerequisites

- A Kubernetes cluster (>= 1.25)
- `kubectl` and `helm` (>= 3.12) configured against the cluster
- A container registry account (GHCR, ECR, GCR, …) that the cluster can pull from
- A PostgreSQL database reachable from the cluster
- LLM provider credentials (Google AI Studio / Vertex / Anthropic / OpenAI)

---

## Architecture

```mermaid
graph TD
    ING[Ingress<br/>nginx / GLB]
    ING --> DEP[orrery-assistant Deployment<br/>2-6 replicas, HPA]
    DEP --> PG[(Postgres<br/>shared sessions)]
    DEP --> OBS[Prometheus + Loki + Tempo<br/>scrape :9100]
    DEP --> LLM[LLM providers<br/>egress HTTPS]
```

The chart ships one Deployment: the HTTP front door
(`uvicorn orrery_assistant.app:api`), which also serves the web console when
`ORRERY_WEB_CONSOLE_ENABLED=true`. The only other Deployment is the optional
Google Chat Pub/Sub worker (`pubsubWorker.enabled`), same image, scaled
independently. Both share the Postgres session store. The Slack bot and the
HTTP-mode Google Chat bot are not part of the chart; run them yourself from
the same image if you need them.

---

## Step 1 — Build and push the image

The [Release & Publish](https://github.com/BAHALLA/orrery/blob/main/.github/workflows/release.yml)
workflow publishes multi-arch images to GHCR on every push to `main` (`:latest`,
`:sha-<short>`) and on every `v*.*.*` tag (`:X.Y.Z`, `:X.Y`), signed with cosign.
For out-of-band builds:

```bash
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  -f Dockerfile \
  -t ghcr.io/bahalla/orrery:0.20.1 \
  --push .
```

---

## Step 2 — Provision Postgres

The Slack bot and the orrery-assistant share a `DatabaseSessionService`
instance. The platform supports only **in-memory** (no `DATABASE_URL`) or
**PostgreSQL** (`DATABASE_URL` set) stores — SQLite is not supported.
Multi-replica deployments **require** PostgreSQL; without a `DATABASE_URL`
sessions are in-memory and lost on restart.

When `DATABASE_URL` **is** set but the database is unreachable or unusable at
startup, the process **fails fast** (`DatabaseUnavailableError`) rather than
silently degrading to an in-memory store. This is deliberate: a silent fallback
would let a pod report healthy while trapping sessions in local memory —
split-brain across replicas, and permanent loss on restart. The failure keeps
the pod in `CrashLoopBackOff` until Postgres is genuinely ready. For **local
development only**, set `ORRERY_DB_ALLOW_INMEMORY_FALLBACK=1` to restore the
graceful in-memory fallback; never set it in production.

Create a database and user:

```sql
CREATE USER agents WITH PASSWORD '<strong-password>';
CREATE DATABASE agents OWNER agents;
GRANT ALL PRIVILEGES ON DATABASE agents TO agents;
```

The chart's default NetworkPolicy allows egress out of the cluster only to
public addresses on port 443. For a database outside the cluster, add your own
egress policy or set `networkPolicy.enabled: false`.

Then expose the URL to the cluster via a Secret:

```bash
kubectl -n orrery create secret generic orrery-assistant-secrets \
  --from-literal=DATABASE_URL="postgresql+asyncpg://agents:<pw>@postgres.orrery.svc.cluster.local:5432/agents" \
  --from-literal=GOOGLE_API_KEY="$GOOGLE_API_KEY"
```

For production, prefer **External Secrets Operator** syncing from AWS
Secrets Manager / GCP Secret Manager / HashiCorp Vault, or **Sealed
Secrets** for a GitOps flow — do not commit the Secret manifest.

Orrery reads secrets once at startup, so a rotated secret takes effect after a
restart (`kubectl rollout restart`), whether it comes from the environment or
a mounted file. Prefer short-lived credentials where a target offers them:
Workload Identity for Google APIs, and `auth: {type: token_exchange}` for MCP
servers ([per-user credentials](integrations/mcp.md#per-user-credentials)).

ADK's `DatabaseSessionService` is built on SQLAlchemy and the schema
is created automatically on first use. You do **not** need to run a
migration step.

### Single node (Docker Compose)

One replica still needs PostgreSQL for conversations to survive a restart: a
container restart (a nightly package update bouncing Docker, say) otherwise
loses every session. A small Postgres container on a named volume is enough:

```yaml
services:
  orrery-db:
    image: postgres:17-alpine
    environment:
      POSTGRES_USER: orrery
      POSTGRES_DB: orrery
      POSTGRES_PASSWORD_FILE: /run/secrets/orrery_db_password
    secrets: [orrery_db_password]
    volumes: [orrery-db:/var/lib/postgresql/data]
    networks: [orrery-db]                # internal only, no published port
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U orrery -d orrery"]
      interval: 5s
      retries: 12
    restart: unless-stopped

  orrery:
    environment:
      # Every file here named like an env var is loaded at startup, so the
      # URL never appears in the container's environment (docker inspect).
      # A directory of its own: an unusable file in it stops startup, and
      # /run/secrets would also receive any other (binary) secret you add.
      ORRERY_SECRETS_DIR: /run/secrets/orrery
    secrets:
      - source: orrery_database_url
        target: /run/secrets/orrery/DATABASE_URL
    depends_on:
      orrery-db: {condition: service_healthy}
    # The DB network is internal; the default one keeps egress (model API,
    # identity provider) and published ports working.
    networks: [default, orrery-db]
    restart: unless-stopped

secrets:
  orrery_db_password:
    file: ./secrets/orrery_db_password    # the password alone
  orrery_database_url:
    file: ./secrets/orrery_database_url   # postgresql+asyncpg://orrery:<password>@orrery-db:5432/orrery

volumes: {orrery-db: {}}
networks:
  orrery-db: {internal: true}
```

- **The password is written twice, in two files.** Postgres reads it bare;
  Orrery reads it inside the URL, where characters such as `@`, `:`, `/` or
  `%` must be percent-encoded. A password of letters and digits
  (`openssl rand -hex 24`) avoids the question. Keep both files out of
  version control.
- **The URL file must be readable by uid 1000.** Plain Compose mounts a
  file secret with the host file's owner and mode (it ignores `uid`/`mode`),
  and the image runs as uid 1000. If it cannot read the file, Orrery
  refuses to start: `chown 1000
  secrets/orrery_database_url && chmod 0400 secrets/orrery_database_url`.
  Postgres reads its password file as root, so `0600` is fine there.
  Under rootless Docker, Podman or `userns-remap`, container uid 1000 maps to
  another host uid: use that one (`podman unshare chown 1000 …`). `chown`
  needs `sudo` unless your own uid is 1000.
- **An unusable secrets directory or file stops startup.** If
  `ORRERY_SECRETS_DIR` is set, the directory must exist and be listable: a typo
  or an unmounted volume is an error, so unset the variable on an instance
  that has no secret files. For any entry in it named like a variable, so is a
  dangling symlink or a file that is unreadable (for any reason), not UTF-8,
  over 64 KiB, or holding a NUL byte. Subdirectories and hidden entries are
  skipped. Keep that directory for variable values only. Orrery refuses to
  start rather than run as if `DATABASE_URL` were unset (which would mean
  in-memory sessions again). The error names the path, never a value, and,
  when a permission is the cause, the uid.
- **One database per instance.** Two instances (a lab and an ops console)
  get two databases, or two Postgres containers: sessions, memory and the
  agent catalog are not namespaced by instance.
- **Keep fail-fast on.** Don't set `ORRERY_DB_ALLOW_INMEMORY_FALLBACK`. The
  `service_healthy` condition orders the start, and if the database is still
  unreachable the container exits and `restart` retries it, instead of
  serving chats from memory that the next restart will lose.
- **The learning sandbox may use it.** `ORRERY_LEARNING_MODE` accepts
  `DATABASE_URL`, and it never keeps long-term memory: no memory service, no
  `MemoryPlugin`, no `load_memory` tool, all refused at startup. Recall is
  keyed by the learner, not the scenario, so it would replay an earlier
  attempt's answers. The same goes for `user:` state: the ops journal (notes
  and preferences per learner) is left out of the coordinator in learning
  mode, and a tree that still reaches a tool marked `cross_session` is
  refused. Sessions persist; recall doesn't.
- **Outside the sandbox**, `ORRERY_LONG_TERM_MEMORY=false` gives the same
  result: durable chats, no lasting memory and no ops journal (see
  [Cross-session memory](memory.md#turning-it-off)).
- **Back it up** like any database (`pg_dump` on a schedule): conversations
  name people and systems.

---

## Step 3 — Install via Helm

```bash
# Pull options
helm show values deploy/helm/orrery-assistant > my-values.yaml

# Edit my-values.yaml — at minimum set image.tag and existingSecret.
# image.tag defaults to the chart's appVersion, so pinning it is optional
# when the chart and the image you want are the same release.

helm upgrade --install orrery-assistant \
  deploy/helm/orrery-assistant \
  --namespace orrery --create-namespace \
  -f my-values.yaml
```

Recommended override file:

```yaml
image:
  repository: ghcr.io/bahalla/orrery
  tag: "0.20.1"  # bare semver — the published tags carry no leading "v"

# Use the Secret created in Step 2 instead of storing values in the chart.
existingSecret: orrery-assistant-secrets

config:
  MODEL_PROVIDER: gemini
  MODEL_NAME: gemini-3.6-flash
  KAFKA_BOOTSTRAP_SERVERS: kafka.data.svc.cluster.local:9092
  PROMETHEUS_URL: http://prometheus.observability.svc.cluster.local:9090
  ORRERY_WEB_CONSOLE_ENABLED: "true"   # serve the web console at / (default off)

# Sessions and pending approvals in Postgres (DATABASE_URL from Step 2).
# Required for more than one replica: the chart refuses to render
# autoscaling on the in-memory backend, and the server refuses to start
# as a replica without DATABASE_URL.
persistence:
  backend: postgres

autoscaling:
  enabled: true
  minReplicas: 2
  maxReplicas: 6
  targetCPUUtilizationPercentage: 70

ingress:
  enabled: true
  className: nginx
  hosts:
    - host: agents.example.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: agents-tls
      hosts: [agents.example.com]

# An ingress requires auth (Step 4). The chart refuses to render a public
# ingress in front of an anonymous API unless auth.allowAnonymous=true.
auth:
  enabled: true
  algorithm: RS256
  jwksUrl: https://YOUR_TENANT.auth0.com/.well-known/jwks.json
  audience: https://orrery.your-org.com
  issuer: https://YOUR_TENANT.auth0.com/
```

The chart's own defaults (one replica, in-memory state, no ingress) are for
evaluation: they install with no database and no identity provider.

### Kubernetes access for the agent

A kubeconfig `exec` credential plugin is started by the Kubernetes client with
the agent's full environment, so only use one you trust with Orrery's secrets.
In-cluster ServiceAccount access runs no plugin.

The chart grants the pod's ServiceAccount what the Kubernetes, Strimzi and ECK
tools call, rule for rule, and never secrets (`rbac` in `values.yaml`):

```yaml
rbac:
  create: true
  profile: read        # read | operate (adds the patches the mutating tools make)
  scope: cluster       # cluster | namespaces
  namespaces: []       # with scope: namespaces, a Role + RoleBinding in each
  operators: {strimzi: true, eck: true}
  impersonate: {users: [], groups: []}   # see docs/impersonation.md
  extraRules: []
```

`read` is the default: the agent can diagnose but the cluster refuses its
writes, whatever the in-app gates decide. Choose `operate` together with
`ORRERY_AUTONOMY_LEVEL` L3 or L4. With `scope: namespaces`, anything
cluster-wide answers 403: nodes, namespaces, CRDs, node metrics, and every
"all namespaces" list (the default of the Strimzi and ECK list tools, so ask
for a namespace by name). The triage sweep's Kubernetes check lists nodes, so
under `namespaces` it reports an error every run.

Cluster-scoped objects are named `<namespace>-<fullname>` (shortened with a
hash when that is too long), so one release name can be installed in several
namespaces. Installing a ClusterRole needs
cluster-admin; set `rbac.create: false` to manage RBAC yourself. The chart
refuses to bind the namespace's `default` ServiceAccount (it would grant every
pod that sets none): with `serviceAccount.create: false`, name an account in
`serviceAccount.name`.

---

## Step 4 — Enable authentication

The image and the chart run the HTTP front door
(`uvicorn orrery_assistant.app:api`). Turn on its JWT verification before
sending real traffic. Without it (`auth.enabled: false`) every caller is an
anonymous viewer: nothing they do is attributable to a person, and nobody can
approve an action. The Slack and Google Chat bots authenticate at their own
layer and are unaffected.

!!! warning "`adk web` is not a deployment"
    `adk web` is Google's developer UI. It ignores `AUTH_ENABLED` and `JWT_*`,
    and its session endpoints let anyone list and read any user's
    conversations. Use it locally (`make run-dev`), never behind a port other
    people can reach.

For the full threat model and provider-specific JWKS endpoints, see
[`config/security.md`](config/security.md).

### Option A — IdP-fronted (RS256/JWKS, recommended for production)

Most production deployments will sit behind Auth0, Keycloak, Okta, or
Google IAP. The chart only needs the JWKS URL and the audience/issuer
your IdP mints tokens with:

```yaml
auth:
  enabled: true
  algorithm: RS256
  jwksUrl: https://your-tenant.auth0.com/.well-known/jwks.json
  audience: https://orrery.your-org.com
  issuer: https://your-tenant.auth0.com/
  roleClaim: https://orrery.your-org.com/roles   # Auth0 custom claim
```

No `JWT_SECRET` is needed — public keys are fetched from the JWKS URL
and cached for 10 minutes.

### Option B — Shared secret (HS256, dev / gateway-fronted)

Suitable when a trusted gateway (Envoy, oauth2-proxy, internal SSO)
mints tokens with a shared secret, or for local testing.

```yaml
auth:
  enabled: true
  algorithm: HS256
  audience: orrery
  issuer: https://your-gateway

# Provide JWT_SECRET via the existingSecret created in Step 2 (preferred)
# or under `secrets` (Helm-managed). Keep it ≥ 32 bytes.
```

```bash
kubectl -n orrery patch secret orrery-assistant-secrets \
  --type=merge \
  -p "{\"stringData\":{\"JWT_SECRET\":\"$(openssl rand -hex 32)\"}}"
```

### Mount JWT_SECRET (and other secrets) via a file volume

For compliance-bound deployments where API keys must not appear in the
pod's environment, use the file-backed `SecretsManager`:

```yaml
secretsVolume:
  enabled: true
  secretName: orrery-secrets-volume   # created out-of-band by ESO / Vault / Sealed Secrets
  mountPath: /var/run/secrets/orrery
```

The chart sets `ORRERY_SECRETS_DIR` to the mount path, and each key in the
Secret becomes a file under it. When `orrery_core` is imported, before any
configuration is read, every file whose name is a valid environment-variable
name (`JWT_SECRET`, `DATABASE_URL`, `GOOGLE_API_KEY`, `SLACK_BOT_TOKEN`, …) is
loaded into the process environment. So it works for every consumer:
`os.getenv` readers, the agents' pydantic settings, and SDKs that read their own
key (Gemini, LiteLLM). The values never appear in the pod spec.

- A file **overrides** an `envFrom` variable of the same name (logged by name,
  never by value). Keys missing from the volume fall back to the environment,
  so this composes with the existing `envFrom` flow.
- Keys that cannot be variable names (`ca.crt`, `tls-key`) are left as files for
  path-based settings. Keep bundles under such a name: a variable-named file
  over 64 KiB stops startup.
- A missing or unlistable mount, or a key that can't be read, **stops startup**
  (see [the list above](#single-node-docker-compose)). The chart mounts the
  volume on every pod that gets `ORRERY_SECRETS_DIR`, the Pub/Sub worker
  included. If you set the variable by hand, do the same.
- Values are read at startup: **restart the pods after rotating a secret**.

### Roll out

```bash
helm upgrade orrery-assistant deploy/helm/orrery-assistant \
  -n orrery -f my-values.yaml

kubectl -n orrery rollout status deployment/orrery-assistant
```

Verify the rollout enforces auth:

```bash
kubectl -n orrery port-forward svc/orrery-assistant 8000:8000

# Unauthenticated call → 401
curl -i http://localhost:8000/chat -d '{"message":"hi"}' -H 'Content-Type: application/json'
# HTTP/1.1 401 Unauthorized
# WWW-Authenticate: Bearer

# /healthz and /readyz remain unauthenticated by design.
curl http://localhost:8000/healthz
```

---

## Step 5 — Verify

```bash
# Pods come up and pass readiness
kubectl -n orrery get pods -l app.kubernetes.io/name=orrery-assistant

# Tail logs
kubectl -n orrery logs -l app.kubernetes.io/name=orrery-assistant -f

# Health endpoints (served by the front door on the http port)
kubectl -n orrery port-forward svc/orrery-assistant 8000:8000
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz

# Metrics endpoint (Prometheus scrape target)
kubectl -n orrery port-forward svc/orrery-assistant 9100:9100
curl http://localhost:9100/metrics | head -40

# Web console (needs ORRERY_WEB_CONSOLE_ENABLED=true, Step 3)
open http://localhost:8000
```

---

## Step 6 — Zero-downtime rolling updates

The Helm chart configures `maxSurge: 1, maxUnavailable: 0`, a 10-second
preStop sleep, and 60-second `terminationGracePeriodSeconds`. This
ensures:

1. The new pod must pass `/readyz` before the old one is drained.
2. The load balancer removes the old pod from rotation during the
   preStop sleep.
3. In-flight LLM calls (up to ~50s) have time to complete before SIGKILL.

Trigger a rollout:

```bash
helm upgrade orrery-assistant deploy/helm/orrery-assistant \
  -n orrery -f my-values.yaml \
  --set image.tag=0.20.1

kubectl -n orrery rollout status deployment/orrery-assistant
```

Rollback:

```bash
kubectl -n orrery rollout undo deployment/orrery-assistant
# or
helm rollback orrery-assistant -n orrery
```

---

## Step 7 — Autoscaling

The HPA scales on CPU (70%) and memory (80%) utilization between 2 and 6
replicas. Scale-up is rate-limited to 1 pod per minute to avoid LLM bill
explosions on traffic spikes; scale-down requires a 5-minute stabilization
window.

For LLM-cost-sensitive workloads, consider switching to a custom metric
via the Prometheus Adapter (e.g. the rate of `orrery_llm_tokens_total`, which
needs `OTEL_TRACING_ENABLED=true`). To cap spend, set
`ORRERY_DAILY_TOKEN_BUDGET_PER_USER` or `ORRERY_DAILY_TOKEN_BUDGET`.

---

## Troubleshooting

!!! tip "Running this on-call? Start with the runbooks."
    This section covers problems you hit while *installing*. Once the platform
    is serving traffic, the [runbooks](runbooks/README.md) are the operational
    reference — begin with the
    [on-call checklist](runbooks/oncall-checklist.md), and note that every
    Prometheus alert carries a `runbook_url` annotation pointing straight at
    the right page.

### Pods crash-loop on startup

Check the logs — the most common causes are:

- Missing `GOOGLE_API_KEY` / `ANTHROPIC_API_KEY` does not fail startup or
  readiness (readiness checks only the database): chat turns fail at the
  first model call instead. Look for the provider's auth error in the logs.
- `DATABASE_URL` points to a host the pod can't reach (wrong namespace,
  NetworkPolicy blocking egress). Test with a debug pod:
  `kubectl run -it --rm psql --image=postgres:16 -- psql "${DATABASE_URL/+asyncpg/}"`,
  with `DATABASE_URL` set in your local shell (`psql` rejects the `+asyncpg` part).
- `DatabaseSessionService` complains about missing driver: ensure the
  image was built with `uv sync --extra postgres` (the provided
  `Dockerfile` includes this by default).
- `ORRERY_MULTI_REPLICA is set, so this server runs as one of several
  replicas, but its state is per-process`: more than one replica needs
  `persistence.backend: postgres` **and** a `DATABASE_URL` the pod actually
  receives (check `existingSecret` / the secrets volume).
- `auth.enabled=true` but `JWT_SECRET` is unset (HS256) or
  `JWT_JWKS_URL` is unset (RS256). `create_app()` calls
  `cfg.jwt.validate()` at startup precisely so this fails fast — look
  for `JWT_SECRET is required` / `JWT_JWKS_URL is required` in the
  logs.
- `Auth is on without JWT_AUDIENCE and JWT_ISSUER`: set `auth.audience` and
  `auth.issuer`. A helm render fails the same way, before anything is deployed.
- `JWT_JWKS_URL must be https`: use https, or set `auth.allowInsecureJwks: true`
  on a network you trust.

### `401 Invalid token` on every `/chat` call after enabling auth

- The token's `aud` / `iss` claims don't match `auth.audience` /
  `auth.issuer` in `values.yaml`. The server rejects mismatched tokens
  with a generic answer to avoid leaking the validation strategy; look for
  `JWT verification failed` in the logs.
- `auth.requiredTyp` is set and the token has another `typ` header. Check the
  client that issued it: the setting applies to every client on the console's
  routes. The log says `header typ`, at INFO.
- Clock drift between the IdP and the cluster exceeds
  `auth.leewaySeconds` (default 30s). NTP is the right fix; don't
  raise leeway above 60s in production.
- For RS256/JWKS, the IdP rotated its signing keys and the pod's
  in-memory JWKS cache is stale. The cache expires every 10 minutes;
  if you need a faster cut, restart the pod.

### Readiness probe flaps

`/readyz` returns `503 {"status": "not_ready", "checks": {"database": "unreachable"}}`
when the session database (`DATABASE_URL`) does not accept a connection within
2 s. The result is cached for 5 s, so probes never pile up connections. It
deliberately ignores the model provider and the integrations (Kafka,
Kubernetes, …): those are what the agent diagnoses, and `/onboarding/selftest`
reports on them. `/healthz` (liveness) checks nothing external, so a database
outage takes pods out of rotation without restarting them.

The startup probe allows up to 60 seconds (12 × 5s). If the agent is
still not ready after that, look for slow cold starts from:

- LLM warm-up calls in `before_agent_callback` plugins.
- Kafka / Prometheus client connection timeouts at boot — these are
  cached as module-level singletons and can block startup.

### Sessions not persisting across restarts

Verify `DATABASE_URL` is actually being read — the pod logs should print
`Using PostgreSQL session store: postgresql+asyncpg://...[REDACTED]@...`.
If you see `Using in-memory session store`, the env var isn't wired
(check the Secret is mounted via `envFrom`).

### Startup warnings behind an egress allowlist

The image makes no outbound call that the deployment didn't configure. Two
defaults keep it that way:

| Variable | Image default | Without it |
|----------|---------------|------------|
| `LITELLM_LOCAL_MODEL_COST_MAP` | `True` | LiteLLM downloads its model price list from `raw.githubusercontent.com` on first use and retries when the request is refused. |
| `LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS` | `true` | LiteLLM fetches its Anthropic beta-header table at startup and logs `Failed to fetch remote beta headers config` when the request is refused. |

Both use the copies bundled with the pinned LiteLLM version. Outside the image
(`make run-api`), set them yourself if your network blocks GitHub.

Guarded MCP servers never try Google client-certificate mTLS. ADK's own MCP
client does, on every connection (`Failed to configure mTLS using
AsyncAuthorizedSession`); Orrery turns that probe off, since an MCP server's TLS
settings come from its [MCP config](integrations/mcp.md).

### LLM costs spike unexpectedly

Check the Prometheus metric `orrery_llm_tokens_total` (only populated when
`OTEL_TRACING_ENABLED=true`). The most common cause is that context caching is disabled
(Gemini-only) or the minimum token threshold is too high. See
[metrics.md](metrics.md) for the full dashboard.

---

## Related AEPs

- [AEP-011](enhancements/aep-011-deployment-hardening.md) — this guide's implementation
- [AEP-013](enhancements/aep-013-security-hardening.md) — security hardening; JWT auth landed in Step 4 above. PII redaction, prompt-injection screening and Gemini safety filters have also shipped, all on by default.
- [AEP-014](enhancements/aep-014-supply-chain-security.md) — supply chain security (SBOM, cosign signing, image scan gate)
- [AEP-015](enhancements/aep-015-cost-observability.md) — cost observability and per-tenant budgets
