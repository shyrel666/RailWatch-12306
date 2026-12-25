"""TLS context helper combining OS trust store with bundled certifi roots."""

from __future__ import annotations

import ssl


def create_https_context() -> ssl.SSLContext:
    """Create a strict TLS client context with OS roots plus bundled certifi CAs.

    On Windows, OpenSSL only reads roots already cached in local registry stores
    and does not trigger CryptoAPI on-demand AuthRoot downloads (such as CFCA EV
    ROOT used by kyfw.12306.cn). Appending certifi's PEM bundle via cadata keeps
    system/enterprise CAs and SSL_CERT_FILE/SSL_CERT_DIR intact while avoiding
    OpenSSL file-path encoding issues under non-ASCII Windows user directories.
    """
    context = ssl.create_default_context()
    try:
        import certifi

        contents = getattr(certifi, "contents", None)
        if callable(contents):
            cadata = contents()
            if cadata:
                context.load_verify_locations(cadata=cadata)
        else:
            context.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        pass
    return context
