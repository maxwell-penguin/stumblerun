"""Did a submitted form's data leave the browser? Values stay in memory, never logged."""

import json
import re
from urllib.parse import unquote_plus, urlsplit

from playwright.sync_api import Error as PlaywrightError

IGNORED_TYPES = {"image", "font", "stylesheet", "media"}
# ponytail: well-known hosts only; extend as needed.
ANALYTICS = re.compile(
    r"(^|\.)(google-analytics\.com|googletagmanager\.com|analytics\.google\.com|doubleclick\.net|"
    r"segment\.(io|com)|mixpanel\.com|amplitude\.com|hotjar\.(com|io)|clarity\.ms|plausible\.io|"
    r"posthog\.com|fullstory\.com|sentry\.io|nr-data\.net|datadoghq\.com|facebook\.(com|net))$")
UNREADABLE = None  # something was sent that we cannot look inside

# Returns the target's form: what the user put in it, and its fields' identities.
# Also starts listening for that form's submit event.
WATCH_JS = """(id) => {
  const target = document.querySelector(`[data-sr="${id}"]`);
  const form = target && (target.form || target.closest('form'));
  if (!form) return null;
  const fields = [...form.elements];
  const values = fields.filter(f => !f.matches('button,fieldset,[type=hidden],[type=submit],[type=button],' +
                                               '[type=checkbox],[type=radio],[type=file]') &&
                                    f.checkVisibility()).map(f => f.value);
  window.__srSubmitted = false;
  window.addEventListener('submit', e => { if (e.target === form) window.__srSubmitted = true; }, true);
  return {values, keys: fields.map(f => f.__srKey).filter(Boolean)};
}"""

# undefined: the window that was listening is gone, so the submit navigated.
SUBMITTED_JS = "() => window.__srSubmitted !== false"
FLAGGED_JS = """(keys) => [...document.querySelectorAll('input,select,textarea')].some(f =>
  keys.includes(f.__srKey) && (f.matches(':user-invalid') || f.getAttribute('aria-invalid') === 'true'))"""


def _strings(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return [str(value)]


def readable(url, body=""):
    """Everything searchable in one outgoing message, decoded the usual ways."""
    parts = [url, unquote_plus(url), body, unquote_plus(body)]
    try:
        parts += _strings(json.loads(body))
    except (ValueError, RecursionError):
        pass
    return "\n".join(parts).replace("\r\n", "\n").lower()


def carried(values, sent):
    """True or False, or None when it cannot be told."""
    needles = [v.strip().replace("\r\n", "\n").lower() for v in values]
    needles = [v for v in needles if len(v) >= 3]
    if not needles:
        return None
    if any(n in message for message in sent if message is not UNREADABLE for n in needles):
        return True
    return None if UNREADABLE in sent else False


class Outgoing:
    """Records what a browser context sends."""

    def __init__(self, context):
        self.sent = []
        context.on("request", self._request)
        context.on("page", lambda page: page.on("websocket", self._websocket))

    def _request(self, request):
        try:
            host = urlsplit(request.url).hostname or ""
            if request.resource_type in IGNORED_TYPES or ANALYTICS.search(host):
                return
            raw = request.post_data_buffer
            headers = request.headers
            if raw is None and request.method in ("POST", "PUT", "PATCH") and "content-type" in headers:
                self.sent.append(UNREADABLE)  # it had a body we were not given
            if "content-encoding" in headers:
                self.sent.append(UNREADABLE)
            self.sent.append(readable(request.url, (raw or b"").decode("utf-8")))
        except (UnicodeDecodeError, PlaywrightError):
            self.sent.append(UNREADABLE)

    def _websocket(self, socket):
        def frame(payload):
            self.sent.append(readable("", payload) if isinstance(payload, str) else UNREADABLE)
        socket.on("framesent", frame)
