import todos_repo
from http_utils import parse_body, response, user_id


def handler(event, context):
    body = parse_body(event)
    if body is None:
        return response(400, {"error": "body must be a JSON object"})

    changes = {}
    if "title" in body:
        title = todos_repo.clean_title(body["title"])
        if title is None:
            return response(400, {"error": f"'title' must be 1-{todos_repo.MAX_TITLE_LENGTH} characters"})
        changes["title"] = title
    if "done" in body:
        if not isinstance(body["done"], bool):
            return response(400, {"error": "'done' must be true or false"})
        changes["done"] = body["done"]
    if not changes:
        return response(400, {"error": "nothing to update: send 'title' and/or 'done'"})

    todo = todos_repo.update(user_id(event), event["pathParameters"]["id"], changes)
    if todo is None:
        return response(404, {"error": "not found"})
    return response(200, todo)
