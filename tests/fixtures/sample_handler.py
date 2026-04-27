import json
import os


def handler(event, context):
    return {
        "statusCode": 200,
        "body": json.dumps({"message": "ok", "env": os.environ.get("ENV", "default")}),
    }
