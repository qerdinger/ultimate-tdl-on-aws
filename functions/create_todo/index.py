import todos_repo
from http_utils import parse_body, response, user_id


def handler(event, context):
    body = parse_body(event)
    title = todos_repo.clean_title(body.get("title")) if body is not None else None
    if title is None:
        return response(400, {"error": f"'title' must be 1-{todos_repo.MAX_TITLE_LENGTH} characters"})
    return response(201, todos_repo.create(user_id(event), title))
