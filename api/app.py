import logging
import os
from flask import Flask, send_from_directory
from flask_cors import CORS
from config.settings import PORT, DEBUG
from api.routes.whatsapp import whatsapp_bp

log = logging.getLogger(__name__)

def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret")
    app.config["JSON_AS_ASCII"] = False
    CORS(app, resources={r"/api/*": {
        "origins": "*",
        "allow_headers": ["Content-Type", "X-API-Key"],
        "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    }})
    from services.storage.db import create_all_tables
    create_all_tables()
    from events.event_dispatcher import bootstrap
    bootstrap()
    from api.routes.commands import bp as commands_bp
    from api.routes.actions import bp as actions_bp
    from api.routes.leads import bp as leads_bp
    from api.routes.agents import bp as agents_bp
    from api.routes.tasks import bp as tasks_bp
    from api.routes.approvals import bp as approvals_bp
    from api.routes.reports import bp as reports_bp
    from api.routes.system import bp as system_bp
    from api.routes.goals import bp as goals_bp
    from api.routes.dashboard import bp as dashboard_bp
    from api.routes.learning import bp as learning_bp
    from api.routes.outreach import bp as outreach_bp
    from api.routes.research  import bp as research_bp
    from api.routes.delivery  import bp as delivery_bp
    from api.routes.analytics import bp as analytics_bp
    from api.routes.crm      import bp as crm_bp
    from api.routes.webhooks import bp as webhooks_bp
    from api.routes.briefing import bp as briefing_bp

    app.register_blueprint(whatsapp_bp, url_prefix="/api/whatsapp")
    for blueprint in [commands_bp, leads_bp, agents_bp, tasks_bp,
                      approvals_bp, reports_bp, system_bp, actions_bp,
                      goals_bp]:
        app.register_blueprint(blueprint, url_prefix="/api")

    app.register_blueprint(research_bp,  url_prefix='/api/research')
    app.register_blueprint(outreach_bp,  url_prefix='/api')
    app.register_blueprint(learning_bp,  url_prefix='/api/learning')
    app.register_blueprint(dashboard_bp, url_prefix='/api')
    app.register_blueprint(delivery_bp,  url_prefix='/api')
    app.register_blueprint(analytics_bp, url_prefix='/api')
    app.register_blueprint(crm_bp,      url_prefix='/api')
    app.register_blueprint(webhooks_bp, url_prefix='/api')
    app.register_blueprint(briefing_bp, url_prefix='/api')

    from api.routes.admin import bp as admin_bp
    app.register_blueprint(admin_bp, url_prefix='/api')

    from api.routes.revenue_queue import bp as revenue_queue_bp
    app.register_blueprint(revenue_queue_bp, url_prefix='/api')

    from api.routes.claude_dispatch import bp as claude_dispatch_bp
    app.register_blueprint(claude_dispatch_bp, url_prefix='/api')

    from api.routes.gpt_connector import bp as gpt_connector_bp
    app.register_blueprint(gpt_connector_bp, url_prefix='/api')

    from api.routes.mcp import bp as mcp_bp
    app.register_blueprint(mcp_bp, url_prefix='/api')

    from api.routes.openclaw import bp as openclaw_bp
    app.register_blueprint(openclaw_bp, url_prefix='/api')

    from api.routes.telegram import bp as telegram_bp
    app.register_blueprint(telegram_bp, url_prefix='/api')

    from api.routes.seo import bp as seo_bp
    app.register_blueprint(seo_bp, url_prefix='/api')

    from api.routes.lead_ops import bp as lead_ops_bp
    app.register_blueprint(lead_ops_bp, url_prefix='/api')

    from api.routes.intake import bp as intake_bp
    app.register_blueprint(intake_bp, url_prefix='/api')

    from api.routes.channels import bp as channels_bp
    app.register_blueprint(channels_bp, url_prefix='/api')

    from api.routes.business_events import bp as business_events_bp
    app.register_blueprint(business_events_bp, url_prefix='/api')

    from api.routes.owner_web import bp as owner_web_bp
    app.register_blueprint(owner_web_bp, url_prefix="/api")

    # Auth key — OS_API_KEY only (Batch 7: API_KEY fallback removed)
    _active_key = os.getenv("OS_API_KEY", "")
    log.info(f"[App] auth key loaded: {'yes' if _active_key else 'MISSING — all API calls will be rejected'}")

    ui_root = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ui")

    @app.route("/")
    def serve_index():
        resp = send_from_directory(ui_root, "index.html")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"]  = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route("/ui/<path:path>")
    def serve_ui(path):
        resp = send_from_directory(ui_root, path)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"]  = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.route("/api/health")
    def health():
        from api.middleware import ok
        from services.storage.db import health_check
        return ok({"status": "ok", "db": health_check()})

    # Read-only canary: verify whether the existing Sheets service account can
    # access the one canonical operating specification before enforcing it.
    # No impact on owner requests until availability has been proved live.
    try:
        from services.integrations.governing_spec import load_governing_spec
        spec = load_governing_spec()
        log.warning("[App] governing_spec_canary health=%s revision=%s",
                    spec.get("health"), spec.get("revision", "unavailable"))
    except Exception:
        log.warning("[App] governing_spec_canary health=unavailable")

    # Read-only existing-source probe; this never creates CRM records or quotes.
    if os.getenv("ENV", "").lower() not in {"test", "testing"}:
        try:
            from services.integrations.source_readiness import assess_readiness
            checks = assess_readiness()
            log.warning("[App] source_readiness crm=%s pricing=%s calendar=%s business_acceptance=%s",
                        checks["crm"], checks["pricing"], checks["calendar"], checks["business_acceptance"])
        except Exception:
            log.warning("[App] source_readiness unavailable")

    # Startup quota diagnosis reads only the already-persisted task ledger;
    # no external research, reservation, settlement or customer data.
    if os.getenv("ENV", "").lower() not in {"test","testing"}:
        try:
            import json
            from services.business_events.openai_pilot import quota_explanation_snapshot
            log.warning("[App] openai_pilot_quota_canary %s",
                        json.dumps(quota_explanation_snapshot(),sort_keys=True))
        except Exception:
            log.warning("[App] openai_pilot_quota_canary unavailable")
        try:
            from services.business_events.research_receipt import public_source_configuration_diagnostic
            log.warning("[App] public_source_configuration_canary %s",
                        json.dumps(public_source_configuration_diagnostic(),sort_keys=True))
        except Exception:
            log.warning("[App] public_source_configuration_canary unavailable")

    # The existing owner chatbot already has its own private reply route;
    # scheduled/customer Telegram sends remain independently disabled.
    # Reconcile Telegram's real webhook in an asynchronous, fail-closed boot
    # check, never in tests. No new scheduler, service or customer message.
    if (os.getenv("ENV", "").lower() not in {"test", "testing"}
            and os.getenv("TELEGRAM_OWNER_CHAT_ENABLED", "").lower() == "true"):
        from threading import Thread
        from services.telegram_owner import ensure_owner_webhook

        def owner_webhook_boot_check():
            # The exact service domain was verified against the EXISTING
            # Railway service; never overwrite an unrelated webhook.
            try:
                status = ensure_owner_webhook("ashbel-os-production.up.railway.app")
            except Exception as exc:
                status = "unverified_" + type(exc).__name__
            log.warning("[App] owner_webhook_canary status=%s", status)

        Thread(target=owner_webhook_boot_check,
               name="owner-webhook-once", daemon=True).start()

    log.info("[App] AshbalOS API ready")

    # Start autonomous revenue scheduler
    try:
        from scheduler.revenue_scheduler import start as start_scheduler
        start_scheduler()
    except Exception as e:
        log.warning(f"[App] scheduler failed to start: {e}")

    return app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    app = create_app()
    app.run(host="0.0.0.0", port=PORT, debug=DEBUG)
