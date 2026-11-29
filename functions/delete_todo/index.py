import todos_repo
from http_utils import response, user_id


def handler(event, context):
    if not todos_repo.delete(user_id(event), event["pathParameters"]["id"]):
        return response(404, {"error": "not found"})
    return response(204)
