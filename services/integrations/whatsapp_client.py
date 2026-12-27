import requests
import logging
import re

logger = logging.getLogger(__name__)
WHATSAPP_API_URL = "https://graph.facebook.com/v19.0"

# Meta's v19 reached end-of-life in May 2026. Pin the independent
# read-only number verification to a currently supported version. Do not
# activate or modify legacy outbound routes under this read permission.
WHATSAPP_READ_API_URL = "https://graph.facebook.com/v25.0"

def verify_business_phone(phone_id, access_token, expected_phone, *, get=None):
    """Read the configured Meta phone node; never send/migrate/update."""
    from services.integrations.verified_lead_intake import phone
    if (not isinstance(phone_id,str) or not re.fullmatch(r"[0-9]{5,30}",phone_id)
            or not isinstance(access_token,str) or not access_token.strip()
            or expected_phone!="972552523454"):
        return False
    try:
        response=(get or requests.get)(WHATSAPP_READ_API_URL+"/"+phone_id,
            params={"fields":"id,display_phone_number"},headers={"Authorization":"Bearer "+access_token},
            timeout=(5,12),allow_redirects=False)
        response.raise_for_status()
        mapping=response.json()
        return mapping.get("id")==phone_id and phone(mapping.get("display_phone_number"))==expected_phone
    except Exception:
        return False

def send_verified_reply_text(phone_id, access_token, recipient, body, *, post=None):
    """A single non-template request; caller must hold the durable send claim.

    Return the provider ID only on an exact account/recipient response. No
    retry, fallback, template, redirects or logging of customer data.
    """
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, phone
    if (not isinstance(phone_id, str) or not re.fullmatch(r"[0-9]{5,30}", phone_id)
            or not isinstance(access_token, str) or not access_token.strip()
            or phone(recipient) != recipient or recipient == BUSINESS_PHONE
            or not isinstance(body, str) or not 1 <= len(body.strip()) <= 3000):
        return None
    try:
        response = (post or requests.post)(WHATSAPP_READ_API_URL + "/" + phone_id + "/messages",
            headers={"Authorization": "Bearer " + access_token},
            json={"messaging_product": "whatsapp", "recipient_type": "individual",
                  "to": recipient, "type": "text", "text": {"body": body, "preview_url": False}},
            timeout=(5, 12), allow_redirects=False)
        if response.status_code != 200:
            return None
        data = response.json()
        contacts, messages = data.get("contacts"), data.get("messages")
        if (data.get("messaging_product") != "whatsapp" or not isinstance(contacts, list)
                or len(contacts) != 1 or contacts[0].get("wa_id") != recipient
                or not isinstance(messages, list) or len(messages) != 1):
            return None
        provider_id = messages[0].get("id")
        if isinstance(provider_id, str) and re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}", provider_id):
            return provider_id
    except Exception:
        pass
    return None


class WhatsAppClient:
    def __init__(self, phone_number_id: str, access_token: str):
        self.phone_number_id = phone_number_id
        self.access_token = access_token
        self.base_url = f"{WHATSAPP_API_URL}/{phone_number_id}/messages"
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }

    def send_text(self, to: str, message: str) -> dict:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"body": message}
        }
        try:
            r = requests.post(self.base_url, headers=self.headers, json=payload, timeout=10)
            r.raise_for_status()
            logger.info(f"WhatsApp sent to {to}: {r.status_code}")
            return {"success": True, "message_id": r.json().get("messages", [{}])[0].get("id"), "to": to}
        except Exception as e:
            logger.error(f"WhatsApp send failed: {e}")
            return {"success": False, "error": str(e)}

    def send_template(self, to: str, template_name: str, language: str = "he", components: list = None) -> dict:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
                "components": components or []
            }
        }
        try:
            r = requests.post(self.base_url, headers=self.headers, json=payload, timeout=10)
            r.raise_for_status()
            return {"success": True, "message_id": r.json().get("messages", [{}])[0].get("id")}
        except Exception as e:
            logger.error(f"WhatsApp template failed: {e}")
            return {"success": False, "error": str(e)}

    def mark_as_read(self, message_id: str) -> bool:
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id
        }
        try:
            r = requests.post(self.base_url, headers=self.headers, json=payload, timeout=10)
            return r.status_code == 200
        except:
            return False

