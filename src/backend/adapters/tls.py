"""Trusted CA certificates for outgoing HTTPS calls (LLM, embeddings, speech).

Some Python builds (MSYS2, minimal containers, old macOS installers) ship without a CA bundle, so every HTTPS call to
an AI provider fails with CERTIFICATE_VERIFY_FAILED and the assistant silently drops to extractive mode. When the
certifi package is installed we install a default urllib opener that verifies against certifi's bundle. The call sites
keep using urllib.request.urlopen(request, timeout=...) unchanged.
"""
import logging
import ssl
import threading
import urllib.request

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_installed = False


def ensure_trusted_certificates():
    """Idempotent; returns True when the certifi bundle is in use."""
    global _installed
    with _lock:
        if _installed:
            return True
        try:
            import certifi
        except ImportError:
            return False
        context = ssl.create_default_context(cafile=certifi.where())
        urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)))
        _installed = True
        logger.debug("https_ca_bundle=certifi")
        return True
