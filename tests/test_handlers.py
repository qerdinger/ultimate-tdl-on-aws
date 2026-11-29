"""Handler + layer tests against an in-memory fake DynamoDB table and fake Valkey cache.

Run: python3 -m unittest discover tests
"""
import importlib.util
import json
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeTable:
    def __init__(self):
        self.items = {}
        self.queries = 0

    def put_item(self, Item):
        self.items[(Item["userId"], Item["todoId"])] = dict(Item)

    def query(self, KeyConditionExpression, **_):
        self.queries += 1
        _, user_id = KeyConditionExpression
        return {"Items": [dict(v) for (u, _t), v in self.items.items() if u == user_id]}

    def update_item(self, Key, ExpressionAttributeNames, ExpressionAttributeValues, **_):
        key = (Key["userId"], Key["todoId"])
        if key not in self.items:
            raise ClientError("ConditionalCheckFailedException")
        for alias, name in ExpressionAttributeNames.items():
            self.items[key][name] = ExpressionAttributeValues[":" + alias[1:]]
        return {"Attributes": dict(self.items[key])}

    def delete_item(self, Key, **_):
        key = (Key["userId"], Key["todoId"])
        if key not in self.items:
            raise ClientError("ConditionalCheckFailedException")
        del self.items[key]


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


TABLE = FakeTable()
CACHE = FakeRedis()
SECRETS = FakeSecretsManager()


def _connect(**kwargs):
    CACHE.connections.append(kwargs)
    return CACHE


def _install_fakes():
    """Stub boto3/botocore/redis so the layers import without AWS."""
    boto3 = types.ModuleType("boto3")
    boto3.resource = lambda _name: types.SimpleNamespace(Table=lambda _n: TABLE)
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
    os.environ.update(TABLE_NAME="test", CACHE_HOST="cache.local", CACHE_SECRET_ARN="arn:secret", AWS_REGION="eu-west-1", USER_POOL_CLIENT_ID="client123")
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
web = _handler("web")


def event(user, body=None, todo_id=None, raw_body=None):
    return {
        "body": raw_body if raw_body is not None else (json.dumps(body) if body is not None else None),
        "pathParameters": {"id": todo_id} if todo_id else None,
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": user}}}},
    }


def body(resp):
    return json.loads(resp["body"]) if "body" in resp else None


class TodoApiTest(unittest.TestCase):
    def setUp(self):
        TABLE.items.clear()
        TABLE.queries = 0
        CACHE.data.clear()
        CACHE.down = False
        CACHE.connections.clear()
        SECRETS.down = False
        SECRETS.password = "s3cret"
        sys.modules["cache"]._client = None

    def create(self, user, title):
        resp = create_todo(event(user, {"title": title}), None)
        self.assertEqual(resp["statusCode"], 201)
        return body(resp)

    def titles(self, user):
        return [t["title"] for t in body(list_todos(event(user), None))]

    def test_create_and_list(self):
        first = self.create("alice", "  buy milk  ")
        self.create("alice", "walk dog")
        self.assertEqual(first["title"], "buy milk")
        self.assertFalse(first["done"])
        self.assertNotIn("userId", first)
        self.assertEqual(self.titles("alice"), ["buy milk", "walk dog"])

    def test_users_are_isolated(self):
        todo = self.create("alice", "secret")
        self.assertEqual(self.titles("bob"), [])
        self.assertEqual(update_todo(event("bob", {"done": True}, todo["todoId"]), None)["statusCode"], 404)
        self.assertEqual(delete_todo(event("bob", todo_id=todo["todoId"]), None)["statusCode"], 404)
        self.assertEqual(self.titles("alice"), ["secret"])

    def test_update(self):
        todo = self.create("alice", "draft")
        resp = update_todo(event("alice", {"title": "final", "done": True}, todo["todoId"]), None)
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual((body(resp)["title"], body(resp)["done"]), ("final", True))

    def test_update_validation(self):
        todo_id = self.create("alice", "x")["todoId"]
        for payload in ({}, {"done": "yes"}, {"title": ""}, {"title": "a" * 201}, {"title": 5}):
            with self.subTest(payload=payload):
                self.assertEqual(update_todo(event("alice", payload, todo_id), None)["statusCode"], 400)
        self.assertEqual(update_todo(event("alice", raw_body="[1]", todo_id=todo_id), None)["statusCode"], 400)

    def test_create_validation(self):
        for e in (event("alice", {}), event("alice", {"title": "   "}), event("alice", raw_body="not json")):
            with self.subTest(event=e["body"]):
                self.assertEqual(create_todo(e, None)["statusCode"], 400)
        self.assertEqual(TABLE.items, {})

    def test_delete(self):
        todo_id = self.create("alice", "x")["todoId"]
        resp = delete_todo(event("alice", todo_id=todo_id), None)
        self.assertEqual(resp["statusCode"], 204)
        self.assertNotIn("body", resp)
        self.assertEqual(delete_todo(event("alice", todo_id=todo_id), None)["statusCode"], 404)

    # --- cache ---

    def test_list_is_served_from_cache(self):
        self.create("alice", "a")
        self.titles("alice")
        self.titles("alice")
        self.assertEqual(TABLE.queries, 1)

    def test_every_write_invalidates_the_cache(self):
        todo_id = self.create("alice", "a")["todoId"]
        self.assertEqual(self.titles("alice"), ["a"])

        update_todo(event("alice", {"title": "b"}, todo_id), None)
        self.assertEqual(self.titles("alice"), ["b"])

        self.create("alice", "c")
        self.assertEqual(self.titles("alice"), ["b", "c"])

        delete_todo(event("alice", todo_id=todo_id), None)
        self.assertEqual(self.titles("alice"), ["c"])

    def test_cache_is_per_user(self):
        self.create("alice", "a")
        self.titles("alice")
        self.assertEqual(self.titles("bob"), [])

    def test_works_when_cache_is_down(self):
        CACHE.down = True
        todo_id = self.create("alice", "a")["todoId"]
        self.assertEqual(self.titles("alice"), ["a"])
        self.assertEqual(update_todo(event("alice", {"done": True}, todo_id), None)["statusCode"], 200)
        self.assertEqual(delete_todo(event("alice", todo_id=todo_id), None)["statusCode"], 204)

    def test_cache_failures_log_the_phrase_the_alarm_counts(self):
        # stacks/monitoring.yaml's metric filters match '"cache degraded"'
        with self.assertLogs("cache", level="WARNING") as logs:
            CACHE.down = True
            self.titles("alice")
            CACHE.down = False
            SECRETS.down = True
            self.titles("alice")
        # get + set per request, each retrying the connection: 2 requests x 2 failures
        self.assertEqual(len(logs.output), 4)
        for line in logs.output:
            self.assertIn("cache degraded", line)

    def test_logs_in_with_credentials_from_secrets_manager(self):
        self.titles("alice")
        self.assertEqual(len(CACHE.connections), 1)
        conn = CACHE.connections[0]
        self.assertEqual((conn["username"], conn["password"], conn["ssl"]), ("todos-app", "s3cret", True))
        self.titles("alice")
        self.assertEqual(len(CACHE.connections), 1)  # reused, secret not re-read

    def test_works_when_secret_is_unavailable_and_retries_later(self):
        SECRETS.down = True
        self.create("alice", "a")
        self.assertEqual(self.titles("alice"), ["a"])
        self.assertEqual(CACHE.connections, [])

        SECRETS.down = False
        self.titles("alice")
        self.assertEqual(len(CACHE.connections), 1)

    def test_reconnects_with_fresh_secret_after_cache_error(self):
        self.titles("alice")
        CACHE.down = True
        SECRETS.password = "rotated"
        self.titles("alice")  # fails over to DynamoDB, drops the client
        CACHE.down = False
        self.titles("alice")
        self.assertEqual(CACHE.connections[-1]["password"], "rotated")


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
        self.assertTrue(self.get("/app.js")["headers"]["Content-Type"].startswith("text/javascript"))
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
