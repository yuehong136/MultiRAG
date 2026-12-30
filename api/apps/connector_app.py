"""Provider callbacks still registered outside MultiRAG.

Web management and OAuth start/poll use /api/v1/connectors. Remove each
callback after its provider and redirect setting move to that prefix.
"""

from urllib.parse import urlsplit

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from api.apps.services import connector_oauth_service as oauth

router = APIRouter()


def _register_callback(target: APIRouter, source: str, redirect_uri: str) -> None:
    path = f"/{source}/oauth/web/callback"
    if urlsplit(redirect_uri).path != "/v1/connector" + path:
        return

    @target.get(path, name=f"{source}_registered_web_callback", deprecated=True, response_class=HTMLResponse)
    def callback(state: str | None = None, code: str | None = None, error: str | None = None, error_description: str | None = None) -> HTMLResponse:
        if source == "box":
            flow_id, success, message = oauth.handle_box_callback(state, code, error, error_description)
        else:
            flow_id, success, message = oauth.handle_google_callback(source, state, code, error, error_description)
        return HTMLResponse(content=oauth.render_oauth_popup_html(flow_id, success, message, source), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


_register_callback(router, "google-drive", oauth.GOOGLE_DRIVE_WEB_OAUTH_REDIRECT_URI)
_register_callback(router, "gmail", oauth.GMAIL_WEB_OAUTH_REDIRECT_URI)
_register_callback(router, "box", oauth.BOX_WEB_OAUTH_REDIRECT_URI)
