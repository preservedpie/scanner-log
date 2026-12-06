"""Push alerts to a phone through Home Assistant's notify service (optional).

Configure in /etc/scanner-log.env:
  HA_URL=http://homeassistant.local:8123
  HA_TOKEN=<long-lived token for a scanner-log user/profile>
  HA_NOTIFY=mobile_app_your_phone
  PUBLIC_URL=http://scanner.example.lan:8080   # tapped notification opens the incident
Without HA_TOKEN, alerts are only shown in the web UI.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request

log = logging.getLogger("scanner-log-notify")


def notify(title: str, message: str, path: str = "/") -> str | None:
    url, token, svc = os.environ.get("HA_URL"), os.environ.get("HA_TOKEN"), os.environ.get("HA_NOTIFY")
    if not (url and token and svc):
        return None
    link = os.environ.get("PUBLIC_URL", "http://localhost:8080").rstrip("/") + path
    body = {"title": title[:120], "message": message[:900],
            "data": {"clickAction": link, "url": link, "group": "scanner", "tag": path}}
    req = urllib.request.Request(f"{url.rstrip('/')}/api/services/notify/{svc}", json.dumps(body).encode(),
                                 {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        return "ha"
    except Exception as e:
        log.warning("HA notify failed: %s", e)
        return None
