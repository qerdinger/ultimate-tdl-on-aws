import todos_repo
import vault_repo
from http_utils import parse_body, response, user_id


def handler(event, context):
    method = event["requestContext"]["http"]["method"]
    uid = user_id(event)

    if method == "GET":
        vault = vault_repo.get(uid)
        if vault is None:
            return response(404, {"error": "no vault yet: set a passphrase first"})
        return response(200, vault)

    if method == "PUT":
        body = parse_body(event)
        record = vault_repo.clean(body) if body is not None else None
        if record is None:
            return response(400, {"error": "body must be {salt, iv, wrappedKey (base64), iterations}"})
        if not vault_repo.create(uid, record):
            return response(409, {"error": "a vault already exists for this user"})
        return response(201, record)

    # DELETE: reset after a forgotten passphrase. Without the old data key the
    # existing todos can never be decrypted again, so they're deleted first.
    todos_repo.delete_all(uid)
    vault_repo.delete(uid)
    return response(204)
