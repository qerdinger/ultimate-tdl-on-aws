"""Data layer: DynamoDB access for todos. Every call is scoped to one user's partition.

Todos are end-to-end encrypted: `data` is ciphertext produced in the browser
(see functions/web/static/vault.js), so the server stores and returns it without
being able to read it. The server only checks its shape and size.

Lists are cached per user (cache-aside); every successful write invalidates that user's entry.
"""
import os
import re
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import cache

# A 200-character title is at most ~1,150 base64 characters once encrypted
MAX_DATA_LENGTH = 2048
_DATA = re.compile(r"^v1\.[A-Za-z0-9+/]+={0,2}$")  # "v1." + base64(iv || ciphertext)
# The browser picks the id (crypto.randomUUID) because it's bound into the ciphertext
_TODO_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])


def valid_data(value):
    return isinstance(value, str) and len(value) <= MAX_DATA_LENGTH and bool(_DATA.match(value))


def valid_todo_id(value):
    return isinstance(value, str) and bool(_TODO_ID.match(value))


def _public(item):
    return {k: v for k, v in item.items() if k != "userId"}


def _missing(error):
    return error.response["Error"]["Code"] == "ConditionalCheckFailedException"


def _query_all(user_id, **kwargs):
    items = []
    kwargs["KeyConditionExpression"] = Key("userId").eq(user_id)
    while True:
        page = _table.query(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def list_for(user_id):
    cached = cache.get_list(user_id)
    if cached is not None:
        return cached

    todos = sorted((_public(i) for i in _query_all(user_id)), key=lambda t: t["createdAt"])
    cache.set_list(user_id, todos)
    return todos


def create(user_id, todo_id, data):
    """Returns the new todo, or None if this user already has a todo with that id."""
    item = {
        "userId": user_id,
        "todoId": todo_id,
        "data": data,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _table.put_item(Item=item, ConditionExpression="attribute_not_exists(todoId)")
    except ClientError as e:
        if _missing(e):
            return None
        raise
    cache.invalidate(user_id)
    return _public(item)


def update(user_id, todo_id, data):
    """Replace the todo's ciphertext. Returns the updated todo, or None if it doesn't exist."""
    try:
        resp = _table.update_item(
            Key={"userId": user_id, "todoId": todo_id},
            UpdateExpression="SET #data = :data",
            ConditionExpression="attribute_exists(todoId)",
            ExpressionAttributeNames={"#data": "data"},
            ExpressionAttributeValues={":data": data},
            ReturnValues="ALL_NEW",
        )
    except ClientError as e:
        if _missing(e):
            return None
        raise
    cache.invalidate(user_id)
    return _public(resp["Attributes"])


def delete(user_id, todo_id):
    """Returns False if the todo doesn't exist."""
    try:
        _table.delete_item(
            Key={"userId": user_id, "todoId": todo_id},
            ConditionExpression="attribute_exists(todoId)",
        )
    except ClientError as e:
        if _missing(e):
            return False
        raise
    cache.invalidate(user_id)
    return True


def delete_all(user_id):
    """Delete every todo of this user (used when they reset a forgotten passphrase)."""
    keys = _query_all(user_id, ProjectionExpression="userId, todoId")
    with _table.batch_writer() as batch:
        for key in keys:
            batch.delete_item(Key={"userId": key["userId"], "todoId": key["todoId"]})
    cache.invalidate(user_id)
