"""HTTP security headers for every response.

CSP: scripts only from this origin (voice.js) plus the one-line bootstrap in base.html, allowed by its hash; no inline
event handlers, no framing (the two-step confirmation pages cannot be click-jacked), forms post only to this site.
Signed-in pages are never cached (they show health and appointment data).
"""
import base64
import hashlib

# exactly the text between <script> and </script> in views/base.html
BOOTSTRAP_SCRIPT = "document.documentElement.classList.add('js');"
_BOOTSTRAP_HASH = base64.b64encode(hashlib.sha256(BOOTSTRAP_SCRIPT.encode()).digest()).decode()

CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    f"script-src 'self' 'sha256-{_BOOTSTRAP_HASH}'",
    "style-src 'self'",
    "img-src 'self' data:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "font-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))


def apply_security_headers(response, *, production, signed_in):
    headers = response.headers
    headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "same-origin")
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    headers.setdefault("Permissions-Policy", "microphone=(self), camera=(), geolocation=(), payment=(), usb=()")
    if production:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if signed_in and not response.mimetype.startswith(("text/css", "application/javascript", "text/javascript")):
        headers["Cache-Control"] = "no-store"
        headers["Pragma"] = "no-cache"
    return response
