# multilambda todo app

A multi-user todo list on AWS, built from plain CloudFormation nested stacks:
Cognito sign-up / sign-in, an API Gateway HTTP API in front of single-purpose
Lambda functions that share code through layers, DynamoDB storage, an ElastiCache
(Valkey) read cache whose credentials live in Secrets Manager, and a VPC spread over
two availability zones with public and private subnets. The web app itself is served
by a Lambda too. CloudWatch alarms and EventBridge rules report problems to an SNS
topic.

- [Architecture](#architecture)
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

![Architecture: browser, Cognito, API Gateway, web and todo Lambdas, VPC over two AZs with public (NAT) and private (Lambdas, ElastiCache) subnets, DynamoDB via gateway endpoint, Secrets Manager and KMS, CloudWatch alarms and EventBridge rules notifying an SNS topic](docs/architecture.svg)

| Component | What it does |
| --- | --- |
| **Browser app** (`functions/web/static`) | Plain HTML/CSS/JS, no build step. Talks to Cognito directly for auth and to `/todos` for data. |
| **Amazon Cognito** | User pool with email as username, email verification, password reset. Issues access / ID / refresh tokens. |
| **API Gateway HTTP API** | One origin for the page and the API (so no CORS). A JWT authorizer guards every `/todos` route; `GET /` and `GET /{proxy+}` are public and go to the web Lambda. |
| **λ web** | Serves `index.html`, `app.js`, `styles.css` from a fixed whitelist, generates `config.js` from its environment, and sets CSP / HSTS / nosniff headers. Not in the VPC. |
| **λ list / create / update / delete-todo** | One function per route, each with its own IAM role and log group. They run in the private subnets of both AZs. |
| **Lambda layers** | `common` (HTTP helpers, caller identity), `data` (DynamoDB repository + cache), `deps` (third-party packages: `redis` client). |
| **ElastiCache Serverless (Valkey 8)** | Caches each user's todo list for 5 minutes. TLS, password auth through a restricted RBAC user, security-group locked to the Lambdas. |
| **Secrets Manager + KMS** | Generated cache passwords, encrypted with a dedicated customer-managed key. |
| **DynamoDB** | `todos` table, partitioned by user. Reached through a free VPC gateway endpoint. |
| **CloudWatch Logs** | One log group per function, 14-day retention. |
| **CloudWatch alarms** | 12 alarms on Lambda errors and throttles, API errors and latency, DynamoDB throttling, ElastiCache, and a log-based "cache degraded" metric. |
| **EventBridge rules** | CloudFormation failures and AWS Health events go to SNS; every alarm state change is kept in an ops event log. |
| **SNS alerts topic** | Single destination for alarms and events, with an optional email subscription. |

## Request flow

Loading the app, signing in and listing todos:

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant G as API Gateway
    participant W as λ web
    participant C as Cognito
    participant L as λ list-todos
    participant S as Secrets Manager
    participant V as ElastiCache
    participant D as DynamoDB

    B->>G: GET /, /app.js, /config.js
    G->>W: invoke (public route)
    W-->>B: static files + security headers
    B->>C: InitiateAuth (email, password)
    C-->>B: access, ID and refresh tokens
    B->>G: GET /todos (Authorization: Bearer access token)
    G->>G: JWT authorizer checks signature, expiry, issuer, client id
    G->>L: invoke with claims (sub = userId)
    opt first use in this execution environment, or after a cache error
        L->>S: GetSecretValue (cache credentials, KMS-decrypted)
        S-->>L: username + password
    end
    L->>V: GET todos:{userId}
    alt cache hit
        V-->>L: cached list
    else miss, or cache unavailable
        L->>D: Query userId
        D-->>L: items
        L->>V: SET todos:{userId} EX 300
    end
    L-->>B: 200 JSON list
```

Writes (`POST`, `PATCH`, `DELETE`) go to DynamoDB first, then delete the user's
cache entry so the next list read is fresh. When the access token is within a
minute of expiring, the browser refreshes it with the refresh token before calling
the API.

## Repository layout

```text
root.yaml                     root stack: wires the nested stacks together
stacks/
  shared.yaml                 DynamoDB todos table
  auth.yaml                   Cognito user pool + web client
  network.yaml                VPC, subnets, NAT, IGW, DynamoDB endpoint, security groups
  cache.yaml                  ElastiCache Serverless, Valkey users, secrets, KMS key
  iam.yaml                    per-function roles, log groups, shared policies
  layers.yaml                 common, data and deps layers
  api.yaml                    Lambdas, HTTP API, JWT authorizer, routes
  monitoring.yaml             alarms, log metric filters, EventBridge rules, SNS topic
functions/
  list_todos/ create_todo/ update_todo/ delete_todo/   one handler each
  web/index.py                serves the frontend
  web/static/                 index.html, app.js, styles.css
layers/
  common/python/http_utils.py JSON responses, body parsing, user id from claims
  data/python/todos_repo.py   DynamoDB access, validation, cache-aside
  data/python/cache.py        Valkey client, credentials from Secrets Manager, fail-open
  deps/requirements.txt       third-party packages, built into .build/ by deploy.sh
tests/test_handlers.py        handlers, layers, cache and web against in-memory fakes
docs/architecture.svg         the diagram above
deploy.sh / destroy.sh
```

## Stacks

Everything is one root stack (`multilambda-<env>`) with nested stacks. Values move
between them as parameters and outputs, not cross-stack exports, so updating a
layer (which creates a new version ARN) never blocks on an export in use.

```mermaid
flowchart LR
    shared[shared<br/>table] --> network[network<br/>VPC]
    shared --> iam
    network --> cache[cache<br/>Valkey + secrets]
    cache --> iam[iam<br/>roles]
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
| `shared` | DynamoDB table (on-demand, point-in-time recovery) | table name, table ARN |
| `auth` | User pool, web client (no secret) | issuer URL, client id |
| `network` | VPC, 2 public + 2 private subnets, IGW, 1–2 NAT gateways, DynamoDB gateway endpoint, 2 security groups | subnet ids, security group ids |
| `cache` | KMS key, 2 secrets, 2 Valkey users, user group, serverless cache | endpoint, port, secret ARN, key ARN |
| `iam` | 5 roles, 5 log groups, VPC-access policy, secret-read policy | role ARNs, log group names |
| `layers` | `common`, `data`, `deps` layer versions | layer ARNs |
| `api` | 5 functions, HTTP API, stage, JWT authorizer, 6 routes, invoke permissions | app URL, API id |
| `monitoring` | SNS topic, 12 alarms, 4 log metric filters, 3 EventBridge rules, ops event log group | alert topic ARN |

## API

All `/todos` routes need `Authorization: Bearer <Cognito access token>`. Without a
valid token API Gateway answers `401` before any Lambda runs. A user can only see
and change their own todos; another user's id returns `404`.

| Method and path | Body | Success | Errors |
| --- | --- | --- | --- |
| `GET /todos` | — | `200` list, oldest first | — |
| `POST /todos` | `{"title": "..."}` | `201` the new todo | `400` missing / empty / longer than 200 characters |
| `PATCH /todos/{id}` | `{"title": "..."}` and/or `{"done": true}` | `200` the updated todo | `400` invalid field or nothing to update, `404` |
| `DELETE /todos/{id}` | — | `204` | `404` |
| `GET /`, `GET /{file}` | — | the web app (public) | `404` for anything not in the whitelist |

A todo looks like:

```json
{ "todoId": "2f1c…", "title": "buy milk", "done": false, "createdAt": "2026-11-29T17:02:11.123456+00:00" }
```

Errors are `{"error": "message"}`. The stage is throttled at 50 requests/second
(burst 100).

## Data model and caching

**DynamoDB** table `multilambda-todos-<env>`:

| Attribute | Type | Notes |
| --- | --- | --- |
| `userId` | partition key | Cognito `sub`, taken from the verified token, never from the request |
| `todoId` | sort key | UUID v4 |
| `title` | string | trimmed, 1–200 characters |
| `done` | boolean | |
| `createdAt` | string | ISO 8601 UTC, used for ordering |

Updates and deletes use `attribute_exists(todoId)` conditions, so a missing todo, or
one belonging to someone else, is a `404` and never an accidental insert.

**Cache** (cache-aside, in `layers/data/python`):

- `GET /todos` reads `todos:{userId}` from Valkey; on a miss it queries DynamoDB and
  stores the result for 5 minutes.
- Every successful create, update and delete deletes that key.
- **Fail-open**: if Secrets Manager or the cache is unreachable (1 s timeouts), the
  request is served from DynamoDB. After a cache error the client is dropped, so the
  next request re-reads the secret, which recovers from a rotated password.
- The 5-minute TTL bounds staleness if an invalidation is ever lost.

## Security

**Authentication.** Cognito user pool, email as username, verified by emailed code.
Passwords: at least 8 characters with upper case, lower case and a number. The
client has no secret (it runs in the browser), uses `USER_PASSWORD_AUTH` and
refresh tokens, prevents user-existence leaks in errors, and supports token
revocation. Access and ID tokens last 1 hour, refresh tokens 30 days. Sign-out
calls `GlobalSignOut`.

**Authorization.** API Gateway's JWT authorizer validates every `/todos` request
(signature against Cognito's keys, expiry, issuer, client id). Handlers take the
user id from the verified claims only.

**IAM, least privilege per function:**

| Role | DynamoDB | Logs | Other |
| --- | --- | --- | --- |
| list-todos | `Query` on the table | own log group | VPC access, cache secret |
| create-todo | `PutItem` on the table | own log group | VPC access, cache secret |
| update-todo | `UpdateItem` on the table | own log group | VPC access, cache secret |
| delete-todo | `DeleteItem` on the table | own log group | VPC access, cache secret |
| web | none | own log group | none |

- All roles can only be assumed by Lambda in this account (`aws:SourceAccount`).
- *VPC access* is the set of EC2 network-interface actions Lambda needs to join a
  VPC. These actions can't be scoped to resources, so they're on `*`, but without
  the `logs:*` on every log group that AWS's managed VPC policy adds.
- *Cache secret* is `secretsmanager:GetSecretValue` on the app user's secret only,
  plus `kms:Decrypt` on its key only when called through Secrets Manager
  (`kms:ViaService`).
- The DynamoDB gateway endpoint has its own policy allowing only those four
  actions on the todos table.

**Secrets.** Both cache passwords are generated by Secrets Manager (32 characters)
and encrypted with a customer-managed KMS key with automatic rotation. CloudFormation
passes them to ElastiCache through dynamic references, so they never appear in
templates or parameters. Lambdas read them at runtime.

**Cache.** TLS only. The `default` user is disabled. The app user `todos-app` can
only run `GET`, `SET`, `DEL`, `PING` on `todos:*` keys. The cache's security group
accepts port 6379 from the Lambdas' security group only.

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

Everything is in `stacks/monitoring.yaml` and alerts go to one SNS topic,
`multilambda-<env>-alerts`. Alarms notify both when they fire and when they recover.

**Alarms** (all named `multilambda-<env>-…`, 5-minute periods, missing data = OK):

| Alarm | Fires when | Usually means |
| --- | --- | --- |
| `list-todos-errors`, `create-todo-errors`, `update-todo-errors`, `delete-todo-errors`, `web-errors` | ≥ 1 error in 5 min | An unhandled exception or timeout in that function (validation `4xx` responses don't count) |
| `lambda-throttles` | ≥ 1 throttle across all 5 functions | Concurrency limit reached |
| `api-5xx` | ≥ 5 server errors in 5 min | Lambda failures reaching users |
| `api-latency` | p95 > 1 s for 15 min | Slow DynamoDB, cold starts, or cache timeouts |
| `dynamodb-throttles` | ≥ 1 read or write throttle event | On-demand capacity is ramping up, or a hot partition |
| `cache-degraded` | ≥ 5 cache failures in 5 min | The cache or its secret is unreachable; users are served from DynamoDB, so they won't notice |
| `elasticache-throttled` | ≥ 1 throttled command | Load above the 5,000 ECPU/s limit set in `cache.yaml` |
| `elasticache-storage` | > 800 MB stored | Close to the 1 GB limit set in `cache.yaml` |

`cache-degraded` exists because the cache fails open, so no AWS metric would show
an outage. The data layer logs `cache degraded: …` on every failure; a metric filter
on each todo function's log group counts those lines into
`multilambda/<env>/CacheDegraded`. A test pins the phrase so the alarm can't be
broken by rewording the log message.

**EventBridge rules:**

| Rule | Matches | Goes to |
| --- | --- | --- |
| `stack-failures` | Root or nested stack of this env enters `ROLLBACK_IN_PROGRESS`, `UPDATE_ROLLBACK_IN_PROGRESS`, `UPDATE_ROLLBACK_FAILED` or `DELETE_FAILED` | SNS (one-line message with stack, status and reason) + ops log |
| `aws-health` | Any AWS Health event for the account (outages, scheduled maintenance) | SNS (one-line summary) + ops log |
| `alarm-history` | Any state change of this env's alarms | ops log |

The ops event log is the log group `/aws/events/multilambda-<env>`, kept 90 days. It
gives a searchable history of failures, health events and alarm transitions.

**Getting alerts:** deploy with `ALARM_EMAIL=you@example.com ./deploy.sh dev` and
click the confirmation link AWS emails you. You can also subscribe anything else
(Slack through AWS Chatbot, a pager, a Lambda) to the topic; its ARN is the root
stack's `AlertTopicArn` output.

## Deploy

**Prerequisites:** AWS CLI v2 with credentials and a default region, Python 3.13
with pip, and permission to create the resources above (`CAPABILITY_IAM`).

```bash
./deploy.sh dev                                  # or: ./deploy.sh prod
ALARM_EMAIL=you@example.com ./deploy.sh dev      # also email alerts to you
```

`deploy.sh`:

1. creates the artifact bucket `multilambda-artifacts-<account>-<region>` if needed
   (set `ARTIFACT_BUCKET` to use another);
2. builds the `deps` layer into `.build/layers/deps` with pip, for Linux arm64;
3. runs `aws cloudformation package` to zip and upload layers, function code and
   nested templates;
4. deploys the root stack `multilambda-<env>`, passing `ALARM_EMAIL` if set;
5. prints the app URL.

Open the URL, create an account, enter the emailed code, and you're in.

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
slowly, and the subnets can't be deleted until it does. The artifact bucket is kept.

## Develop and test

```bash
python3 -m unittest discover tests
```

The tests replace boto3, botocore and redis with in-memory fakes and cover: create
and list, validation, per-user isolation, update and delete, cache hits,
invalidation on every write, per-user cache keys, cache down, secret unavailable
and retried, reconnecting with a rotated password, the `cache degraded` log phrase
the alarm depends on, and the web Lambda's routing, config and headers. No AWS
account needed.

For UI changes, edit `functions/web/static/` and run `./deploy.sh dev`; only the
changed function is updated.

## Cost

Rough idle monthly cost in `us-east-1`; check current pricing for your region.

| Item | `dev` | `prod` |
| --- | --- | --- |
| NAT gateways (about $33 each, plus $0.045/GB) | ~$33 | ~$66 |
| ElastiCache Serverless minimum (100 MB stored) | ~$6 | ~$6 |
| KMS key | $1 | $1 |
| Secrets (2 × $0.40) | $0.80 | $0.80 |
| CloudWatch alarms (12 × $0.10) + 1 custom metric ($0.30) | $1.50 | $1.50 |
| Lambda, API Gateway, DynamoDB, Cognito, Logs, EventBridge, SNS | pay per use, ~$0 at low traffic | same |
| **Total at idle** | **~$43** | **~$76** |

NAT gateways dominate. The cheapest alternative is a Secrets Manager interface
endpoint instead of NAT (about $7 per AZ per month) if nothing else in the VPC needs
the internet.

## Limitations and next steps

- **No password rotation.** The cache password isn't rotated automatically; that
  needs a rotation Lambda that also updates the ElastiCache user. The app already
  copes with a changed password.
- **Revocation lag.** Signing out revokes the refresh token, but an access token
  already issued stays valid at the API for up to an hour.
- **Tokens in `localStorage`.** Mitigated by the strict CSP; an httpOnly-cookie
  backend flow would remove the risk entirely.
- **`USER_PASSWORD_AUTH`.** The password goes to Cognito over TLS instead of using
  SRP, to avoid a client library. Switch to SRP with the Amplify auth library if
  needed.
- **Cognito email.** The built-in sender allows about 50 emails a day; connect
  Amazon SES for real traffic.
- **No custom domain.** The app is on the `execute-api` URL; add an API Gateway
  custom domain with an ACM certificate for your own.
- **List size.** `GET /todos` returns everything, with no pagination.

## Troubleshooting

- **`Engine: valkey` rejected on the cache users or user group.** Change `Engine` to
  `redis` on `DefaultUser`, `AppUser` and `UserGroup` in `stacks/cache.yaml`; those
  work with Valkey caches.
- **`AccessDenied ... explicit deny in a service control policy`.** Your AWS
  Organization blocks the call. Deploy from an account or role it allows.
- **Stack deletion stuck on subnets or security groups.** Lambda is still releasing
  its network interfaces; wait, it finishes on its own.
- **Redeploy after a destroy fails on a secret name.** The old secret may still be
  scheduled for deletion. Remove it for good with
  `aws secretsmanager delete-secret --force-delete-without-recovery --secret-id multilambda/<env>/cache-app-user`
  (and the same for `cache-default-user`), then deploy again.
- **Cache never used** (every list hits DynamoDB), or the `cache-degraded` alarm
  fires. Search the todo functions' log groups for `cache degraded`; the line says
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
