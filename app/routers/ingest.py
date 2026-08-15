from __future__ import annotations

import os
import uuid
import re
import urllib.request
import json
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request
from pydantic import BaseModel

router = APIRouter(prefix="/ingest", tags=["ingest"])


def clean_email_body(text: str) -> str:
    """Strip common email signatures and boilerplate disclaimers."""
    parts = re.split(
        r'(\n--\s*\n|\nBest regards|\nThanks & regards|\nSincerely|\nSent from my iPhone|\nConfidentiality Notice:)',
        text,
        flags=re.IGNORECASE
    )
    cleaned = parts[0].strip()
    return cleaned if cleaned else text.strip()


def send_slack_notification(webhook_url: str, text: str, blocks: list | None = None) -> bool:
    """Dispatches a notification into the configured Slack channel."""
    if not webhook_url:
        return False
    try:
        payload = {"text": text}
        if blocks:
            payload["blocks"] = blocks
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"[Slack Notification Error] Failed to post to Slack: {e}")
        return False


def scrape_with_firecrawl(target_url: str) -> dict:
    """Live Firecrawl Scraper Client using FIRECRAWL_API_KEY."""
    api_key = os.getenv("FIRECRAWL_API_KEY", "fc-b83ce16106b44e6f82d375c364bb9efd")
    endpoint = "https://api.firecrawl.dev/v1/scrape"
    payload = json.dumps({"url": target_url, "formats": ["markdown"]}).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "FeedbackFlow/1.0"
        },
        method="POST"
    )

    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        data = res.get("data", {})
        return {
            "markdown": data.get("markdown", ""),
            "title": data.get("metadata", {}).get("title", target_url),
        }


class CrawlRequest(BaseModel):
    url: str


class SlackNotificationPayload(BaseModel):
    webhook_url: str | None = None
    item_id: str
    stage: str
    account_name: str | None = None
    raw_text: str


@router.post("/crawl")
async def crawl_url(payload: CrawlRequest) -> dict:
    """Scrapes any live public web URL using Firecrawl API."""
    try:
        res = scrape_with_firecrawl(payload.url)
        markdown = res.get("markdown", "")
        return {
            "id": f"fb-crawl-{uuid.uuid4().hex[:6]}",
            "source_type": "web_crawl",
            "source_id": payload.url,
            "title": res.get("title", payload.url),
            "raw_text": markdown[:9950],
            "triage_status": "completed",
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Firecrawl scrape failed: {str(e)}")


@router.post("/email")
async def ingest_inbound_email(request: Request) -> dict:
    """Live Inbound Email Webhook. Supports SendGrid, Postmark, and Cloudflare Email Routing."""
    from_email = ""
    subject = ""
    body_text = ""
    sender_name = ""
    msg_id = ""

    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        data = await request.json()
        from_email = data.get("from_email") or data.get("from") or ""
        subject = data.get("subject") or "Customer Email Feedback"
        body_text = data.get("body_text") or data.get("text") or data.get("content") or ""
        sender_name = data.get("sender_name") or ""
        msg_id = data.get("message_id") or ""
    else:
        form_data = await request.form()
        from_email = str(form_data.get("from") or form_data.get("sender") or form_data.get("from_email") or "")
        subject = str(form_data.get("subject") or "Customer Email Feedback")
        body_text = str(form_data.get("text") or form_data.get("body-plain") or form_data.get("body_text") or "")
        sender_name = str(form_data.get("from_name") or "")
        msg_id = str(form_data.get("message-id") or form_data.get("message_id") or "")

    cleaned_body = clean_email_body(body_text)
    combined = f"Subject: {subject.strip()}\n\n{cleaned_body}"[:9950]

    domain = from_email.split("@")[-1] if "@" in from_email else "Customer"

    return {
        "id": f"fb-eml-{uuid.uuid4().hex[:6]}",
        "raw_text": combined,
        "source_type": "email",
        "source_id": msg_id or f"EML-{uuid.uuid4().hex[:6].upper()}",
        "from_email": from_email,
        "account_name": domain.split(".")[0].capitalize(),
        "triage_status": "processing",
        "current_stage": "new",
    }


@router.post("/slack")
async def ingest_slack_command_or_event(request: Request) -> dict:
    """Live Slack Ingestion Webhook.
    Handles Slack Slash Commands (/feedback), Slack Events API, and URL verification.
    """
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        data = await request.json()
        # Handle Slack URL verification challenge during App setup
        if data.get("type") == "url_verification":
            return {"challenge": data.get("challenge")}

        event = data.get("event", {})
        # Ignore bot messages to prevent feedback loops
        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return {"ok": True}

        text = event.get("text", "")
        user = event.get("user", "Slack User")
        channel = event.get("channel", "customer-feedback")
    else:
        # Slack Slash Command format (/feedback <text>)
        form = await request.form()
        text = str(form.get("text") or "")
        user = str(form.get("user_name") or form.get("user_id") or "Slack User")
        channel = str(form.get("channel_name") or "customer-feedback")

    if not text.strip():
        return {
            "response_type": "ephemeral",
            "text": "⚠️ Please provide feedback text: `/feedback [Customer Name] Requirement or issue details`"
        }

    # Derive classification
    t_lower = text.lower()
    is_bug = "bug" in t_lower or "error" in t_lower or "drop" in t_lower or "fail" in t_lower
    classification = "bug" if is_bug else "feature_request"
    team = "Engineering" if is_bug else "Product"

    item_id = f"fb-slack-{uuid.uuid4().hex[:6]}"

    # Return Block Kit acknowledgment to Slack
    return {
        "response_type": "in_channel",
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "🚀 Feedback Ingested into FeedbackFlow"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Reported by @{user} in `#{channel}`:*\n>{text}"
                }
            },
            {
                "type": "section",
                "fields": [
                    {
                        "type": "mrkdwn",
                        "text": f"*Classification:*\n`{classification.upper()}`"
                    },
                    {
                        "type": "mrkdwn",
                        "text": f"*Owning Team:*\n`{team} Team`"
                    },
                    {
                        "type": "mrkdwn",
                        "text": f"*Initial Stage:*\n`New (Triaged)`"
                    },
                    {
                        "type": "mrkdwn",
                        "text": f"*Tracking ID:*\n`{item_id}`"
                    }
                ]
            },
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": "⚡ AI Auto-Triage active • Status changes will broadcast back to this channel"
                    }
                ]
            }
        ]
    }


@router.post("/slack/notify")
async def notify_slack_stage_change(payload: SlackNotificationPayload) -> dict:
    """Broadcasts a lifecycle stage change into a configured Slack channel webhook."""
    webhook_url = payload.webhook_url or os.getenv("SLACK_WEBHOOK_URL")
    if not webhook_url:
        return {"status": "skipped", "message": "No SLACK_WEBHOOK_URL configured."}

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"🔔 *Lifecycle Stage Update on Feedback `{payload.item_id}`*\n*Customer:* {payload.account_name or 'Account'}\n*New Stage:* `{payload.stage.upper()}`\n\n> {payload.raw_text}"
            }
        }
    ]

    success = send_slack_notification(webhook_url, f"Lifecycle update on {payload.item_id}: {payload.stage}", blocks)
    return {"status": "delivered" if success else "failed"}
