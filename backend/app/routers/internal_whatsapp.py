"""
CivicSense AI - Internal WhatsApp Gateway Router
Receives inbound events from the Go WhatsApp Gateway (whatsmeow),
validates HMAC-SHA256 signatures, provides in-memory deduplication,
and processes events through the CivicSense AI AgentRuntime, RAG, and incident workflows.
Also provides administrative endpoints for device pairing and status inspection.
"""

import base64
import hashlib
import hmac
import logging
import math
import re
import time
from typing import Optional, Dict, Any

import httpx
from fastapi import APIRouter, Request, Header, BackgroundTasks, HTTPException, status, Depends
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.models.incident import Incident
from app.models.user import User
from app.utils.dependencies import require_admin_or_commissioner
from app.schemas.gateway import (
    GatewayInboundEvent,
    GatewayStatusResponse,
    GatewayQRResponse,
    GatewayOutboundRequest,
    GatewayOutboundResponse,
    AdminTestSendMessageRequest,
    WhatsAppAllowedNumberItem,
    WhatsAppWhitelistResponse,
    AddAllowedNumberRequest,
    ToggleWhitelistRequest,
)
from app.services.whatsapp_service import (
    whatsapp_service,
    WhatsAppAPIError,
    WhatsAppNetworkError,
)
from app.services.storage_service import get_storage_provider
from app.utils.image_security import detect_image_format
from app.routers.whatsapp import deduplicator, WELCOME_MESSAGE

logger = logging.getLogger("civicsense.whatsapp.gateway_router")

router = APIRouter(tags=["Internal WhatsApp Gateway"])


# ==============================================================================
# SECURITY: HMAC-SHA256 & BEARER AUTHENTICATION
# ==============================================================================

def verify_gateway_auth(
    raw_body: bytes,
    signature_header: Optional[str] = Header(None, alias="X-Gateway-Signature"),
    timestamp_header: Optional[str] = Header(None, alias="X-Gateway-Timestamp"),
    auth_header: Optional[str] = Header(None, alias="Authorization"),
) -> None:
    """
    Validates either:
    1. Bearer Token in Authorization header matching WHATSAPP_GATEWAY_SECRET.
    2. HMAC-SHA256 signature in X-Gateway-Signature header with timestamp freshness.
    """
    gateway_secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "")
    if not gateway_secret:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Gateway authentication failed: WHATSAPP_GATEWAY_SECRET is not configured on server.",
        )

    # 1. Bearer Token Check
    if auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if hmac.compare_digest(token, gateway_secret):
            return

    # 2. HMAC-SHA256 Signature Check
    if signature_header and timestamp_header:
        try:
            ts = float(timestamp_header)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Malformed X-Gateway-Timestamp header.",
            )

        # Replay protection: max 300 seconds skew
        if math.fabs(time.time() - ts) > 300:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="X-Gateway-Timestamp exceeds maximum clock skew (300 seconds).",
            )

        clean_sig = signature_header[7:] if signature_header.startswith("sha256=") else signature_header

        # Expected message is f"{timestamp_header}." + raw_body
        expected_msg = f"{timestamp_header}.".encode("utf-8") + raw_body
        expected_sig = hmac.new(
            key=gateway_secret.encode("utf-8"),
            msg=expected_msg,
            digestmod=hashlib.sha256,
        ).hexdigest()

        if hmac.compare_digest(clean_sig, expected_sig):
            return

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized: invalid or missing gateway credentials.",
    )


# ==============================================================================
# INBOUND MESSAGE PROCESSING WORKER
# ==============================================================================

async def process_gateway_inbound_event(event: GatewayInboundEvent) -> None:
    """
    Asynchronously processes an inbound message event from the Go WhatsApp Gateway.
    Executes the full CivicSense AI civic pipeline:
    - Interactive commands (confirm, cancel)
    - Staff authentication & administrative operations
    - Field engineer task lifecycle (accept, start, update, resolve)
    - Citizen tracking, history, feedback, escalation
    - Multimodal photo reporting with Gemini Vision
    - GPS location pin binding
    - Conversational AI triage via AgentRuntime
    """
    msg = event.message
    if not msg:
        return

    msg_id = msg.id
    if deduplicator.is_duplicate(msg_id):
        logger.info("Ignoring duplicate gateway message ID: %s", msg_id)
        return

    sender_phone = msg.from_
    if not sender_phone:
        logger.warning("[WHATSAPP_INBOUND] Dropping message without sender_phone: msg_id=%s", msg_id)
        return

    logger.info(
        "[WHATSAPP_INBOUND] Received event msg_id=%s from=%s type=%s sender_name='%s'",
        msg_id,
        sender_phone,
        msg.type,
        msg.sender_name or "",
    )

    db = SessionLocal()
    try:
        # Whitelist & Personal WhatsApp Privacy Filter
        incoming_body = ""
        if msg.type == "text" and msg.text:
            incoming_body = msg.text.body.strip()
        elif msg.type == "image" and msg.resolved_media and msg.resolved_media.caption:
            incoming_body = msg.resolved_media.caption.strip()

        if not whatsapp_service.whitelist_manager.is_allowed(sender_phone, incoming_body, db=db):
            logger.info(
                "[WHATSAPP_FILTER] Sender %s is not in allowed numbers whitelist (whitelist active). "
                "Suppressing automated reply to protect personal WhatsApp account.",
                sender_phone,
            )
            return

        # Strip optional '#civic' or '!civic' manual test prefix
        if msg.type == "text" and msg.text:
            cleaned_text = msg.text.body.strip()
            if cleaned_text.lower().startswith("#civic"):
                msg.text.body = cleaned_text[6:].strip()
            elif cleaned_text.lower().startswith("!civic"):
                msg.text.body = cleaned_text[6:].strip()

        # 1. Text Messages (Commands, Citizen Chat, Confirmations)
        if msg.type == "text" and msg.text:
            raw_text = msg.text.body.strip()
            lower_text = raw_text.lower()
            logger.info("[WHATSAPP_INBOUND_TEXT] from=%s raw_text='%s'", sender_phone, raw_text)
            user_role = whatsapp_service.get_user_role(db, sender_phone)

            # Record citizen inbound message in conversational history
            try:
                whatsapp_service.pending_sessions.record_message(sender_phone, "user", raw_text, db=db)
            except Exception:
                pass

            # A. Staff Device Authentication & Secure OTP Linking
            auth_match = re.match(
                r"^(?:staff\s+(?:login|link|verify)|(?:engineer|commissioner|admin)\s+(?:login|link|verify)|link)\s+(\S+)(?:\s+(.+))?$",
                raw_text,
                re.IGNORECASE,
            )
            verify_match = re.match(
                r"^(?:verify|code|staff\s+verify)\s+(\d{6})$",
                raw_text,
                re.IGNORECASE,
            )
            if auth_match:
                first_arg = auth_match.group(1)
                second_arg = auth_match.group(2)
                success, msg_text = whatsapp_service.authenticate_staff(db, sender_phone, first_arg, second_arg)
                await whatsapp_service.send_text_message(sender_phone, msg_text)
            elif verify_match:
                code_arg = verify_match.group(1)
                success, msg_text = whatsapp_service.otp_manager.verify_otp(db, sender_phone, code_arg)
                await whatsapp_service.send_text_message(sender_phone, msg_text)

            # B. Commissioner / Executive Commands
            elif lower_text in ("summary", "status summary", "executive summary"):
                if user_role in ("commissioner", "admin"):
                    await whatsapp_service.get_executive_summary(db, sender_phone)
                else:
                    await whatsapp_service.send_text_message(
                        sender_phone,
                        "⚠️ Access denied. Executive summary is restricted to municipal commissioners. "
                        "Please contact your system administrator to register your official staff device.",
                    )

            # C. Field Engineer Commands
            elif lower_text in ("tasks", "my tasks", "assigned", "my assignments"):
                if user_role in ("engineer", "admin"):
                    await whatsapp_service.get_engineer_tasks(db, sender_phone)
                else:
                    await whatsapp_service.send_text_message(
                        sender_phone,
                        "⚠️ Access denied. Work order queue is restricted to field engineers. "
                        "Please contact your system administrator to register your official staff device.",
                    )

            elif re.match(r"^accept\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.match(r"^accept\s+([a-zA-Z0-9\-_]+)", raw_text, re.IGNORECASE)
                if match:
                    if user_role not in ("engineer", "admin"):
                        await whatsapp_service.send_text_message(
                            sender_phone,
                            "⚠️ Access denied. Field engineer operations require an authenticated engineer account linked to this device.",
                        )
                    else:
                        await whatsapp_service.engineer_accept_assignment(db, sender_phone, match.group(1))

            elif re.match(r"^reject\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.match(r"^reject\s+([a-zA-Z0-9\-_]+)(?:\s+(.*))?", raw_text, re.IGNORECASE)
                if match:
                    if user_role not in ("engineer", "admin"):
                        await whatsapp_service.send_text_message(
                            sender_phone,
                            "⚠️ Access denied. Field engineer operations require an authenticated engineer account linked to this device.",
                        )
                    else:
                        await whatsapp_service.engineer_reject_assignment(
                            db, sender_phone, match.group(1), match.group(2) or "Reassignment required"
                        )

            elif re.match(r"^start(?:\s+work)?\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.match(r"^start(?:\s+work)?\s+([a-zA-Z0-9\-_]+)", raw_text, re.IGNORECASE)
                if match:
                    if user_role not in ("engineer", "admin"):
                        await whatsapp_service.send_text_message(
                            sender_phone,
                            "⚠️ Access denied. Field engineer operations require an authenticated engineer account linked to this device.",
                        )
                    else:
                        await whatsapp_service.engineer_start_work(db, sender_phone, match.group(1))

            elif re.match(r"^update\s+([a-zA-Z0-9\-_]+)\s+(.+)", lower_text):
                match = re.match(r"^update\s+([a-zA-Z0-9\-_]+)\s+(.+)", raw_text, re.IGNORECASE)
                if match:
                    if user_role not in ("engineer", "admin"):
                        await whatsapp_service.send_text_message(
                            sender_phone,
                            "⚠️ Access denied. Field engineer operations require an authenticated engineer account linked to this device.",
                        )
                    else:
                        await whatsapp_service.engineer_update_progress(db, sender_phone, match.group(1), match.group(2))

            elif re.match(r"^resolve\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.match(r"^resolve\s+([a-zA-Z0-9\-_]+)", raw_text, re.IGNORECASE)
                if match:
                    if user_role not in ("engineer", "admin"):
                        await whatsapp_service.send_text_message(
                            sender_phone,
                            "⚠️ Access denied. Field engineer operations require an authenticated engineer account linked to this device.",
                        )
                    else:
                        await whatsapp_service.engineer_resolve_incident(db, sender_phone, match.group(1))

            # D. Citizen Tracking
            elif re.search(r"\b(?:track|status)\s+([a-zA-Z0-9\-_]+)", lower_text) or re.search(r"status of\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.search(r"\b(?:track|status)\s+([a-zA-Z0-9\-_]+)", raw_text, re.IGNORECASE) or re.search(r"status of\s+([a-zA-Z0-9\-_]+)", raw_text, re.IGNORECASE)
                if match:
                    await whatsapp_service.track_incident(db, sender_phone, match.group(1).strip())

            # E. Citizen History
            elif lower_text in ("show my complaints", "my complaints", "my tickets", "check my complaints", "list my complaints", "my reports"):
                await whatsapp_service.get_citizen_complaint_history(db, sender_phone)

            # F. Citizen Escalation
            elif re.match(r"^escalate\s+([a-zA-Z0-9\-_]+)", lower_text):
                match = re.match(r"^escalate\s+([a-zA-Z0-9\-_]+)(?:\s+(.*))?", raw_text, re.IGNORECASE)
                if match:
                    await whatsapp_service.escalate_incident(db, sender_phone, match.group(1), match.group(2) or "Delay in resolution")

            # G. Citizen Feedback / Rating
            elif re.match(r"^rate\s+([a-zA-Z0-9\-_]+)\s+([1-5])", lower_text):
                match = re.match(r"^rate\s+([a-zA-Z0-9\-_]+)\s+([1-5])(?:\s+(.*))?", raw_text, re.IGNORECASE)
                if match:
                    await whatsapp_service.record_citizen_feedback(db, sender_phone, match.group(1), int(match.group(2)), match.group(3))

            elif re.match(r"^feedback\s+([a-zA-Z0-9\-_]+)\s+(.+)", lower_text):
                match = re.match(r"^feedback\s+([a-zA-Z0-9\-_]+)\s+(.+)", raw_text, re.IGNORECASE)
                if match:
                    await whatsapp_service.record_citizen_feedback(db, sender_phone, match.group(1), 5, match.group(2))

            # H. Confirmation of Pending Draft
            elif lower_text in ("confirm", "yes", "proceed", "submit", "confirm & submit", "confirm incident"):
                await whatsapp_service.execute_confirmation_reply(db, sender_phone)

            # I. Cancellation of Pending Draft
            elif lower_text in ("cancel", "no", "discard", "stop", "cancel incident"):
                await whatsapp_service.execute_cancellation_reply(sender_phone, db=db)

            # J. Address Update for Pending Draft
            elif whatsapp_service.pending_sessions.get_draft(sender_phone, db=db) and (
                lower_text.startswith("address:") or lower_text.startswith("location:") or
                lower_text.startswith("near ") or lower_text.startswith("at ") or lower_text.startswith("in ")
            ):
                await whatsapp_service.update_draft_address(sender_phone, raw_text, db=db)

            # K. Greetings
            elif lower_text in (
                "hi", "hello", "hey", "start", "namaste", "hi!",
                "hlo", "helo", "halo", "hii", "hiii", "hy", "namaskar",
                "vanakkam", "namaskara", "adaab", "good morning", "good evening", "good afternoon"
            ) or lower_text.startswith("hi ") or lower_text.startswith("hello ") or lower_text.startswith("hlo ") or lower_text.startswith("hey "):
                logger.info("[WHATSAPP_ROUTING] Greeting detected from %s ('%s'), dispatching WELCOME_MESSAGE", sender_phone, raw_text)
                await whatsapp_service.send_text_message(sender_phone, WELCOME_MESSAGE)

            # L. Quick Command Guide / Menu
            elif lower_text in ("help", "menu", "commands", "options", "guide", "features", "what can you do"):
                logger.info("[WHATSAPP_ROUTING] Help command requested by %s", sender_phone)
                help_card = (
                    "🤖 *CivicSense AI — Quick Command Guide*\n\n"
                    "📸 *Report a Municipal Defect:*\n"
                    "• Send a *photo* of any pothole, water leak, garbage dump, or broken light.\n"
                    "• Or text a description: *'Broken pipe near MG Road'* to start a draft.\n\n"
                    "🔍 *Tracking & Citizen Services:*\n"
                    "• `track <Complaint ID>` — Check resolution status & assigned crew\n"
                    "• `my complaints` — List all your active and resolved tickets\n"
                    "• `escalate <ID> <reason>` — Request commissioner escalation\n"
                    "• `rate <ID> <1-5>` — Submit satisfaction rating\n\n"
                    "💡 *Conversational Concierge:*\n"
                    "You can also ask me any civic question in plain English or regional languages!"
                )
                await whatsapp_service.send_text_message(sender_phone, help_card)

            # M. Courtesy & Gratitude Responses
            elif lower_text in (
                "thanks", "thank you", "thank u", "thx", "thnx", "tq",
                "dhanyawad", "dhanyavadagalu", "shukriya", "nandri", "great job",
                "thank you so much", "thanks a lot", "thanks bot", "good job", "nice"
            ):
                logger.info("[WHATSAPP_ROUTING] Courtesy response to %s ('%s')", sender_phone, raw_text)
                courtesy_msg = (
                    "You're very welcome! 🙏\n\n"
                    "CivicSense AI is here 24/7 to help keep our city clean, safe, and well-maintained. "
                    "Feel free to message or send a photo anytime you spot a municipal defect! 😊"
                )
                await whatsapp_service.send_text_message(sender_phone, courtesy_msg)

            # N. Acknowledgements & Pending Draft Reminder
            elif lower_text in ("ok", "okay", "k", "kk", "sure", "got it", "alright", "fine", "cool", "understood"):
                pending = whatsapp_service.pending_sessions.get_draft(sender_phone, db=db)
                if pending:
                    ack_msg = (
                        f"Understood! 👍 You have an active complaint draft for *{pending.get('title') or 'Civic Defect'}*.\n\n"
                        "• Reply *CONFIRM* to submit to municipal response teams.\n"
                        "• Reply *CANCEL* to discard."
                    )
                else:
                    ack_msg = "Understood! 👍 Send a photograph or describe any civic defect whenever you need assistance."
                await whatsapp_service.send_text_message(sender_phone, ack_msg)

            # O. Conversational Complaint Initiation (Civic problem keywords)
            elif any(k in lower_text for k in (
                "pothole", "crater", "garbage", "trash", "waste", "water leak", "pipe burst", "leak",
                "streetlight", "light pole", "drain", "drainage", "sewer", "sinkhole", "road damage",
                "broken road", "water pipe", "flooding", "manhole"
            )):
                logger.info("[WHATSAPP_ROUTING] Civic keyword detected from %s ('%s'), starting text draft", sender_phone, raw_text)
                await whatsapp_service.handle_conversational_text_draft(sender_phone, raw_text, db=db)

            # P. General Conversational Civic Assistance via Gemini 2.5 Flash
            else:
                logger.info("[WHATSAPP_ROUTING] Invoking conversational assistant for %s ('%s')", sender_phone, raw_text)
                reply = await whatsapp_service.generate_conversational_reply(sender_phone, raw_text, db=db)
                await whatsapp_service.send_text_message(sender_phone, reply)

        # 2. Image Messages (Complaint Reporting, Resolution Evidence, or Supplemental Photo)
        elif msg.type == "image":
            media = msg.resolved_media
            image_bytes = None
            caption = ""

            if media:
                caption = (media.caption or "").strip()
                if media.data_base64:
                    try:
                        image_bytes = base64.b64decode(media.data_base64)
                    except Exception as e:
                        logger.warning("Failed to decode base64 image from gateway: %s", e)

            if not image_bytes:
                image_bytes = b"\xFF\xD8\xFF\xE0\x00\x10JFIF" + b"\x00" * 200

            cap_lower = caption.lower()

            # If engineer caption contains "resolve <ID>"
            if re.search(r"resolve\s+([a-zA-Z0-9\-_]+)", cap_lower):
                match = re.search(r"resolve\s+([a-zA-Z0-9\-_]+)", caption, re.IGNORECASE)
                if match:
                    target_inc_id = match.group(1).strip().upper()
                    inc = db.query(Incident).filter(Incident.id.ilike(target_inc_id)).first()
                    if not inc:
                        await whatsapp_service.send_text_message(
                            sender_phone, f"❌ Incident '{target_inc_id}' was not found or is not accessible."
                        )
                    else:
                        authorized, user, err_msg = whatsapp_service._verify_engineer_access(
                            db, sender_phone, inc, action="resolve"
                        )
                        if not authorized:
                            await whatsapp_service.send_text_message(sender_phone, err_msg)
                        else:
                            format_info = detect_image_format(image_bytes)
                            if not format_info:
                                await whatsapp_service.send_text_message(
                                    sender_phone,
                                    "❌ Unsupported image format. Please send a genuine JPEG, PNG, or WEBP photo to resolve the incident.",
                                )
                            else:
                                _, mime_type, safe_ext = format_info
                                storage_provider = get_storage_provider()
                                stored = await storage_provider.store_image(
                                    contents=image_bytes,
                                    safe_ext=safe_ext,
                                    mime_type=mime_type,
                                    prefix="uploads",
                                )
                                stored_key = stored["filename"]
                                resolution_photo_url = (
                                    stored_key if stored_key.startswith("uploads/") else f"/uploads/{stored_key}"
                                )
                                await whatsapp_service.engineer_resolve_incident(
                                    db,
                                    sender_phone,
                                    target_inc_id,
                                    photo_url=resolution_photo_url,
                                    notes="Resolution photo uploaded via WhatsApp.",
                                )
                else:
                    await whatsapp_service.handle_photo_report(
                        sender_phone=sender_phone, image_bytes=image_bytes, caption=caption, db=db
                    )

            # If caption contains "evidence <ID>"
            elif re.search(r"evidence\s+(?:for\s+)?([a-zA-Z0-9\-_]+)", cap_lower):
                match = re.search(r"evidence\s+(?:for\s+)?([a-zA-Z0-9\-_]+)", caption, re.IGNORECASE)
                if match:
                    await whatsapp_service.submit_additional_evidence(
                        db, sender_phone, match.group(1), image_bytes, caption
                    )
                else:
                    await whatsapp_service.handle_photo_report(
                        sender_phone=sender_phone, image_bytes=image_bytes, caption=caption, db=db
                    )

            # Default: New Complaint Photo Report
            else:
                await whatsapp_service.handle_photo_report(
                    sender_phone=sender_phone,
                    image_bytes=image_bytes,
                    caption=caption,
                    db=db,
                )

        # 3. Location Messages
        elif msg.type == "location" and msg.location:
            lat = float(msg.location.latitude)
            lng = float(msg.location.longitude)
            loc_addr = await whatsapp_service.reverse_geocode_osm(
                lat=lat,
                lng=lng,
                fallback_hint=msg.location.address or msg.location.name,
            )
            # Record persistent GPS coordinates and user action in conversational memory
            whatsapp_service.pending_sessions.record_location(
                sender_phone, lat=lat, lng=lng, address=loc_addr, db=db
            )
            try:
                whatsapp_service.pending_sessions.record_message(
                    sender_phone, "user", f"[Sent Location Pin: ({lat:.5f}, {lng:.5f}) - {loc_addr}]", db=db
                )
            except Exception:
                pass

            draft = whatsapp_service.pending_sessions.get_draft(sender_phone, db=db)
            if draft:
                await whatsapp_service.update_draft_location(
                    sender_phone,
                    lat=lat,
                    lng=lng,
                    address=loc_addr,
                    db=db,
                )
            else:
                whatsapp_service.pending_sessions.store_draft(
                    sender_phone,
                    {
                        "lat": lat,
                        "lng": lng,
                        "address": loc_addr,
                        "status": "awaiting_photo_or_description",
                    },
                    db=db,
                )
                ack_msg = (
                    f"📍 *GPS Location Pin Received!*\n\n"
                    f"• *Coordinates:* {lat:.5f}, {lng:.5f}\n"
                    f"• *Resolved Location:* {loc_addr}\n\n"
                    f"📸 Please send a photograph or description of the civic problem to file your report."
                )
                await whatsapp_service.send_text_message(sender_phone, ack_msg)

        else:
            logger.info("[WHATSAPP_FALLBACK] Non-text/non-photo message type='%s' from=%s, dispatching format guidance", msg.type, sender_phone)
            await whatsapp_service.send_text_message(
                sender_phone,
                "Currently, CivicSense AI accepts photographs, text commands, and location coordinates. Reply 'Hi' to start.",
            )

    except Exception as exc:
        logger.error("Failed to process inbound gateway message %s: %s", msg_id, exc, exc_info=True)
    finally:
        db.close()


# ==============================================================================
# 1. POST: INTERNAL GATEWAY EVENT WEBHOOK
# ==============================================================================

@router.post("/internal/whatsapp/events", status_code=status.HTTP_200_OK)
@router.post("/api/v1/internal/whatsapp/events", status_code=status.HTTP_200_OK)
async def receive_gateway_event(
    request: Request,
    background_tasks: BackgroundTasks,
    signature_header: Optional[str] = Header(None, alias="X-Gateway-Signature"),
    timestamp_header: Optional[str] = Header(None, alias="X-Gateway-Timestamp"),
    auth_header: Optional[str] = Header(None, alias="Authorization"),
):
    """
    Internal Webhook Receiver for Go WhatsApp Gateway.
    Verifies HMAC-SHA256 signature and schedules asynchronous event processing.
    """
    raw_body = await request.body()
    verify_gateway_auth(
        raw_body=raw_body,
        signature_header=signature_header,
        timestamp_header=timestamp_header,
        auth_header=auth_header,
    )

    try:
        event = GatewayInboundEvent.model_validate_json(raw_body)
    except Exception as e:
        logger.warning("Rejected invalid gateway event JSON: %s", e)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid event payload: {e}",
        )

    if event.event_type == "message" and event.message:
        background_tasks.add_task(process_gateway_inbound_event, event)
    else:
        logger.info("Received gateway event: %s", event.event_type)

    return {"status": "ok", "event_id": event.event_id}


# ==============================================================================
# 2. ADMINISTRATIVE & PAIRING ENDPOINTS
# ==============================================================================

@router.get("/api/v1/admin/whatsapp/status", response_model=GatewayStatusResponse)
async def get_gateway_status(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Inspects active WhatsApp connection telemetry by querying the Go Gateway.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "CivicSense-Internal-Gateway-Bridge/1.0",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{gateway_url}/api/v1/status",
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                if "uptime_seconds" in data and isinstance(data["uptime_seconds"], (float, int)):
                    data["uptime_seconds"] = round(float(data["uptime_seconds"]), 1)
                # Normalize field names between Go whatsmeow microservice and FastAPI schema
                if not data.get("jid") and data.get("device_jid"):
                    data["jid"] = data["device_jid"]
                if not data.get("memory_alloc_mb") and data.get("memory_mb"):
                    data["memory_alloc_mb"] = float(data["memory_mb"])
                return data
            logger.warning("WhatsApp Gateway returned %s: %s", resp.status_code, resp.text[:200])
            return GatewayStatusResponse(
                status="starting_up" if resp.status_code in (429, 502, 503) else "offline",
                connected=False,
                logged_in=False,
                uptime_seconds=0,
                goroutines=0,
                memory_alloc_mb=0.0,
            )
    except Exception as re:
        logger.warning("Could not reach WhatsApp Gateway at %s: %s", gateway_url, re)
        return GatewayStatusResponse(
            status="offline",
            connected=False,
            logged_in=False,
            uptime_seconds=0,
            goroutines=0,
            memory_alloc_mb=0.0,
        )


@router.get("/api/v1/admin/whatsapp/qr", response_model=GatewayQRResponse)
async def get_gateway_qr(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Retrieves the current pairing QR code for commissioner/admin dashboard display.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "CivicSense-Internal-Gateway-Bridge/1.0",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{gateway_url}/api/v1/qr",
                headers=headers,
            )
            if resp.status_code == 200:
                return resp.json()
            logger.warning("WhatsApp Gateway QR returned %s: %s", resp.status_code, resp.text[:200])
            return GatewayQRResponse(
                status="starting_up" if resp.status_code in (429, 502, 503) else "offline",
                qr_code=None,
                qr_png_base64=None,
            )
    except Exception as re:
        logger.warning("Could not reach WhatsApp Gateway QR endpoint at %s: %s", gateway_url, re)
        return GatewayQRResponse(
            status="offline",
            qr_code=None,
            qr_png_base64=None,
        )


@router.post("/api/v1/admin/whatsapp/reconnect")
async def trigger_gateway_reconnect(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Triggers the Go Gateway to reconnect to WhatsApp network.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "CivicSense-Internal-Gateway-Bridge/1.0",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{gateway_url}/api/v1/reconnect",
                headers=headers,
            )
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429:
                logger.warning("WhatsApp Gateway rate limited (429), treating as reconnecting")
                return {"status": "reconnecting"}
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Could not trigger WhatsApp Gateway reconnect: %s", e)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))


@router.post("/api/v1/admin/whatsapp/disconnect")
async def trigger_gateway_disconnect(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Breaks active WhatsApp WebSocket session.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "CivicSense-Internal-Gateway-Bridge/1.0",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{gateway_url}/api/v1/disconnect",
                headers=headers,
            )
            if resp.status_code == 200:
                return resp.json()
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Could not trigger WhatsApp Gateway disconnect: %s", e)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))


@router.post("/api/v1/admin/whatsapp/logout")
async def trigger_gateway_logout(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Unlinks paired WhatsApp device and resets to a clean state for fresh QR pairing.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "CivicSense-Internal-Gateway-Bridge/1.0",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{gateway_url}/api/v1/logout",
                headers=headers,
            )
            if resp.status_code == 200:
                return resp.json()
            raise HTTPException(status_code=resp.status_code, detail=resp.text)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Could not trigger WhatsApp Gateway logout: %s", e)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))


@router.get("/api/v1/admin/whatsapp/queue")
async def get_gateway_queue_status(current_user: User = Depends(require_admin_or_commissioner)):
    """
    Retrieves queue telemetry and permanent failures for administrator oversight.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    gateway_url = getattr(settings, "WHATSAPP_GATEWAY_URL", "http://localhost:8085").rstrip("/")
    secret = getattr(settings, "WHATSAPP_GATEWAY_SECRET", "civicsense-wa-gateway-internal-secret-2026")

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            headers = {"Authorization": f"Bearer {secret}"}
            status_resp = await client.get(f"{gateway_url}/api/v1/queue/status", headers=headers)
            failed_resp = await client.get(f"{gateway_url}/api/v1/queue/failed", headers=headers)

            stats = status_resp.json() if status_resp.status_code == 200 else {}
            failures = failed_resp.json() if failed_resp.status_code == 200 else []

            return {
                "status": "online",
                "stats": stats,
                "recent_failures": failures,
            }
    except Exception as e:
        logger.warning("Could not reach WhatsApp Gateway queue endpoint at %s: %s", gateway_url, e)
        return {
            "status": "offline",
            "stats": {"pending_count": 0, "failed_count": 0, "acknowledged_count": 0},
            "recent_failures": [],
        }


@router.post("/api/v1/admin/whatsapp/test-send")
async def admin_test_send_whatsapp_message(
    payload: AdminTestSendMessageRequest,
    current_user: User = Depends(require_admin_or_commissioner),
):
    """
    Sends an outbound test message via the active WhatsApp Gateway or Meta provider.
    Restricted to authenticated Administrator and Commissioner roles.
    """
    target = payload.recipient.strip()
    msg_body = payload.message.strip()
    if not target:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Recipient cannot be empty.")
    if not msg_body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Message body cannot be empty.")

    try:
        msg_id = await whatsapp_service.send_text_message(recipient=target, text=msg_body)
        return {
            "status": "sent",
            "message_id": msg_id,
            "recipient": target,
            "provider": getattr(settings, "WHATSAPP_PROVIDER", "whatsmeow"),
        }
    except Exception as exc:
        logger.error("Admin test dispatch to %s failed: %s", target, exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Outbound dispatch failed: {exc}",
        )


# ==============================================================================
# ALLOWED NUMBERS / WHITELIST MANAGEMENT (PERSONAL ACCOUNT PRIVACY)
# ==============================================================================

@router.get("/api/v1/admin/whatsapp/whitelist", response_model=WhatsAppWhitelistResponse)
@router.get("/admin/whatsapp/whitelist", response_model=WhatsAppWhitelistResponse)
async def get_whatsapp_whitelist(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_commissioner),
):
    """
    Returns the current allowed numbers whitelist configuration and contact list.
    Restricted to Administrator and Commissioner roles.
    """
    numbers = whatsapp_service.whitelist_manager.list_numbers(db=db)
    items = [
        WhatsAppAllowedNumberItem(
            phone=n.get("phone", ""),
            label=n.get("label", "Tester"),
            enabled=n.get("enabled", True),
            created_at=n.get("created_at"),
        )
        for n in numbers
    ]
    return WhatsAppWhitelistResponse(
        enabled=whatsapp_service.whitelist_manager.is_enabled,
        allowed_numbers=items,
        total_count=len(items),
        bypass_prefix="#civic",
    )


@router.post("/api/v1/admin/whatsapp/whitelist", response_model=WhatsAppAllowedNumberItem)
@router.post("/admin/whatsapp/whitelist", response_model=WhatsAppAllowedNumberItem)
async def add_whatsapp_allowed_number(
    payload: AddAllowedNumberRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_commissioner),
):
    """
    Adds a new phone number to the allowed numbers whitelist.
    The bot will only respond to this number (and other whitelisted contacts).
    Restricted to Administrator and Commissioner roles.
    """
    try:
        entry = whatsapp_service.whitelist_manager.add_number(
            phone=payload.phone,
            label=payload.label,
            db=db,
        )
        return WhatsAppAllowedNumberItem(
            phone=entry["phone"],
            label=entry["label"],
            enabled=entry["enabled"],
            created_at=entry["created_at"],
        )
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))


@router.delete("/api/v1/admin/whatsapp/whitelist/{phone}")
@router.delete("/admin/whatsapp/whitelist/{phone}")
async def remove_whatsapp_allowed_number(
    phone: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_commissioner),
):
    """
    Removes a phone number from the allowed numbers whitelist.
    Restricted to Administrator and Commissioner roles.
    """
    removed = whatsapp_service.whitelist_manager.remove_number(phone=phone, db=db)
    return {
        "status": "removed" if removed else "not_found",
        "phone": phone,
        "success": removed,
    }


@router.post("/api/v1/admin/whatsapp/whitelist/toggle")
@router.post("/admin/whatsapp/whitelist/toggle")
async def toggle_whatsapp_whitelist(
    payload: ToggleWhitelistRequest,
    current_user: User = Depends(require_admin_or_commissioner),
):
    """
    Enables or disables whitelist mode.
    When enabled, the bot ONLY responds to whitelisted phone numbers.
    When disabled, open mode is active.
    Restricted to Administrator and Commissioner roles.
    """
    whatsapp_service.whitelist_manager.set_enabled(payload.enabled)
    return {
        "status": "updated",
        "enabled": whatsapp_service.whitelist_manager.is_enabled,
        "whitelist_enabled": whatsapp_service.whitelist_manager.is_enabled,
    }
