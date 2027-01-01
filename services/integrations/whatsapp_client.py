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



def verify_first_contact_template(waba_id, phone_id, access_token, template_id, name, language, *, get=None):
    """Read the template on the account that owns our verified phone.

    Bounded read only. No template creation/update, account changes or paging
    beyond a complete first response. Meta's approved status is not consent.
    """
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, phone
    if (not all(isinstance(x, str) and re.fullmatch(r"[0-9]{5,30}", x)
                for x in (waba_id, phone_id, template_id))
            or not isinstance(access_token, str) or not access_token.strip()
            or not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]{1,128}", name)
            or not isinstance(language, str) or not re.fullmatch(r"[a-z]{2}(?:_[A-Z]{2})?", language)):
        return None
    read = get or requests.get
    headers = {"Authorization":"Bearer " + access_token}
    try:
        def complete(edge, params):
            response = read(WHATSAPP_READ_API_URL + "/" + waba_id + "/" + edge,
                            params=params, headers=headers, timeout=(5,12), allow_redirects=False)
            response.raise_for_status()
            data = response.json()
            rows = data.get("data")
            if not isinstance(rows, list) or len(rows) > 100 or (data.get("paging") or {}).get("next"):
                raise ValueError("incomplete_meta_template_read")
            return rows
        numbers = complete("phone_numbers", {"fields":"id,display_phone_number","limit":100})
        phones = [row for row in numbers if row.get("id")==phone_id]
        if len(phones)!=1 or phone(phones[0].get("display_phone_number")) != BUSINESS_PHONE:
            return None
        templates = complete("message_templates", {"name":name,"fields":"id,name,language,status,components","limit":100})
        matches = [row for row in templates if row.get("name")==name and row.get("language")==language]
        if len(matches)!=1:
            return None
        meta = matches[0]
        if meta.get("id")!=template_id or meta.get("status")!="APPROVED":
            return None
        components = meta.get("components")
        # Only body-only positional text is supported. Do not silently omit
        # a header, footer, button, document or named template parameter.
        if not isinstance(components,list) or len(components)!=1 or components[0].get("type")!="BODY":
            return None
        body = components[0].get("text")
        if not isinstance(body,str) or not 1<=len(body)<=1024:
            return None
        return {"waba_id":waba_id,"phone_id":phone_id,"template_id":template_id,
                "name":name,"language":language,"status":"APPROVED","body":body}
    except Exception:
        return None


def send_verified_first_contact_template(phone_id, access_token, recipient, template_name, language, parameters, *, post=None):
    """One Meta template POST, called only after the durable transport claim.

    An HTTP success is provider acceptance, never delivery. Uncertain results
    are never retried; known provider rejection remains a negative outcome.
    """
    from services.integrations.verified_lead_intake import BUSINESS_PHONE, phone
    if (not isinstance(phone_id,str) or not re.fullmatch(r"[0-9]{5,30}",phone_id)
            or not isinstance(access_token,str) or not access_token.strip()
            or phone(recipient)!=recipient or recipient==BUSINESS_PHONE
            or not isinstance(template_name,str) or not re.fullmatch(r"[a-z0-9_]{1,128}",template_name)
            or not isinstance(language,str) or not re.fullmatch(r"[a-z]{2}(?:_[A-Z]{2})?",language)
            or not isinstance(parameters,list) or len(parameters)>20
            or any(not isinstance(p,str) or not 1<=len(p)<=1024 or any(ord(c)<32 for c in p) for p in parameters)):
        return {"status":"unknown"}
    template = {"name":template_name,"language":{"code":language}}
    if parameters:
        template["components"]=[{"type":"body","parameters":[{"type":"text","text":p} for p in parameters]}]
    try:
        response=(post or requests.post)(WHATSAPP_READ_API_URL+"/"+phone_id+"/messages",
            headers={"Authorization":"Bearer "+access_token},
            json={"messaging_product":"whatsapp","recipient_type":"individual","to":recipient,
                  "type":"template","template":template},timeout=(5,12),allow_redirects=False)
        data=response.json()
        if response.status_code!=200:
            error=data.get("error") or {}
            if (response.status_code in (400,401,403,404,422,429)
                    and isinstance(error,dict) and type(error.get("code")) is int
                    and not data.get("messages")):
                return {"status":"rejected","error_code":error["code"]}
            return {"status":"unknown"}
        contacts,messages=data.get("contacts"),data.get("messages")
        if (data.get("messaging_product")!="whatsapp" or not isinstance(contacts,list)
                or len(contacts)!=1 or contacts[0].get("wa_id")!=recipient
                or not isinstance(messages,list) or len(messages)!=1):
            return {"status":"unknown"}
        provider_id=messages[0].get("id")
        if isinstance(provider_id,str) and re.fullmatch(r"wamid\.[A-Za-z0-9_+/=.-]{1,114}",provider_id):
            return {"status":"accepted","provider_message_id":provider_id}
    except Exception:
        pass
    return {"status":"unknown"}
