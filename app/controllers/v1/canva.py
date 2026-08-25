from fastapi import Request
from fastapi.responses import HTMLResponse
from loguru import logger

from app.controllers.v1.base import new_router
from app.services import canva as canva_service

# The Canva OAuth callback is a plain browser redirect from Canva's consent screen — it
# can't attach an x-api-key header, so unlike every other v1 route this one is deliberately
# NOT behind base.verify_token. That's safe: the endpoint only accepts a `code` paired with a
# `state` value we generated and stored ourselves (see canva.build_authorize_url), so a
# request without a valid, still-pending state is rejected regardless of who sends it.
router = new_router()

_RETURN_TO_WEBUI_URL = "http://127.0.0.1:8501/"


def _result_page(title: str, message: str, *, is_error: bool) -> HTMLResponse:
    color = "#b00020" if is_error else "#188038"
    html = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="3;url={_RETURN_TO_WEBUI_URL}">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 32rem; margin: 4rem auto; padding: 0 1rem; }}
h1 {{ color: {color}; font-size: 1.25rem; }}
a {{ color: #0b57d0; }}
</style>
</head>
<body>
<h1>{title}</h1>
<p>{message}</p>
<p>Redirecting back to MoneyPrinterTurbo&hellip; if it doesn't happen automatically,
<a href="{_RETURN_TO_WEBUI_URL}">click here</a>.</p>
</body>
</html>"""
    return HTMLResponse(content=html)


@router.get("/canva/callback", summary="OAuth2 redirect target for the Canva integration")
def canva_oauth_callback(request: Request):
    error = request.query_params.get("error")
    if error:
        description = request.query_params.get("error_description", "")
        logger.warning(f"Canva authorization denied or failed: {error} {description}")
        return _result_page(
            "Canva connection cancelled",
            f"Canva reported: {error}. {description}".strip(),
            is_error=True,
        )

    code = request.query_params.get("code")
    state = request.query_params.get("state")
    if not code or not state:
        return _result_page(
            "Canva connection failed",
            "The redirect from Canva was missing required parameters.",
            is_error=True,
        )

    try:
        canva_service.exchange_code_for_token(code, state)
    except canva_service.CanvaError as exc:
        logger.warning(f"Canva OAuth callback failed: {exc}")
        return _result_page("Canva connection failed", str(exc), is_error=True)

    return _result_page(
        "Canva connected",
        "Your Canva account is now connected to MoneyPrinterTurbo.",
        is_error=False,
    )
