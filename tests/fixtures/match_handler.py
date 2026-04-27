# Requires Python 3.10+ due to match/case
import json


def handler(event, context):
    command = event.get("command", "unknown")
    match command:
        case "ping":
            return {"statusCode": 200, "body": json.dumps({"pong": True})}
        case "echo":
            return {"statusCode": 200, "body": json.dumps(event)}
        case _:
            return {"statusCode": 400, "body": json.dumps({"error": "unknown command"})}
