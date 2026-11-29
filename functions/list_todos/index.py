import todos_repo
from http_utils import response, user_id


def handler(event, context):
    return response(200, todos_repo.list_for(user_id(event)))
