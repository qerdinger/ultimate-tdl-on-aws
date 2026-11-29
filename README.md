# multilambda todo app

A multi-user, **end-to-end encrypted** todo list on AWS, built from plain
CloudFormation nested stacks. Todos are encrypted in the browser with a key only the
user's passphrase can unlock, so nothing on the server side can read them: not the
Lambdas, the cache, the database, the logs, nor anyone with access to the AWS account.
Underneath, every AWS data store is also encrypted with customer-managed KMS keys and
every connection uses TLS.

The stack: Cognito sign-up / sign-in, an API Gateway HTTP API in front of
single-purpose Lambda functions that share code through layers, DynamoDB storage, an
ElastiCache (Valkey) read cache whose credentials live in Secrets Manager, a VPC
spread over two availability zones with public and private subnets, a Lambda that
serves the web app, and CloudWatch alarms plus EventBridge rules reporting to SNS.

- [Architecture](#architecture)
- [Encryption](#encryption)
- [Request flow](#request-flow)
- [Repository layout](#repository-layout)
- [Stacks](#stacks)
- [API](#api)
- [Data model and caching](#data-model-and-caching)
- [Security](#security)
- [Network](#network)
- [Monitoring](#monitoring)
- [Deploy](#deploy)
- [Develop and test](#develop-and-test)
- [Cost](#cost)
- [Limitations and next steps](#limitations-and-next-steps)
- [Troubleshooting](#troubleshooting)

## Architecture

![Architecture: browser encrypting todos, Cognito, API Gateway, web, todo and vault Lambdas, VPC over two AZs with public (NAT) and private (Lambdas, ElastiCache) subnets, DynamoDB via gateway endpoint, Secrets Manager and four KMS keys, CloudWatch alarms and EventBridge rules notifying an SNS topic](docs/architecture.svg)

| Component | What it does |
| --- | --- |
| **Browser app** (`functions/web/static`) | Plain HTML/CSS/JS, no build step. Encrypts and decrypts todos with WebCrypto (`vault.js`). Talks to Cognito for auth and to the API for ciphertext. |
| **Amazon Cognito** | User pool with email as username, email verification, password reset. Issues access / ID / refresh tokens. |
| **API Gateway HTTP API** | One origin for the page and the API (so no CORS). A JWT authorizer guards `/todos` and `/vault`; `GET /` and `GET /{proxy+}` are public and go to the web Lambda. |
| **λ web** | Serves `index.html`, `app.js`, `vault.js`, `styles.css` from a fixed whitelist, generates `config.js` from its environment, sets CSP / HSTS / nosniff headers. Not in the VPC. |
| **λ list / create / update / delete-todo** | One function per route, each with its own IAM role and log group. They store and return ciphertext they can't read. |
| **λ vault** | Stores each user's passphrase-wrapped data key; its reset wipes the user's todos. |
| **Lambda layers** | `common` (HTTP helpers, caller identity), `data` (DynamoDB repositories + cache), `deps` (third-party packages: `redis` client). |
| **ElastiCache Serverless (Valkey 8)** | Caches each user's (encrypted) todo list for 5 minutes. Verified TLS, password auth through a restricted RBAC user, security-group locked to the Lambdas. |
| **Secrets Manager** | Generated cache passwords. |
| **AWS KMS** | Four customer-managed keys, by kind of data: data, secrets, logs, alerts. |
| **DynamoDB** | `todos` and `vaults` tables, partitioned by user. Reached through a VPC gateway endpoint that only allows TLS. |
| **CloudWatch Logs** | One encrypted log group per function, 14-day retention. |
| **CloudWatch alarms** | 13 alarms on Lambda errors and throttles, API errors and latency, DynamoDB throttling, ElastiCache, and a log-based "cache degraded" metric. |
| **EventBridge rules** | CloudFormation failures and AWS Health events go to SNS; every alarm state change is kept in an ops event log. |
| **SNS alerts topic** | Encrypted; single destination for alarms and events, with an optional email subscription. |

## Encryption

There are two independent layers:

1. **End-to-end (application level).** Todo contents are encrypted and decrypted only
   in the browser. Everything server side handles opaque ciphertext.
2. **Infrastructure level.** Every AWS data store is encrypted at rest with a
   customer-managed KMS key, and every network hop uses TLS 1.2 or newer.

Layer 1 protects todos even from the operators of this AWS account. Layer 2 protects
everything else (metadata, secrets, logs, alerts) and is defense in depth for the
todo ciphertext.

### End-to-end: key hierarchy

```mermaid
flowchart LR
    P["encryption passphrase<br/>(typed by the user,<br/>never leaves the browser)"]
    -- "PBKDF2-SHA256<br/>600,000 iterations<br/>+ random 16-byte salt" --> W["wrapping key<br/>(AES-256, in memory)"]
    W -- "AES-GCM wrap" --> WK[("wrapped data key<br/>vaults table")]
    W -. "AES-GCM unwrap<br/>(on unlock)" .-> D["data key<br/>(random AES-256,<br/>non-extractable, in memory)"]
    D -- "AES-256-GCM, fresh 12-byte IV<br/>additional data = userId:todoId" --> C[("todo ciphertext<br/>todos table, cache")]
```

- **Separate passphrase.** It is deliberately not the Cognito sign-in password,
  because the sign-in password is sent to Cognito. Resetting the sign-in password
  doesn't affect the todos.
- **First sign-in.** The browser generates a random data key, wraps it with the
  passphrase-derived key, and stores only the wrapped key plus salt, IV and iteration
  count (`PUT /vault`). The server refuses to overwrite an existing vault, so a
  second device can't silently replace the key.
- **Every visit / new device.** The browser fetches the wrapped key
  (`GET /vault`) and unwraps it with the passphrase. A wrong passphrase fails AES-GCM
  authentication, so it is detected without the server ever checking anything. The
  unlocked key is non-extractable and lives only in memory: reloading the page or
  signing out locks it again.
- **Each todo.** `{title, done}` is serialized to JSON and encrypted with the data
  key and a fresh random IV. The user id and todo id are bound in as AES-GCM
  additional data, so the server can't move a ciphertext to another todo or another
  user without decryption failing. The browser picks the todo id
  (`crypto.randomUUID()`) because it has to be known before encrypting. The stored
  format is `v1.` + base64(IV ‖ ciphertext ‖ tag).
- **Forgotten passphrase.** Nobody can recover the data. "Reset" (`DELETE /vault`)
  deletes the vault and all of that user's todos, then the user chooses a new
  passphrase.

### What each party can see

| Party | Todo titles / done state | Metadata |
| --- | --- | --- |
| The user, after unlocking | yes | yes |
| API Gateway, Lambdas, cache, DynamoDB, logs | no, ciphertext only | user id, todo ids, timestamps, approximate title length, number of todos, when they change |
| AWS account admins, AWS itself | no | as above |
| Someone with a stolen access token (≤ 1 h) | no | as above; they could also delete todos or the vault |
| Someone with the sign-in password only | no | as above |
| Someone with the sign-in password **and** the passphrase | yes | yes |

### In transit

| Hop | Protection |
| --- | --- |
| Browser → API Gateway | HTTPS, TLS 1.2+ (HTTP API endpoints), HSTS from the web Lambda; payloads are ciphertext |
| Browser → Cognito | HTTPS to the Cognito API |
| API Gateway → Lambda | AWS-internal invoke; payloads are ciphertext |
| Lambda → DynamoDB | HTTPS through the gateway endpoint, whose policy denies non-TLS requests |
| Lambda → ElastiCache | TLS 1.2+, server certificate verified (`ssl_cert_reqs="required"`), password auth |
| Lambda → Secrets Manager | HTTPS through NAT |
| Alarms / EventBridge → SNS | Topic policy denies non-TLS publishing |
| `deploy.sh` → artifact bucket | Bucket policy denies non-TLS access |

### At rest

| Data | Encryption |
| --- | --- |
| `todos` table (+ point-in-time backups) | E2E ciphertext, inside the **data** CMK |
| `vaults` table (+ backups) | Wrapped keys (useless without passphrases), inside the **data** CMK |
| ElastiCache | E2E ciphertext, inside the **data** CMK |
| Lambda environment variables | **data** CMK |
| Cache passwords (Secrets Manager) | **secrets** CMK |
| Lambda and EventBridge log groups | **logs** CMK |
| SNS alerts topic | **alerts** CMK |
| Artifact bucket (code, templates) | SSE-KMS with the AWS-managed `aws/s3` key, bucket key on |
| Lambda code and layers | AWS-owned keys (no customer-managed option used here) |
| Cognito user pool | AWS-managed encryption (Cognito doesn't support customer keys for user data) |

**KMS keys** (`stacks/keys.yaml`), all with automatic yearly rotation and a 7-day
deletion window:

| Key | Used by | Key policy beyond IAM delegation |
| --- | --- | --- |
| `alias/multilambda-<env>-data` | DynamoDB, ElastiCache, Lambda env vars | DynamoDB and ElastiCache may use it on behalf of this account only (`kms:ViaService` + `kms:CallerAccount`) |
| `alias/multilambda-<env>-secrets` | Secrets Manager | none: only IAM principals granted it (the API roles, via Secrets Manager only) |
| `alias/multilambda-<env>-logs` | CloudWatch Logs | the Logs service, only for this environment's log groups (encryption-context condition) |
| `alias/multilambda-<env>-alerts` | SNS | CloudWatch and EventBridge from this account, to publish alerts |

Every key policy delegates to IAM, so a principal can use a key only if its own
IAM policy allows it too. Lambda roles get `kms:Decrypt` on the data key only
through Lambda (for their environment variables), and on the secrets key only
through Secrets Manager.

## Request flow

Loading the app, signing in, unlocking and listing todos:

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant G as API Gateway
    participant W as λ web
    participant C as Cognito
    participant K as λ vault
    participant L as λ list-todos
    participant V as ElastiCache
    participant D as DynamoDB

    B->>G: GET /, /app.js, /vault.js, /config.js
    G->>W: invoke (public route)
    W-->>B: static files + security headers
    B->>C: InitiateAuth (email, password)
    C-->>B: access, ID and refresh tokens
    B->>G: GET /vault (Bearer access token)
    G->>G: JWT authorizer checks signature, expiry, issuer, client id
    G->>K: invoke with claims (sub = userId)
    K->>D: GetItem vaults[userId]
    K-->>B: salt, iterations, iv, wrappedKey
    B->>B: passphrase → PBKDF2 → unwrap data key (in memory)
    B->>G: GET /todos (Bearer access token)
    G->>L: invoke with claims
    L->>V: GET todos:{userId}
    alt cache hit
        V-->>L: cached ciphertext list
    else miss, or cache unavailable
        L->>D: Query userId
        D-->>L: items
        L->>V: SET todos:{userId} EX 300
    end
    L-->>B: [{todoId, data, createdAt}]
    B->>B: decrypt each todo with the data key
```

Writes encrypt in the browser first, then `POST` / `PATCH` / `DELETE` go to DynamoDB,
then delete the user's cache entry so the next list read is fresh. On first use in
an execution environment (or after a cache error), a Lambda reads the cache
password from Secrets Manager before talking to the cache. When the access token is
within a minute of expiring, the browser refreshes it before calling the API.

## Repository layout

```text
root.yaml                     root stack: wires the nested stacks together
stacks/
  keys.yaml                   customer-managed KMS keys (data, secrets, logs, alerts)
  shared.yaml                 DynamoDB todos and vaults tables
  auth.yaml                   Cognito user pool + web client
  network.yaml                VPC, subnets, NAT, IGW, DynamoDB endpoint, security groups
  cache.yaml                  ElastiCache Serverless, Valkey users, their secrets
  iam.yaml                    per-function roles, encrypted log groups, shared policies
  layers.yaml                 common, data and deps layers
  api.yaml                    Lambdas, HTTP API, JWT authorizer, routes
  monitoring.yaml             alarms, log metric filters, EventBridge rules, SNS topic
functions/
  list_todos/ create_todo/ update_todo/ delete_todo/   one handler each
  vault/index.py              GET / PUT / DELETE /vault
  web/index.py                serves the frontend
  web/static/                 index.html, app.js, vault.js (E2E crypto), styles.css
layers/
  common/python/http_utils.py JSON responses, body parsing, user id from claims
  data/python/todos_repo.py   todos: ciphertext validation, DynamoDB, cache-aside
  data/python/vault_repo.py   vaults: wrapped-key record validation, DynamoDB
  data/python/cache.py        Valkey client, credentials from Secrets Manager, fail-open
  deps/requirements.txt       third-party packages, built into .build/ by deploy.sh
tests/test_handlers.py        handlers, layers, cache, vault and web against in-memory fakes
tests/vault.test.mjs          the browser encryption, run with Node's WebCrypto
docs/architecture.svg         the diagram above
deploy.sh / destroy.sh
```

## Stacks

Everything is one root stack (`multilambda-<env>`) with nested stacks. Values move
between them as parameters and outputs, not cross-stack exports, so updating a
layer (which creates a new version ARN) never blocks on an export in use.

```mermaid
flowchart LR
    keys[keys<br/>KMS] --> shared[shared<br/>tables]
    keys --> cache
    keys --> iam
    keys --> api
    keys --> monitoring
    shared --> network[network<br/>VPC]
    shared --> iam
    network --> cache[cache<br/>Valkey + secrets]
    cache --> iam[iam<br/>roles + logs]
    auth[auth<br/>Cognito] --> api
    layers --> api
    network --> api
    cache --> api
    iam --> api
    shared --> api[api<br/>Lambdas + HTTP API]
    api --> monitoring[monitoring<br/>alarms + events]
    iam --> monitoring
```

| Stack | Main resources | Outputs used by others |
| --- | --- | --- |
| `keys` | 4 KMS keys + aliases | key ARNs |
| `shared` | `todos` and `vaults` tables (on-demand, point-in-time recovery, data CMK) | table names and ARNs |
| `auth` | User pool, web client (no secret) | issuer URL, client id |
| `network` | VPC, 2 public + 2 private subnets, IGW, 1–2 NAT gateways, DynamoDB gateway endpoint, 2 security groups | subnet ids, security group ids |
| `cache` | 2 secrets, 2 Valkey users, user group, serverless cache | endpoint, port, secret ARN |
| `iam` | 6 roles, 6 encrypted log groups, VPC-access, secret-read and env-decrypt policies | role ARNs, log group names |
| `layers` | `common`, `data`, `deps` layer versions | layer ARNs |
| `api` | 6 functions, HTTP API, stage, JWT authorizer, 9 routes, invoke permissions | app URL, API id |
| `monitoring` | Encrypted SNS topic, 13 alarms, 5 log metric filters, 3 EventBridge rules, encrypted ops event log group | alert topic ARN |

## API

All `/todos` and `/vault` routes need `Authorization: Bearer <Cognito access token>`.
Without a valid token API Gateway answers `401` before any Lambda runs. A user can
only see and change their own data; another user's todo id returns `404`.

| Method and path | Body | Success | Errors |
| --- | --- | --- | --- |
| `GET /vault` | — | `200` the vault record | `404` not set up yet |
| `PUT /vault` | `{salt, iv, wrappedKey, iterations}` | `201` | `400` malformed, `409` already exists |
| `DELETE /vault` | — | `204` vault **and all the user's todos** deleted | — |
| `GET /todos` | — | `200` list, oldest first | — |
| `POST /todos` | `{todoId, data}` | `201` the new todo | `400` invalid id or data, `409` id already used |
| `PATCH /todos/{id}` | `{data}` | `200` the updated todo | `400` invalid data, `404` |
| `DELETE /todos/{id}` | — | `204` | `404` |
| `GET /`, `GET /{file}` | — | the web app (public) | `404` for anything not in the whitelist |

A todo, as the server sees it:

```json
{ "todoId": "0b9f2c1e-…", "data": "v1.q3J0…", "createdAt": "2026-11-29T17:02:11.123456+00:00" }
```

- `todoId`: lowercase UUID chosen by the browser.
- `data`: `v1.` + base64, at most 2,048 characters (a 200-character title fits with
  room to spare). The server checks only the shape and size; plaintext fields such as
  `title` are rejected or ignored.
- Vault fields `salt`, `iv`, `wrappedKey` are base64 (≤ 512 characters);
  `iterations` is an integer between 100,000 and 10,000,000.

Errors are `{"error": "message"}`. The stage is throttled at 50 requests/second
(burst 100).

## Data model and caching

**`multilambda-todos-<env>`:**

| Attribute | Type | Notes |
| --- | --- | --- |
| `userId` | partition key | Cognito `sub`, taken from the verified token, never from the request |
| `todoId` | sort key | UUID v4 from the browser |
| `data` | string | E2E ciphertext of `{title, done}` |
| `createdAt` | string | ISO 8601 UTC, set by the server, used for ordering |

**`multilambda-vaults-<env>`:** one item per user (`userId` partition key) with
`salt`, `iv`, `wrappedKey`, `iterations`.

Creates use `attribute_not_exists` (no overwriting a todo or a vault); updates and
deletes use `attribute_exists`, so a missing todo, or one belonging to someone else,
is a `404` and never an accidental insert.

**Cache** (cache-aside, in `layers/data/python`):

- `GET /todos` reads `todos:{userId}` from Valkey; on a miss it queries DynamoDB and
  stores the result for 5 minutes. What's cached is the same ciphertext.
- Every successful create, update, delete and vault reset deletes that key.
- **Fail-open**: if Secrets Manager or the cache is unreachable (1 s timeouts), the
  request is served from DynamoDB. After a cache error the client is dropped, so the
  next request re-reads the secret, which recovers from a rotated password.
- The 5-minute TTL bounds staleness if an invalidation is ever lost.

## Security

See [Encryption](#encryption) for the E2E design, keys and TLS.

**Authentication.** Cognito user pool, email as username, verified by emailed code.
Passwords: at least 8 characters with upper case, lower case and a number. The
client has no secret (it runs in the browser), uses `USER_PASSWORD_AUTH` and
refresh tokens, prevents user-existence leaks in errors, and supports token
revocation. Access and ID tokens last 1 hour, refresh tokens 30 days. Sign-out
calls `GlobalSignOut` and forgets the data key.

**Authorization.** API Gateway's JWT authorizer validates every `/todos` and
`/vault` request (signature against Cognito's keys, expiry, issuer, client id).
Handlers take the user id from the verified claims only.

**IAM, least privilege per function:**

| Role | DynamoDB | Logs | Other |
| --- | --- | --- | --- |
| list-todos | `Query` on todos | own log group | VPC access, cache secret, env decrypt |
| create-todo | `PutItem` on todos | own log group | VPC access, cache secret, env decrypt |
| update-todo | `UpdateItem` on todos | own log group | VPC access, cache secret, env decrypt |
| delete-todo | `DeleteItem` on todos | own log group | VPC access, cache secret, env decrypt |
| vault | `GetItem`, `PutItem`, `DeleteItem` on vaults; `Query`, `BatchWriteItem` on todos (reset) | own log group | VPC access, cache secret, env decrypt |
| web | none | own log group | env decrypt |

- All roles can only be assumed by Lambda in this account (`aws:SourceAccount`).
- *VPC access* is the set of EC2 network-interface actions Lambda needs to join a
  VPC. These actions can't be scoped to resources, so they're on `*`, but without
  the `logs:*` on every log group that AWS's managed VPC policy adds.
- *Cache secret* is `secretsmanager:GetSecretValue` on the app user's secret only,
  plus `kms:Decrypt` on the secrets key only through Secrets Manager.
- *Env decrypt* is `kms:Decrypt` on the data key only through Lambda, which Lambda
  uses to decrypt the function's environment variables.
- The DynamoDB gateway endpoint has its own policy: only the app's actions, only on
  its two tables, only over TLS.

**Secrets.** Both cache passwords are generated by Secrets Manager (32 characters).
CloudFormation passes them to ElastiCache through dynamic references, so they never
appear in templates or parameters. Lambdas read them at runtime.

**Cache.** Verified TLS. The `default` user is disabled. The app user `todos-app`
can only run `GET`, `SET`, `DEL`, `PING` on `todos:*` keys. The cache's security
group accepts port 6379 from the Lambdas' security group only.

**Web.** The web Lambda only serves files from a fixed in-memory whitelist (no path
reaches the filesystem) and sends a strict Content-Security-Policy (scripts from
this origin only, network calls to this origin and Cognito only, no framing),
HSTS, `nosniff` and `no-referrer`. All DOM updates use `textContent`.

## Network

| Subnet | AZ | CIDR | Contains | Default route |
| --- | --- | --- | --- | --- |
| public a | 1st | `10.0.101.0/24` | NAT gateway a | internet gateway |
| public b | 2nd | `10.0.102.0/24` | NAT gateway b (`prod` only) | internet gateway |
| private a | 1st | `10.0.1.0/24` | Lambda ENIs, cache endpoint | NAT a |
| private b | 2nd | `10.0.2.0/24` | Lambda ENIs, cache endpoint | NAT b in `prod`, NAT a in `dev` |

- Nothing in the public subnets gets a public IP except the NAT gateways.
- Private subnets have outbound-only internet through NAT, used to reach the
  Secrets Manager API.
- DynamoDB traffic uses the gateway endpoint (free, and avoids NAT data charges).
- Logs don't go through the VPC; Lambda ships them itself.
- `prod` gets a NAT gateway per AZ so losing one AZ doesn't cut off the other.
  `dev` shares one to halve the NAT cost.

## Monitoring

Everything is in `stacks/monitoring.yaml` and alerts go to one encrypted SNS topic,
`multilambda-<env>-alerts`. Alarms notify both when they fire and when they recover.
Alerts carry operational information only, never todo contents.

**Alarms** (all named `multilambda-<env>-…`, 5-minute periods, missing data = OK):

| Alarm | Fires when | Usually means |
| --- | --- | --- |
| `list-todos-errors`, `create-todo-errors`, `update-todo-errors`, `delete-todo-errors`, `vault-errors`, `web-errors` | ≥ 1 error in 5 min | An unhandled exception or timeout in that function (validation `4xx` responses don't count) |
| `lambda-throttles` | ≥ 1 throttle across all 6 functions | Concurrency limit reached |
| `api-5xx` | ≥ 5 server errors in 5 min | Lambda failures reaching users |
| `api-latency` | p95 > 1 s for 15 min | Slow DynamoDB, cold starts, or cache timeouts |
| `dynamodb-throttles` | ≥ 1 read or write throttle event on todos | On-demand capacity is ramping up, or a hot partition |
| `cache-degraded` | ≥ 5 cache failures in 5 min | The cache or its secret is unreachable; users are served from DynamoDB, so they won't notice |
| `elasticache-throttled` | ≥ 1 throttled command | Load above the 5,000 ECPU/s limit set in `cache.yaml` |
| `elasticache-storage` | > 800 MB stored | Close to the 1 GB limit set in `cache.yaml` |

`cache-degraded` exists because the cache fails open, so no AWS metric would show
an outage. The data layer logs `cache degraded: …` on every failure; a metric filter
on each API function's log group counts those lines into
`multilambda/<env>/CacheDegraded`. A test pins the phrase so the alarm can't be
broken by rewording the log message.

**EventBridge rules:**

| Rule | Matches | Goes to |
| --- | --- | --- |
| `stack-failures` | Root or nested stack of this env enters `ROLLBACK_IN_PROGRESS`, `UPDATE_ROLLBACK_IN_PROGRESS`, `UPDATE_ROLLBACK_FAILED` or `DELETE_FAILED` | SNS (one-line message with stack, status and reason) + ops log |
| `aws-health` | Any AWS Health event for the account (outages, scheduled maintenance) | SNS (one-line summary) + ops log |
| `alarm-history` | Any state change of this env's alarms | ops log |

The ops event log is the encrypted log group `/aws/events/multilambda-<env>`, kept
90 days. It gives a searchable history of failures, health events and alarm
transitions.

**Getting alerts:** deploy with `ALARM_EMAIL=you@example.com ./deploy.sh dev` and
click the confirmation link AWS emails you. You can also subscribe anything else
(Slack through AWS Chatbot, a pager, a Lambda) to the topic; its ARN is the root
stack's `AlertTopicArn` output.

## Deploy

**Prerequisites:** AWS CLI v2 with credentials and a default region, Python 3.13
with pip, and permission to create the resources above (`CAPABILITY_IAM`),
including creating and using KMS keys.

```bash
./deploy.sh dev                                  # or: ./deploy.sh prod
ALARM_EMAIL=you@example.com ./deploy.sh dev      # also email alerts to you
```

`deploy.sh`:

1. creates the artifact bucket `multilambda-artifacts-<account>-<region>` if needed
   (set `ARTIFACT_BUCKET` to use another), and on every run makes sure it blocks
   public access, encrypts with SSE-KMS by default, and refuses non-TLS requests;
2. builds the `deps` layer into `.build/layers/deps` with pip, for Linux arm64;
3. runs `aws cloudformation package` to zip and upload layers, function code and
   nested templates;
4. deploys the root stack `multilambda-<env>`, passing `ALARM_EMAIL` if set;
5. prints the app URL.

Open the URL, create an account, enter the emailed code, then choose an encryption
passphrase (at least 12 characters, different from your password) and you're in.

**Environments** (`dev` and `prod` can coexist in one account and region):

| | `dev` | `prod` |
| --- | --- | --- |
| NAT gateways | 1 (shared) | 2 (one per AZ) |
| Everything else | same | same |

**Tear down:**

```bash
./destroy.sh dev
```

This takes a while (often 20+ minutes): Lambda releases its VPC network interfaces
slowly, and the subnets can't be deleted until it does. The KMS keys are scheduled
for deletion after 7 days. The artifact bucket is kept.

## Develop and test

```bash
python3 -m unittest discover tests    # server: handlers, layers, cache, vault, web
node --test tests/                    # browser: the E2E encryption in vault.js
```

The Python tests replace boto3, botocore and redis with in-memory fakes and cover:
creating and listing ciphertext, rejecting plaintext and malformed ids or data,
duplicate ids, per-user isolation, updates and deletes, the vault (create, never
overwrite, validation, per-user, reset wiping only that user's todos and cache),
cache hits and invalidation, the cache down or its secret unavailable, reconnecting
with a rotated password, verified TLS settings, the `cache degraded` log phrase the
alarm depends on, and the web Lambda's routing, config and headers.

The Node tests load `vault.js` exactly as the browser does and check: create and
unlock round-trip, no key material in the stored record, a non-extractable key,
wrong passphrases rejected, fresh ciphertext every time with no plaintext in it,
ciphertext bound to its todo and user, tampering detected, another user's key
failing, and the worst-case title fitting the server's size limit.

No AWS account needed for either. For UI changes, edit `functions/web/static/` and
run `./deploy.sh dev`; only the changed function is updated.

## Cost

Rough idle monthly cost in `us-east-1`; check current pricing for your region.

| Item | `dev` | `prod` |
| --- | --- | --- |
| NAT gateways (about $33 each, plus $0.045/GB) | ~$33 | ~$66 |
| ElastiCache Serverless minimum (100 MB stored) | ~$6 | ~$6 |
| KMS keys (4 × $1, plus $0.03 per 10,000 requests) | $4 | $4 |
| Secrets (2 × $0.40) | $0.80 | $0.80 |
| CloudWatch alarms (13 × $0.10) + 1 custom metric ($0.30) | $1.60 | $1.60 |
| Lambda, API Gateway, DynamoDB, Cognito, Logs, EventBridge, SNS | pay per use, ~$0 at low traffic | same |
| **Total at idle** | **~$45** | **~$78** |

NAT gateways dominate. The cheapest alternative is a Secrets Manager interface
endpoint instead of NAT (about $7 per AZ per month) if nothing else in the VPC needs
the internet.

## Limitations and next steps

### End-to-end encryption limits

- **Lost passphrase = lost todos.** By design. The only way forward is a reset that
  deletes them. A printable recovery key (a second wrapping of the data key) would
  be a good addition.
- **No passphrase change yet.** It's cheap to add: unwrap with the old passphrase,
  re-wrap the same data key with the new one, and replace the vault record (needs a
  conditional update instead of the current create-only `PUT`).
- **The server delivers the code.** Like every web app with E2E encryption, whoever
  can change the deployed `vault.js` / `app.js` could make a future page leak the
  passphrase. The strict CSP blocks injected scripts, but not a malicious deploy.
- **Metadata is visible.** Todo count, ids, timestamps, approximate title lengths and
  activity patterns are not hidden.
- **Rollback.** The server could serve an older ciphertext of the same todo; it
  can't forge or move one, but it can replay an earlier version or delete data.
- **PBKDF2.** WebCrypto has no memory-hard KDF; Argon2id would need a WebAssembly
  library. 600,000 iterations follows current OWASP guidance for PBKDF2-SHA256.
- **Unlock per page load.** The data key isn't persisted. Keeping a non-extractable
  key in IndexedDB would avoid re-typing the passphrase on reload.

### Infrastructure limits

- **No cache password rotation.** That needs a rotation Lambda that also updates the
  ElastiCache user. The app already copes with a changed password.
- **Revocation lag.** Signing out revokes the refresh token, but an access token
  already issued stays valid at the API for up to an hour.
- **Tokens in `localStorage`.** Mitigated by the strict CSP; an httpOnly-cookie
  backend flow would remove the risk entirely. (The data key is never stored.)
- **`USER_PASSWORD_AUTH`.** The sign-in password goes to Cognito over TLS instead of
  using SRP, to avoid a client library. This doesn't weaken the E2E encryption,
  which uses the separate passphrase.
- **Not everything uses customer keys.** Lambda code and layers use AWS-owned keys,
  the artifact bucket the AWS-managed `aws/s3` key, and Cognito its own encryption.
- **Cognito email.** The built-in sender allows about 50 emails a day; connect
  Amazon SES for real traffic.
- **No custom domain.** The app is on the `execute-api` URL; add an API Gateway
  custom domain with an ACM certificate (and a TLS 1.2 security policy) for your own.
- **List size.** `GET /todos` returns everything, with no pagination.

## Troubleshooting

- **"Wrong passphrase."** The passphrase didn't unwrap the stored key. It's checked
  only in the browser; there's no server-side lockout or recovery. If it's truly
  lost, use "Forgot it? Reset" (this deletes all todos).
- **A todo shows as "Unreadable todo".** Its ciphertext didn't decrypt with your key:
  it was modified, moved, or written with a different key. You can delete it.
- **"A passphrase was already set on another device."** Two devices tried to set one
  up at once; the first won. Unlock with that passphrase.
- **`Engine: valkey` rejected on the cache users or user group.** Change `Engine` to
  `redis` on `DefaultUser`, `AppUser` and `UserGroup` in `stacks/cache.yaml`; those
  work with Valkey caches.
- **`KMSAccessDeniedException` from a Lambda at startup.** Its role can't decrypt its
  environment variables: check it has the env-decrypt policy and that the data key
  is enabled.
- **`AccessDenied ... explicit deny in a service control policy`.** Your AWS
  Organization blocks the call. Deploy from an account or role it allows.
- **Stack deletion stuck on subnets or security groups.** Lambda is still releasing
  its network interfaces; wait, it finishes on its own.
- **Redeploy after a destroy fails on a secret name.** The old secret may still be
  scheduled for deletion. Remove it for good with
  `aws secretsmanager delete-secret --force-delete-without-recovery --secret-id multilambda/<env>/cache-app-user`
  (and the same for `cache-default-user`), then deploy again.
- **Cache never used** (every list hits DynamoDB), or the `cache-degraded` alarm
  fires. Search the API functions' log groups for `cache degraded`; the line says
  whether the credentials or a cache command failed, with the traceback.
- **No alert emails.** Confirm the subscription from the email AWS sends after the
  first deploy with `ALARM_EMAIL`; until then SNS drops messages for that address.
- **ElastiCache alarms stay in "Insufficient data".** They use the `ThrottledCmds`
  and `BytesUsedForCache` metrics with the `clusterId` dimension. If your cache
  reports them differently, check the metric names in the CloudWatch console under
  `AWS/ElastiCache` and adjust `stacks/monitoring.yaml`.
- **`401` from the API right after sign-in.** The token's client id must match the
  authorizer's audience; redeploy so the web app's `config.js` and the API share the
  same user pool client.
