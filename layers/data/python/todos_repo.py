"""Data layer: DynamoDB access for todos. Every call is scoped to one user's partition.

Lists are cached per user (cache-aside); every successful write invalidates that user's entry.
"""
import os
import uuid
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

import cache

MAX_TITLE_LENGTH = 200

_table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])


def clean_title(value):
    """Return the trimmed title, or None if it is not a 1..MAX_TITLE_LENGTH string."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= MAX_TITLE_LENGTH else None


def _public(item):
    return {k: v for k, v in item.items() if k != "userId"}


def _missing(error):
    return error.response["Error"]["Code"] == "ConditionalCheckFailedException"


def list_for(user_id):
    cached = cache.get_list(user_id)
    if cached is not None:
        return cached

    items = []
    kwargs = {"KeyConditionExpression": Key("userId").eq(user_id)}
    while True:
        page = _table.query(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    todos = sorted((_public(i) for i in items), key=lambda t: t["createdAt"])
    cache.set_list(user_id, todos)
    return todos


def create(user_id, title):
    item = {
        "userId": user_id,
        "todoId": str(uuid.uuid4()),
        "title": title,
        "done": False,
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    _table.put_item(Item=item)
    cache.invalidate(user_id)
    return _public(item)


def update(user_id, todo_id, changes):
    """Apply changes (title and/or done). Returns the updated todo, or None if it doesn't exist."""
    try:
        resp = _table.update_item(
            Key={"userId": user_id, "todoId": todo_id},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
            ConditionExpression="attribute_exists(todoId)",
            ExpressionAttributeNames={f"#{k}": k for k in changes},
            ExpressionAttributeValues={f":{k}": v for k, v in changes.items()},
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
