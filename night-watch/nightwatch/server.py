import json
import os

from aiohttp import web

from .llm import RuleCompiler
from .sequencing import Service


def reject_constant(token):
    raise ValueError(f"Invalid JSON constant {token}")


def create_app(compiler=None):
    service = Service(compiler if compiler is not None else RuleCompiler.from_env())
    app = web.Application()

    async def health(request):
        return web.json_response({"status": "ok"})

    async def openapi(request):
        return web.json_response({
            "openapi": "3.0.3",
            "info": {"title": "Night Watch API", "version": "1.0.0",
                     "description": "Real-time event decision service."},
            "servers": [{"url": "/"}],
            "paths": {
                "/health": {"get": {
                    "summary": "Check service health",
                    "responses": {"200": {"description": "Service is ready",
                        "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Health"}}}}},
                }},
                "/decide": {"post": {
                    "summary": "Submit an event for a decision",
                    "requestBody": {"required": True, "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/Event"}}}},
                    "responses": {
                        "200": {"description": "Event acknowledged or decision returned",
                                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Decision"}}}},
                        "400": {"description": "Malformed or invalid event"},
                        "409": {"description": "Conflicting or stale delivery"},
                        "422": {"description": "Ruleset compilation failed"},
                    },
                }},
            },
            "components": {"schemas": {
                "Health": {"type": "object", "required": ["status"], "properties": {
                    "status": {"type": "string", "example": "ok"}}},
                "Event": {"type": "object", "description": "Event envelope plus fields required for its type.",
                    "required": ["session_id", "seq", "type", "ts", "received_at"],
                    "properties": {
                        "session_id": {"type": "string", "example": "S-014"},
                        "seq": {"type": "integer", "minimum": 1},
                        "type": {"type": "string", "enum": ["SESSION_START", "SESSION_END", "RULES_UPDATE", "ANALYST_VERDICT", "BENEFICIARY_ADD", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "LOGIN", "BILL_PAY", "CARD_TXN", "MFS_CASHOUT", "REMITTANCE_IN", "SALARY_CREDIT", "TRANSFER"]},
                        "ts": {"type": "string", "format": "date-time", "example": "2026-12-10T23:20:00+06:00"},
                        "received_at": {"type": "string", "format": "date-time", "example": "2026-12-10T23:20:03+06:00"},
                    }, "additionalProperties": True},
                "Decision": {"type": "object", "properties": {
                    "decision": {"type": "string", "enum": ["ACK", "APPROVE", "HOLD", "DECLINE"]},
                    "reason_codes": {"type": "array", "items": {"type": "string"}},
                    "matched_rules": {"type": "array", "items": {"type": "string"}},
                    "actions": {"type": "array", "items": {"type": "object"}},
                    "balance_after": {"type": "integer"}, "facts": {"type": "object"},
                    "explanation": {"type": "string"}}, "additionalProperties": True},
            }},
        })

    async def swagger(request):
        return web.Response(text="""<!doctype html><html><head><meta charset=\"utf-8\"><title>Night Watch API - Swagger UI</title>
<link rel=\"stylesheet\" href=\"https://unpkg.com/swagger-ui-dist@5/swagger-ui.css\"></head><body>
<div id=\"swagger-ui\"></div><script src=\"https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js\"></script>
<script>SwaggerUIBundle({url:'/openapi.json',dom_id:'#swagger-ui'});</script></body></html>""", content_type="text/html")

    async def decide(request):
        try:
            event = json.loads(await request.read(), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            return web.json_response({"error": "MALFORMED_JSON"}, status=400)
        status, body = await service.decide(event)
        return web.json_response(body, status=status)

    app.router.add_get("/health", health)
    app.router.add_post("/decide", decide)
    if os.getenv("NIGHTWATCH_ENABLE_DOCS") == "1":
        app.router.add_get("/openapi.json", openapi)
        app.router.add_get("/docs", swagger)
    return app
