import todos_repo
from http_utils import parse_body, response, user_id


def handler(event, context):
    body = parse_body(event)
    if body is None or not todos_repo.valid_todo_id(body.get("todoId")) or not todos_repo.valid_data(body.get("data")):
        return response(400, {"error": "body must be {todoId: <uuid>, data: <encrypted todo>}"})
    todo = todos_repo.create(user_id(event), body["todoId"], body["data"])
    if todo is None:
        return response(409, {"error": "a todo with this id already exists"})
    return response(201, todo)
