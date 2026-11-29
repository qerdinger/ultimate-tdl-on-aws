"""Data layer: per-user cache of the todo list in ElastiCache (Valkey).

Fails open: if the cache (or its credentials in Secrets Manager) is unavailable,
reads return a miss and writes are skipped, so callers fall back to DynamoDB.
Every such failure logs "cache degraded: ...", which monitoring.yaml counts and alarms on.
Entries expire after TTL_SECONDS, which bounds staleness if an invalidation is lost.
"""
import json
import logging
import os
import ssl

import boto3
import redis  # from the deps layer; speaks the Valkey protocol
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

TTL_SECONDS = 300

_log = logging.getLogger(__name__)
# Short timeouts: a slow Secrets Manager shouldn't hold up requests the cache is only speeding up
_secrets = boto3.client(
    "secretsmanager",
    config=Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 1}),
)
_client = None


def _connect():
    """Return a client logged in with the credentials from Secrets Manager, created on
    first use. Returns None if the secret can't be read; the next call tries again."""
    global _client
    if _client is None:
        try:
            secret = json.loads(
                _secrets.get_secret_value(SecretId=os.environ["CACHE_SECRET_ARN"])["SecretString"]
            )
        except (BotoCoreError, ClientError):
            _log.warning("cache degraded: could not read credentials", exc_info=True)
            return None
        _client = redis.Redis(
            host=os.environ["CACHE_HOST"],
            port=int(os.environ.get("CACHE_PORT", "6379")),
            username=secret["username"],
            password=secret["password"],
            # ElastiCache Serverless requires TLS; verify its certificate, TLS 1.2 or newer
            ssl=True,
            ssl_cert_reqs="required",
            ssl_min_version=ssl.TLSVersion.TLSv1_2,
            socket_connect_timeout=1,
            socket_timeout=1,
            # Skip CLIENT SETINFO on connect: the app user may only run get/set/del/ping
            lib_name=None,
            lib_version=None,
        )
    return _client


def _failed(action):
    """Log and drop the client, so the next call re-reads the secret (it may have been rotated)."""
    global _client
    _log.warning("cache degraded: %s failed", action, exc_info=True)
    _client = None


def _key(user_id):
    return f"todos:{user_id}"


def get_list(user_id):
    """Return the cached todo list, or None on a miss or cache error."""
    client = _connect()
    if client is None:
        return None
    try:
        raw = client.get(_key(user_id))
    except redis.RedisError:
        _failed("get")
        return None
    return json.loads(raw) if raw is not None else None


def set_list(user_id, todos):
    client = _connect()
    if client is None:
        return
    try:
        client.set(_key(user_id), json.dumps(todos), ex=TTL_SECONDS)
    except redis.RedisError:
        _failed("set")


def invalidate(user_id):
    client = _connect()
    if client is None:
        return
    try:
        client.delete(_key(user_id))
    except redis.RedisError:
        _failed("invalidate")
