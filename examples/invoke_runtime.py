"""Call a deployed AgentCore Runtime directly (bypassing the WebSocket API) - useful for smoke
tests after a release and for debugging.

    export FLIGHTOPS_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/flightops-AbC
    export FLIGHTOPS_TOKEN=$(./get-cognito-token.sh)   # Cognito access token for a test user
    python examples/invoke_runtime.py "What is the MEL relief for one inoperative pack on the A320neo?"
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from urllib.parse import quote

import httpx


def main(prompt: str) -> None:
    region = os.environ.get("AWS_REGION", "us-east-1")
    arn = os.environ["FLIGHTOPS_RUNTIME_ARN"]
    url = (
        f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/"
        f"{quote(arn, safe='')}/invocations?qualifier=DEFAULT"
    )
    session = os.environ.get("FLIGHTOPS_SESSION", f"smoke-{uuid.uuid4().hex}")
    headers = {
        "Authorization": f"Bearer {os.environ['FLIGHTOPS_TOKEN']}",
        "Content-Type": "application/json",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session,
    }
    with httpx.stream("POST", url, headers=headers, json={"prompt": prompt}, timeout=180) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if event["type"] == "answer_delta":
                print(event["text"], end="", flush=True)
            elif event["type"] == "done":
                print("\n", json.dumps(event, indent=2))
            else:
                print(f"[{event['type']}] {event.get('label', '')}", file=sys.stderr)
    print(f"\nsession: {session}", file=sys.stderr)


if __name__ == "__main__":
    main(" ".join(sys.argv[1:]) or "Can VT-EXA dispatch with pack 1 inoperative?")
