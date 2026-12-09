from fastapi import FastAPI

from cad_skill_core.mcp.security import install_security_middlewares


def test_security_middleware_accepts_legacy_starlette_app_keyword():
    app = FastAPI()
    install_security_middlewares(app, api_key=None, cors_origins=None, allowed_hosts=None)

    async def downstream(scope, receive, send):
        pass

    # Older supported Starlette versions construct registered middleware with app=.
    security = next(m for m in app.user_middleware if m.cls.__name__ == "_SecurityAndApiKeyMiddleware")
    wrapped = security.cls(app=downstream)
    assert wrapped.app is downstream
