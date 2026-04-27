import requests  # third-party
import json


def handler(event, context):
    resp = requests.get("https://example.com")
    return {"statusCode": resp.status_code, "body": json.dumps({"ok": True})}
