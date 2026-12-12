import os
import json
import argparse
import sys
import urllib.request


def _post(webhook_url: str, payload: dict):
    if not webhook_url.startswith("https://"):
        raise ValueError("Webhook URL must use https://")
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=10)


def send_slack(webhook_url: str, title: str, message: str, status: str):
    color = "#2eb886" if status == "success" else "#daa038" if status == "warning" else "#a30200"
    payload = {
        "attachments": [
            {
                "color": color,
                "blocks": [
                    {"type": "header", "text": {"type": "plain_text", "text": title}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": message}},
                ],
            }
        ]
    }
    _post(webhook_url, payload)


def send_teams(webhook_url: str, title: str, message: str, status: str):
    color = "Good" if status == "success" else "Warning" if status == "warning" else "Attention"
    payload = {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": [
                        {"type": "TextBlock", "size": "Medium", "weight": "Bolder", "text": title, "color": color},
                        {"type": "TextBlock", "text": message, "wrap": True},
                    ],
                },
            }
        ],
    }
    _post(webhook_url, payload)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", required=True)
    parser.add_argument("--message", required=True)
    parser.add_argument("--status", default="success", choices=["success", "warning", "failure"])
    args = parser.parse_args()

    slack_url = os.environ.get("SLACK_WEBHOOK_URL")
    teams_url = os.environ.get("TEAMS_WEBHOOK_URL")

    # A notification failure must never fail (or mask the result of) a migration job.
    if slack_url:
        try:
            send_slack(slack_url, args.title, args.message, args.status)
            print("[OK] Slack notification sent.")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] Slack notification failed: {type(exc).__name__}", file=sys.stderr)
    if teams_url:
        try:
            send_teams(teams_url, args.title, args.message, args.status)
            print("[OK] Microsoft Teams notification sent.")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] Teams notification failed: {type(exc).__name__}", file=sys.stderr)
    if not slack_url and not teams_url:
        print("[INFO] No webhook URLs configured; skipping notification.")


if __name__ == "__main__":
    main()
