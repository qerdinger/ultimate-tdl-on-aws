import todos_repo
from http_utils import parse_body, response, user_id


def handler(event, context):
    body = parse_body(event)
    if body is None or not todos_repo.valid_data(body.get("data")):
        return response(400, {"error": "body must be {data: <encrypted todo>}"})
    todo = todos_repo.update(user_id(event), event["pathParameters"]["id"], body["data"])
    if todo is None:
        return response(404, {"error": "not found"})
    return response(200, todo)
