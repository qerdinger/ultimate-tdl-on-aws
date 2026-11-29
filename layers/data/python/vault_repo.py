"""Data layer: each user's "vault", the record that lets their browser recover their data key.

The browser generates a random AES-256 data key and wraps (encrypts) it with a key
derived from the user's passphrase (PBKDF2). Only the wrapped key and the derivation
parameters are stored here; the passphrase and the data key never reach the server.
"""
import os
import re

import boto3
from botocore.exceptions import ClientError

FIELDS = ("salt", "iv", "wrappedKey")
MIN_ITERATIONS = 100_000
MAX_ITERATIONS = 10_000_000
_B64 = re.compile(r"^[A-Za-z0-9+/]{1,512}={0,2}$")

_table = boto3.resource("dynamodb").Table(os.environ["VAULTS_TABLE_NAME"])


def clean(body):
    """Return the vault record from a request body, or None if it is malformed."""
    if not all(isinstance(body.get(f), str) and _B64.match(body[f]) for f in FIELDS):
        return None
    iterations = body.get("iterations")
    if type(iterations) is not int or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        return None
    return {**{f: body[f] for f in FIELDS}, "iterations": iterations}


def get(user_id):
    item = _table.get_item(Key={"userId": user_id}).get("Item")
    if item is None:
        return None
    # DynamoDB returns numbers as Decimal
    return {**{f: item[f] for f in FIELDS}, "iterations": int(item["iterations"])}


def create(user_id, record):
    """Store the user's vault. Returns False if they already have one (never overwrite a key)."""
    try:
        _table.put_item(
            Item={"userId": user_id, **record},
            ConditionExpression="attribute_not_exists(userId)",
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True


def delete(user_id):
    _table.delete_item(Key={"userId": user_id})
