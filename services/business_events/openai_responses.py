"""Optional Responses API provider for existing specialist and QA roles.

No new scheduler, remote tools, write permission or fallback. Activation
requires existing feature gates, explicit provider selection, model IDs and
a separately configured API key. Tests inject a fake client, never bill.
"""
import os
from routing.provider_access import ProviderAccessBlocked

SPECIALIST_SCHEMA = {
    "type": "object",
    "properties": {
        "role": {"type": "string"},
        "assessment": {"type": "string"},
        "next_action": {"type": "string"},
        "missing": {"type": "array", "items": {"type": "string"}},
        "evidence_refs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["role", "assessment", "next_action", "missing", "evidence_refs"],
    "additionalProperties": False,
}
QA_SCHEMA = {
    "type": "object",
    "properties": {"passed": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["passed", "reason"], "additionalProperties": False,
}


class ProviderText(str):
    """String-compatible response carrying only measured provider metadata."""


class ProviderResponseError(RuntimeError):
    def __init__(self, trace):
        super().__init__("openai_response_unverified")
        self.trace = trace


def _metadata(response):
    usage = getattr(response, "usage", None)
    values = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = getattr(usage, key, None)
        if type(value) is int and value >= 0:
            values[key] = value
    details = getattr(usage, "input_tokens_details", None)
    cached = getattr(details, "cached_tokens", None)
    if type(cached) is int and cached >= 0:
        values["cached_input_tokens"] = cached
    return values


def invoke(role, system, prompt, *, max_tokens, timeout, client_factory=None, output_schema=None):
    # Existing role aliases are retained for the legacy provider; OpenAI model
    # identifiers must be configured explicitly, never guessed or silently changed.
    is_qa = role == "claude_sonnet"
    model = os.getenv("ASHBEL_OPENAI_QA_MODEL" if is_qa else
                      "ASHBEL_OPENAI_SPECIALIST_MODEL", "").strip()
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key or not model:
        raise RuntimeError("openai_provider_not_configured")
    if not 1 <= max_tokens <= 800 or len(prompt) > 24000 or len(system) > 4000:
        raise ValueError("openai_request_budget_exceeded")
    if client_factory is None:
        # The existing API-key adapter is not a ChatGPT plan transport.
        # Owner authorization excludes separately billed API usage.
        raise ProviderAccessBlocked("openai_plan_access_pending")
    schema = output_schema if output_schema is not None else (QA_SCHEMA if is_qa else SPECIALIST_SCHEMA)
    with client_factory(api_key=key, max_retries=0, timeout=timeout) as client:
        response = client.responses.create(
            model=model, instructions=system, input=prompt, store=False,
            max_output_tokens=max_tokens,
            text={"format": {"type": "json_schema",
                             "name": "ashbel_qa" if is_qa else "ashbel_specialist",
                             "strict": True, "schema": schema}},
        )
    if (getattr(response, "status", None) != "completed"
            or not isinstance(getattr(response, "output_text", None), str)
            or not response.output_text.strip()
            or not isinstance(getattr(response, "model", None), str)
            or not response.model):
        raise ProviderResponseError({
            "model": getattr(response, "model", None), "provider": "openai",
            "provider_response_id": getattr(response, "id", None),
            "measured_usage": _metadata(response)})
    text = ProviderText(response.output_text.strip())
    text.actual_model = response.model
    text.provider = "openai"
    text.provider_response_id = getattr(response, "id", None)
    text.measured_usage = _metadata(response)
    return text
