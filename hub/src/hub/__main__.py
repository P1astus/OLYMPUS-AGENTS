"""`python -m hub` runs the server; `python -m hub vapid` prints new VAPID keys."""

from __future__ import annotations

import logging
import re
import sys

_SECRET_QUERY = re.compile(r"((?:token|passcode|code)=)[^&\s\"]+", re.IGNORECASE)


class RedactSecrets(logging.Filter):
    """Keep the passcode out of access logs (SSE sends it as ?token=...)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            record.args = tuple(_SECRET_QUERY.sub(r"\1<redacted>", a) if isinstance(a, str) else a for a in record.args)
        record.msg = _SECRET_QUERY.sub(r"\1<redacted>", str(record.msg))
        return True


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "vapid":
        from hub.core.notify import generate_vapid_keys

        generate_vapid_keys()
        return

    import uvicorn

    from hub.api import create_app
    from hub.config import get_settings

    s = get_settings()
    logging.getLogger("uvicorn.access").addFilter(RedactSecrets())
    # proxy_headers=False: keep the real peer (127.0.0.1 when tailscale serve
    # proxies) so the Tailscale identity check in api.py can trust it.
    uvicorn.run(create_app(), host=s.host, port=s.port, proxy_headers=False)


if __name__ == "__main__":
    main()
