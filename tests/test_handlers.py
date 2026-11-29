"""Handler + layer tests against in-memory fakes of DynamoDB, Valkey and Secrets Manager.

The server only ever handles ciphertext, so these tests use opaque stand-in blobs
("v1." + base64); the real browser encryption is tested in tests/vault.test.mjs.

Run: python3 -m unittest discover tests
"""
import base64
import importlib.util
import json
import os
import ssl
import sys
import types
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeTable:
    def __init__(self, key_names):
        self.key_names = key_names
        self.items = {}
        self.queries = 0

    def _key(self, item):
        return tuple(item[k] for k in self.key_names)

    def put_item(self, Item, ConditionExpression=None):
        key = self._key(Item)
        if ConditionExpression and "attribute_not_exists" in ConditionExpression and key in self.items:
            raise ClientError("ConditionalCheckFailedException")
        self.items[key] = dict(Item)

    def get_item(self, Key):
        item = self.items.get(self._key(Key))
        return {"Item": dict(item)} if item else {}

    def query(self, KeyConditionExpression, **_):
        self.queries += 1
        _, user_id = KeyConditionExpression
        return {"Items": [dict(v) for k, v in self.items.items() if k[0] == user_id]}

    def update_item(self, Key, ExpressionAttributeNames, ExpressionAttributeValues, **_):
        key = self._key(Key)
        if key not in self.items:
            raise ClientError("ConditionalCheckFailedException")
        for alias, name in ExpressionAttributeNames.items():
            self.items[key][name] = ExpressionAttributeValues[":" + alias[1:]]
        return {"Attributes": dict(self.items[key])}

    def delete_item(self, Key, ConditionExpression=None):
        key = self._key(Key)
        if key not in self.items:
            if ConditionExpression:
                raise ClientError("ConditionalCheckFailedException")
            return
        del self.items[key]

    def batch_writer(self):
        table = self

        class Batch:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def delete_item(self, Key):
                table.delete_item(Key=Key)

        return Batch()


class RedisError(Exception):
    pass


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.down = False
        self.connections = []  # kwargs of every redis.Redis(...) call

    def _check(self):
        if self.down:
            raise RedisError("connection refused")

    def get(self, key):
        self._check()
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self._check()
        self.data[key] = value.encode()

    def delete(self, key):
        self._check()
        self.data.pop(key, None)


class FakeSecretsManager:
    def __init__(self):
        self.down = False
        self.password = "s3cret"

    def get_secret_value(self, SecretId):
        if self.down:
            raise ClientError("AccessDeniedException")
        assert SecretId == "arn:secret"
        return {"SecretString": json.dumps({"username": "todos-app", "password": self.password})}


TODOS = FakeTable(("userId", "todoId"))
VAULTS = FakeTable(("userId",))
CACHE = FakeRedis()
SECRETS = FakeSecretsManager()


def _connect(**kwargs):
    CACHE.connections.append(kwargs)
    return CACHE


def _install_fakes():
    """Stub boto3/botocore/redis so the layers import without AWS."""
    tables = {"todos-test": TODOS, "vaults-test": VAULTS}
    boto3 = types.ModuleType("boto3")
    boto3.resource = lambda _name: types.SimpleNamespace(Table=lambda name: tables[name])
    boto3.client = lambda name, **_: SECRETS
    conditions = types.ModuleType("boto3.dynamodb.conditions")
    conditions.Key = lambda name: types.SimpleNamespace(eq=lambda v: (name, v))
    exceptions = types.ModuleType("botocore.exceptions")
    exceptions.ClientError = ClientError
    exceptions.BotoCoreError = type("BotoCoreError", (Exception,), {})
    config = types.ModuleType("botocore.config")
    config.Config = lambda **_: None
    redis = types.ModuleType("redis")
    redis.Redis = _connect
    redis.RedisError = RedisError
    sys.modules.update({
        "boto3": boto3,
        "boto3.dynamodb": types.ModuleType("boto3.dynamodb"),
        "boto3.dynamodb.conditions": conditions,
        "botocore": types.ModuleType("botocore"),
        "botocore.exceptions": exceptions,
        "botocore.config": config,
        "redis": redis,
    })
    os.environ.update(
        TABLE_NAME="todos-test",
        VAULTS_TABLE_NAME="vaults-test",
        CACHE_HOST="cache.local",
        CACHE_SECRET_ARN="arn:secret",
        AWS_REGION="eu-west-1",
        USER_POOL_CLIENT_ID="client123",
    )
    # Lambda puts each layer's python/ dir on sys.path; mirror that
    sys.path[:0] = [os.path.join(ROOT, "layers", "common", "python"), os.path.join(ROOT, "layers", "data", "python")]


def _handler(name):
    spec = importlib.util.spec_from_file_location(f"fn_{name}", os.path.join(ROOT, "functions", name, "index.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.handler


_install_fakes()
list_todos = _handler("list_todos")
create_todo = _handler("create_todo")
update_todo = _handler("update_todo")
delete_todo = _handler("delete_todo")
vault = _handler("vault")
web = _handler("web")


def event(user, body=None, todo_id=None, raw_body=None, method="GET"):
    return {
        "body": raw_body if raw_body is not None else (json.dumps(body) if body is not None else None),
        "pathParameters": {"id": todo_id} if todo_id else None,
        "requestContext": {"http": {"method": method}, "authorizer": {"jwt": {"claims": {"sub": user}}}},
    }


def body(resp):
    return json.loads(resp["body"]) if "body" in resp else None


def blob(label):
    """Stand-in for browser ciphertext: right shape, opaque to the server."""
    return "v1." + base64.b64encode(label.encode()).decode()


def reset_fakes():
    for table in (TODOS, VAULTS):
        table.items.clear()
        table.queries = 0
    CACHE.data.clear()
    CACHE.down = False
    CACHE.connections.clear()
    SECRETS.down = False
    SECRETS.password = "s3cret"
    sys.modules["cache"]._client = None


class TodoApiTest(unittest.TestCase):
    def setUp(self):
        reset_fakes()

    def create(self, user, label, todo_id=None):
        todo_id = todo_id or str(uuid.uuid4())
        resp = create_todo(event(user, {"todoId": todo_id, "data": blob(label)}), None)
        self.assertEqual(resp["statusCode"], 201)
        return body(resp)

    def update(self, user, todo_id, label):
        return update_todo(event(user, {"data": blob(label)}, todo_id), None)

    def blobs(self, user):
        return [t["data"] for t in body(list_todos(event(user), None))]

    def test_create_and_list(self):
        todo_id = str(uuid.uuid4())
        first = self.create("alice", "buy milk", todo_id)
        self.create("alice", "walk dog")
        self.assertEqual(first["todoId"], todo_id)
        self.assertEqual(first["data"], blob("buy milk"))
        self.assertIn("createdAt", first)
        self.assertNotIn("userId", first)
        self.assertEqual(self.blobs("alice"), [blob("buy milk"), blob("walk dog")])

    def test_server_stores_only_ciphertext(self):
        # Even if a client sends plaintext fields, only the ciphertext is stored
        todo_id = str(uuid.uuid4())
        create_todo(event("alice", {"todoId": todo_id, "data": blob("x"), "title": "plain", "done": True}), None)
        stored = TODOS.items[("alice", todo_id)]
        self.assertEqual(set(stored), {"userId", "todoId", "data", "createdAt"})

    def test_create_validation(self):
        good_id = str(uuid.uuid4())
        bad_bodies = [
            {},
            {"title": "plaintext is rejected"},
            {"todoId": good_id},
            {"data": blob("x")},
            {"todoId": "not-a-uuid", "data": blob("x")},
            {"todoId": good_id.upper(), "data": blob("x")},
            {"todoId": good_id, "data": "plaintext"},
            {"todoId": good_id, "data": "v1.not base64!"},
            {"todoId": good_id, "data": "v1." + "A" * 2048},
            {"todoId": good_id, "data": 5},
        ]
        for payload in bad_bodies:
            with self.subTest(payload=str(payload)[:60]):
                self.assertEqual(create_todo(event("alice", payload), None)["statusCode"], 400)
        self.assertEqual(create_todo(event("alice", raw_body="not json"), None)["statusCode"], 400)
        self.assertEqual(TODOS.items, {})

    def test_duplicate_id_is_a_conflict(self):
        todo_id = str(uuid.uuid4())
        self.create("alice", "first", todo_id)
        resp = create_todo(event("alice", {"todoId": todo_id, "data": blob("second")}), None)
        self.assertEqual(resp["statusCode"], 409)
        self.assertEqual(self.blobs("alice"), [blob("first")])

    def test_users_are_isolated(self):
        todo = self.create("alice", "secret")
        self.assertEqual(self.blobs("bob"), [])
        self.assertEqual(self.update("bob", todo["todoId"], "hijack")["statusCode"], 404)
        self.assertEqual(delete_todo(event("bob", todo_id=todo["todoId"]), None)["statusCode"], 404)
        # Same id under another user is a separate todo
        self.create("bob", "mine", todo["todoId"])
        self.assertEqual(self.blobs("alice"), [blob("secret")])

    def test_update(self):
        todo = self.create("alice", "draft")
        resp = self.update("alice", todo["todoId"], "final")
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(body(resp)["data"], blob("final"))
        self.assertEqual(self.update("alice", str(uuid.uuid4()), "x")["statusCode"], 404)

    def test_update_validation(self):
        todo_id = self.create("alice", "x")["todoId"]
        for payload in ({}, {"data": "plaintext"}, {"title": "x"}, {"done": True}):
            with self.subTest(payload=payload):
                self.assertEqual(update_todo(event("alice", payload, todo_id), None)["statusCode"], 400)
        self.assertEqual(update_todo(event("alice", raw_body="[1]", todo_id=todo_id), None)["statusCode"], 400)

    def test_delete(self):
        todo_id = self.create("alice", "x")["todoId"]
        resp = delete_todo(event("alice", todo_id=todo_id), None)
        self.assertEqual(resp["statusCode"], 204)
        self.assertNotIn("body", resp)
        self.assertEqual(delete_todo(event("alice", todo_id=todo_id), None)["statusCode"], 404)

    # --- cache ---

    def test_list_is_served_from_cache(self):
        self.create("alice", "a")
        self.blobs("alice")
        self.blobs("alice")
        self.assertEqual(TODOS.queries, 1)

    def test_every_write_invalidates_the_cache(self):
        todo_id = self.create("alice", "a")["todoId"]
        self.assertEqual(self.blobs("alice"), [blob("a")])

        self.update("alice", todo_id, "b")
        self.assertEqual(self.blobs("alice"), [blob("b")])

        self.create("alice", "c")
        self.assertEqual(self.blobs("alice"), [blob("b"), blob("c")])

        delete_todo(event("alice", todo_id=todo_id), None)
        self.assertEqual(self.blobs("alice"), [blob("c")])

    def test_cache_is_per_user(self):
        self.create("alice", "a")
        self.blobs("alice")
        self.assertEqual(self.blobs("bob"), [])

    def test_works_when_cache_is_down(self):
        CACHE.down = True
        todo_id = self.create("alice", "a")["todoId"]
        self.assertEqual(self.blobs("alice"), [blob("a")])
        self.assertEqual(self.update("alice", todo_id, "b")["statusCode"], 200)
        self.assertEqual(delete_todo(event("alice", todo_id=todo_id), None)["statusCode"], 204)

    def test_cache_failures_log_the_phrase_the_alarm_counts(self):
        # stacks/monitoring.yaml's metric filters match '"cache degraded"'
        with self.assertLogs("cache", level="WARNING") as logs:
            CACHE.down = True
            self.blobs("alice")
            CACHE.down = False
            SECRETS.down = True
            self.blobs("alice")
        # get + set per request, each retrying the connection: 2 requests x 2 failures
        self.assertEqual(len(logs.output), 4)
        for line in logs.output:
            self.assertIn("cache degraded", line)

    def test_cache_connection_uses_secret_and_verified_tls(self):
        self.blobs("alice")
        self.assertEqual(len(CACHE.connections), 1)
        conn = CACHE.connections[0]
        self.assertEqual((conn["username"], conn["password"]), ("todos-app", "s3cret"))
        self.assertTrue(conn["ssl"])
        self.assertEqual(conn["ssl_cert_reqs"], "required")
        self.assertEqual(conn["ssl_min_version"], ssl.TLSVersion.TLSv1_2)
        self.blobs("alice")
        self.assertEqual(len(CACHE.connections), 1)  # reused, secret not re-read

    def test_works_when_secret_is_unavailable_and_retries_later(self):
        SECRETS.down = True
        self.create("alice", "a")
        self.assertEqual(self.blobs("alice"), [blob("a")])
        self.assertEqual(CACHE.connections, [])

        SECRETS.down = False
        self.blobs("alice")
        self.assertEqual(len(CACHE.connections), 1)

    def test_reconnects_with_fresh_secret_after_cache_error(self):
        self.blobs("alice")
        CACHE.down = True
        SECRETS.password = "rotated"
        self.blobs("alice")  # fails over to DynamoDB, drops the client
        CACHE.down = False
        self.blobs("alice")
        self.assertEqual(CACHE.connections[-1]["password"], "rotated")


RECORD = {
    "salt": base64.b64encode(b"s" * 16).decode(),
    "iv": base64.b64encode(b"i" * 12).decode(),
    "wrappedKey": base64.b64encode(b"k" * 48).decode(),
    "iterations": 600_000,
}


class VaultTest(unittest.TestCase):
    def setUp(self):
        reset_fakes()

    def call(self, user, method, payload=None):
        return vault(event(user, payload, method=method), None)

    def test_no_vault_until_set_up(self):
        self.assertEqual(self.call("alice", "GET")["statusCode"], 404)

    def test_create_then_get(self):
        resp = self.call("alice", "PUT", RECORD)
        self.assertEqual(resp["statusCode"], 201)
        got = self.call("alice", "GET")
        self.assertEqual(got["statusCode"], 200)
        self.assertEqual(body(got), RECORD)

    def test_never_overwrites_an_existing_vault(self):
        self.call("alice", "PUT", RECORD)
        other = {**RECORD, "wrappedKey": base64.b64encode(b"x" * 48).decode()}
        self.assertEqual(self.call("alice", "PUT", other)["statusCode"], 409)
        self.assertEqual(body(self.call("alice", "GET")), RECORD)

    def test_rejects_malformed_records(self):
        bad = [
            {},
            {**RECORD, "salt": "not base64!"},
            {**RECORD, "wrappedKey": "A" * 600},
            {k: v for k, v in RECORD.items() if k != "iv"},
            {**RECORD, "iterations": 1000},
            {**RECORD, "iterations": 100_000_000},
            {**RECORD, "iterations": "600000"},
            {**RECORD, "iterations": True},
        ]
        for payload in bad:
            with self.subTest(payload=str(payload)[:60]):
                self.assertEqual(self.call("alice", "PUT", payload)["statusCode"], 400)
        self.assertEqual(VAULTS.items, {})

    def test_vaults_are_per_user(self):
        self.call("alice", "PUT", RECORD)
        self.assertEqual(self.call("bob", "GET")["statusCode"], 404)

    def test_reset_deletes_vault_and_only_that_users_todos(self):
        self.call("alice", "PUT", RECORD)
        for user in ("alice", "alice", "bob"):
            create_todo(event(user, {"todoId": str(uuid.uuid4()), "data": blob("x")}), None)
        list_todos(event("alice"), None)  # warm alice's cache entry

        resp = self.call("alice", "DELETE")
        self.assertEqual(resp["statusCode"], 204)
        self.assertEqual(self.call("alice", "GET")["statusCode"], 404)
        self.assertEqual(body(list_todos(event("alice"), None)), [])  # cache was invalidated
        self.assertEqual(len(body(list_todos(event("bob"), None))), 1)


class WebTest(unittest.TestCase):
    def get(self, path):
        return web({"rawPath": path}, None)

    def test_serves_index_at_root(self):
        resp = self.get("/")
        self.assertEqual(resp["statusCode"], 200)
        self.assertTrue(resp["headers"]["Content-Type"].startswith("text/html"))
        self.assertIn("<title>Todos</title>", resp["body"])
        self.assertIn("cognito-idp.eu-west-1.amazonaws.com", resp["headers"]["Content-Security-Policy"])

    def test_serves_assets(self):
        for path in ("/app.js", "/vault.js"):
            with self.subTest(path=path):
                self.assertTrue(self.get(path)["headers"]["Content-Type"].startswith("text/javascript"))
        self.assertTrue(self.get("/styles.css")["headers"]["Content-Type"].startswith("text/css"))

    def test_config_comes_from_environment(self):
        config = self.get("/config.js")["body"]
        self.assertIn('"userPoolClientId": "client123"', config)
        self.assertIn('"apiUrl": ""', config)

    def test_unknown_paths_are_404(self):
        for path in ("/nope", "/../index.py", "/index.py", "/static/app.js"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)["statusCode"], 404)


if __name__ == "__main__":
    unittest.main()
