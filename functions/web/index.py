"""Serves the single-page web app from the same API Gateway as the API (so no CORS).

Files are read once per cold start from static/; config.js is generated from the
environment so the page always matches the deployed stack.
"""
import json
import os
import pathlib

STATIC_DIR = pathlib.Path(__file__).parent / "static"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
REGION = os.environ["AWS_REGION"]

# Whitelist of servable paths, so a request path can never reach the filesystem
_files = {
    "/" + p.name: (p.read_text(), CONTENT_TYPES[p.suffix])
    for p in STATIC_DIR.iterdir()
    if p.suffix in CONTENT_TYPES
}
_files["/"] = _files["/index.html"]
_files["/config.js"] = (
    "window.APP_CONFIG = "
    + json.dumps({"region": REGION, "userPoolClientId": os.environ["USER_POOL_CLIENT_ID"], "apiUrl": ""})
    + ";\n",
    CONTENT_TYPES[".js"],
)

HEADERS = {
    # Scripts only from this origin; network calls only to this API and Cognito
    "Content-Security-Policy": (
        f"default-src 'self'; connect-src 'self' https://cognito-idp.{REGION}.amazonaws.com; "
        "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def handler(event, context):
    found = _files.get(event.get("rawPath", "/"))
    if found is None:
        return {"statusCode": 404, "headers": {**HEADERS, "Content-Type": "text/plain"}, "body": "Not found"}
    body, content_type = found
    return {"statusCode": 200, "headers": {**HEADERS, "Content-Type": content_type}, "body": body}
