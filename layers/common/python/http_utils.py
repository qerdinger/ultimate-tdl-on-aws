"""Common layer: HTTP helpers shared by every function."""
import base64
import json
from decimal import Decimal


def _default(o):
    # DynamoDB returns numbers as Decimal, which json can't serialize
    if isinstance(o, Decimal):
        return int(o) if o % 1 == 0 else float(o)
    raise TypeError(f"Not serializable: {type(o)}")


def response(status, body=None):
    resp = {"statusCode": status, "headers": {"Content-Type": "application/json"}}
    if body is not None:
        resp["body"] = json.dumps(body, default=_default)
    return resp


def parse_body(event):
    """Return the JSON body as a dict, or None if it is missing, invalid or not an object."""
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def user_id(event):
    """Cognito user id (sub) from the JWT that the API Gateway authorizer already verified."""
    return event["requestContext"]["authorizer"]["jwt"]["claims"]["sub"]
