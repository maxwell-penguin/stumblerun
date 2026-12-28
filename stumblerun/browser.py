"""Playwright session: what is on screen, one action at a time, and the safety rules."""

import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

# ponytail: top document only; iframes and shadow DOM are not listed.
OBSERVE_JS = """(tag_elements) => {
  if (tag_elements)
    document.querySelectorAll('[data-sr]').forEach(e => e.removeAttribute('data-sr'));
  const inView = r => r.width > 1 && r.height > 1 && r.bottom > 0 && r.right > 0 &&
                      r.top < innerHeight && r.left < innerWidth;
  const shown = e => e.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const short = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,label,[onclick],' +
              '[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=radio],' +
              '[role=option],[role=switch],[contenteditable=true]';
  const elements = [];
  for (const el of document.querySelectorAll('body *')) {
    const pointer = getComputedStyle(el).cursor === 'pointer' &&
                    getComputedStyle(el.parentElement).cursor !== 'pointer';
    if (!(el.matches(SEL) || pointer) || !shown(el)) continue;
    const r = el.getBoundingClientRect();
    if (!inView(r)) continue;
    const x = (Math.max(r.left, 0) + Math.min(r.right, innerWidth)) / 2;
    const y = (Math.max(r.top, 0) + Math.min(r.bottom, innerHeight)) / 2;
    const top = document.elementFromPoint(x, y);
    if (!top || !(el === top || el.contains(top))) continue;  // covered, e.g. by a modal

    const tag = el.tagName.toLowerCase();
    const type = el.getAttribute('type') || '';
    const secret = type === 'password' ||
                   /passw|passcode/i.test(el.name + ' ' + el.id + ' ' + el.autocomplete);
    const isField = ['input', 'textarea', 'select'].includes(tag);
    const label = short(el.getAttribute('aria-label') ||
        (el.labels && el.labels[0] && el.labels[0].innerText) ||
        (tag === 'select' ? '' : el.innerText) || el.getAttribute('placeholder') ||
        el.getAttribute('alt') || el.getAttribute('title') ||
        (['submit', 'button', 'reset'].includes(type) ? el.value : '') ||
        el.querySelector('img[alt]')?.alt || el.getAttribute('name'));
    let desc = (el.getAttribute('role') || tag) + (type ? `[${type}]` : '') +
               (secret && type !== 'password' ? '[password]' : '') + ` "${label}"`;
    if (isField && !['submit', 'button', 'reset'].includes(type)) {
      if (['checkbox', 'radio'].includes(type)) desc += el.checked ? ' (checked)' : ' (unchecked)';
      else if (el.value) desc += secret ? ' (filled)' : ` value="${short(el.value)}"`;
    }
    if (tag === 'select') desc += ' options: ' + short([...el.options].map(o => o.text).join(' | '));
    if (el.disabled) desc += ' (disabled)';

    // Extra strings the safety check reads but the model never sees.
    const form = el.form || el.closest('form');
    const submit = form && form.querySelector('button:not([type=button]):not([type=reset]),[type=submit]');
    const hidden = e => e ? [e.innerText, e.value, e.getAttribute('aria-label'), e.title, e.name,
        e.id, e.getAttribute('class'), e.getAttribute('href'), e.getAttribute('formaction')].join(' ') : '';
    const card = f => !!f && !!f.querySelector('[autocomplete^=cc-],[name*=card i],[name*=cvv i],[name*=cvc i]');
    const cardField = /^cc-/.test(el.autocomplete || '') || /card.?n|cvv|cvc/i.test(el.name + ' ' + el.id);

    const id = elements.length + 1;
    if (tag_elements) el.setAttribute('data-sr', id);
    elements.push({id, desc,
      risk: isField && !['submit', 'button'].includes(type) ? '' : hidden(el),
      enterRisk: form ? hidden(submit) + ' ' + (form.getAttribute('action') || '') : '',
      payment: card(form), cardField});
    if (elements.length >= 120) break;
  }

  const text = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  for (let node; (node = walker.nextNode());) {
    if (!node.data.trim() || !shown(node.parentElement)) continue;
    range.selectNodeContents(node);
    if (inView(range.getBoundingClientRect())) text.push(node.data.trim());
  }
  return {text: text.join('\\n').slice(0, 4000), elements, scroll: scrollY};
}"""

DANGEROUS = re.compile(
    r"\b(delete|remove|destroy|erase|trash|deactivate|unsubscribe|pay|purchase|buy now|donate|"
    r"place( your)? order|(confirm|complete|submit) (order|payment|purchase)|"
    r"(close|cancel)( my)? (account|subscription))\b")


class Blocked(Exception):
    pass


def is_dangerous(text):
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)  # deleteAccount -> delete Account
    return bool(DANGEROUS.search(re.sub(r"[\W_]+", " ", words).lower()))


def host(url):
    return (urlsplit(url).hostname or "").removeprefix("www.")


class BrowserSession:
    """Owns one context. Use as a context manager so video and trace get saved."""

    def __init__(self, browser, url, run_dir):
        self.url, self.run_dir = url, run_dir
        self.host = host(url)
        self.console, self.network, self.notices = [], [], []
        self.blocked = ""
        self.elements = {}
        self.context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            record_video_dir=run_dir / "video",
            record_video_size={"width": 1280, "height": 800},
            service_workers="block",  # they would bypass request routing
            accept_downloads=False,
        )

    def __enter__(self):
        context = self.context
        try:
            context.set_default_timeout(5000)
            context.tracing.start(screenshots=True, snapshots=True)
            context.route("**/*", self._guard)
            context.on("console", lambda m: self.console.append(f"{m.type}: {m.text}"))
            context.on("weberror", lambda e: self.console.append(f"pageerror: {e.error}"))
            context.on("requestfailed", lambda r: self.network.append(
                f"FAILED {r.method} {r.url} {r.failure}"))
            context.on("response", lambda r: r.status >= 400 and self.network.append(
                f"{r.status} {r.request.method} {r.url}"))
            context.on("dialog", self._dialog)
            context.on("page", self._new_page)
            self.page = context.new_page()
            self.page.goto(self.url, timeout=30000)
            self._settle()
            if host(self.page.url) != self.host:
                raise Blocked(f"The start URL redirected to another domain: {self.page.url}")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.context.tracing.stop(path=self.run_dir / "trace.zip")
        finally:
            self.context.close()  # writes the video

    def _new_page(self, page):
        self.page = page  # follow links that open a new tab

    def _dialog(self, dialog):
        self.notices.append(f"{dialog.type}: {dialog.message}")
        dialog.dismiss()  # never confirm anything

    def _guard(self, route, request):
        if request.method == "DELETE":
            self.blocked = f"Blocked a DELETE request to {request.url}"
            return route.abort("aborted")
        if request.is_navigation_request() and host(request.url) != self.host:
            try:
                main = request.frame.parent_frame is None
            except PlaywrightError:  # new tab whose frame does not exist yet
                main = True
            if main:
                self.blocked = f"Blocked leaving the domain: {request.url}"
                return route.abort("aborted")
        route.continue_()

    def _settle(self):
        self.page.wait_for_timeout(300)
        try:
            self.page.wait_for_load_state("domcontentloaded")
            self.page.wait_for_load_state("networkidle", timeout=3000)
        except PlaywrightError:
            pass  # apps that poll never go idle

    def observe(self):
        if self.page.is_closed():
            self.page = self.context.pages[-1]
        seen = self.page.evaluate(OBSERVE_JS, True)
        self.elements = {e["id"]: e for e in seen["elements"]}
        notices, self.notices = self.notices, []
        return {"url": self.page.url, "notices": notices, **seen}

    def _snapshot(self):
        seen = self.page.evaluate(OBSERVE_JS, False)  # keep the numbers the model saw
        return self.page.url, seen["scroll"], seen["text"], [e["desc"] for e in seen["elements"]]

    def act(self, decision):
        action = decision["action"]
        element = None
        if action in ("click", "type"):
            element = self.elements.get(decision.get("element"))
            if element is None:
                raise ValueError(f"No element number {decision.get('element')} on screen.")
        self.blocked = ""
        before = self._snapshot() if action != "type" else None
        notices = len(self.notices)

        if action == "click":
            if is_dangerous(element["risk"]) or (element["payment"] and "submit" in element["desc"]):
                raise Blocked("Safety rule: this looks like it would pay for or delete something.")
            self.page.locator(f'[data-sr="{element["id"]}"]').click()
        elif action == "type":
            if element["cardField"]:
                raise Blocked("Safety rule: will not enter payment card details.")
            submit = decision.get("submit")
            if submit and (element["payment"] or is_dangerous(element["enterRisk"])):
                raise Blocked("Safety rule: pressing Enter here could pay for or delete something.")
            field = self.page.locator(f'[data-sr="{element["id"]}"]')
            if element["desc"].startswith("select"):
                field.select_option(label=decision["text"])
            else:
                field.fill(decision["text"])
            if submit:
                field.press("Enter")
        elif action == "scroll":
            self.page.mouse.move(640, 400)
            self.page.mouse.wheel(0, -600 if decision.get("direction") == "up" else 600)
        elif action == "back":
            self.page.go_back()
        else:
            raise ValueError(f"Unknown action: {action}")

        self._settle()
        if self.blocked:
            raise Blocked(self.blocked)
        if host(self.page.url) != self.host:  # e.g. a server redirect, or back to about:blank
            left = self.page.url
            if self.page.go_back() is None:
                self.page.goto(self.url)
            self._settle()
            raise Blocked(f"That left the app ({left}); returned.")
        if before and len(self.notices) == notices and self._snapshot() == before:
            raise RuntimeError("Nothing visibly changed.")
