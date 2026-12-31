"""Playwright session: what is on screen, one action at a time, and the safety rules."""

import re
from collections import Counter
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from .outgoing import FLAGGED_JS, SUBMITTED_JS, WATCH_JS, Outgoing, carried

# What counts as text a user can read, shared by the observer and the recorder.
TEXT_JS = """  const inView = r => r.width > 1 && r.height > 1 && r.bottom > 0 && r.right > 0 &&
                      r.top < innerHeight && r.left < innerWidth;
  const shown = e => e.checkVisibility({opacityProperty: true, visibilityProperty: true});
  const range = document.createRange();
  const onScreen = (node, anywhere) => {  // a text node the user can actually read
    const parent = node.parentElement;
    if (!node.data.trim() || !shown(parent)) return false;
    const box = parent.getBoundingClientRect();  // 1px boxes are screen-reader-only text
    if (anywhere) return (box.width > 1 && box.height > 1) || getComputedStyle(parent).display === 'contents';
    range.selectNodeContents(node);
    return (inView(box) || getComputedStyle(parent).display === 'contents') && inView(range.getBoundingClientRect());
  };
  const textNodes = (root, anywhere) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), found = [];
    for (let node; (node = walker.nextNode());) if (onScreen(node, anywhere)) found.push(node);
    return found;
  };
"""

# ponytail: top document only; iframes and shadow DOM are not listed.
OBSERVE_JS = """(tag_elements) => {
""" + TEXT_JS + """  if (tag_elements)
    document.querySelectorAll('[data-sr]').forEach(e => e.removeAttribute('data-sr'));
  const short = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  const SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,label,[onclick],' +
              '[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=radio],' +
              '[role=option],[role=switch],[contenteditable=true]';

  const hit = (e, r) => {  // does a click in the middle of this box reach e?
    const top = document.elementFromPoint((Math.max(r.left, 0) + Math.min(r.right, innerWidth)) / 2,
                                          (Math.max(r.top, 0) + Math.min(r.bottom, innerHeight)) / 2);
    return top && (e === top || e.contains(top)) ? top : null;
  };
  const clickable = e => shown(e) && inView(e.getBoundingClientRect()) && !!hit(e, e.getBoundingClientRect());

  // Checkboxes, radios and switches are often transparent or hidden, with something else drawn instead.
  const CHECKABLE = 'input[type=checkbox],input[type=radio],[role=checkbox],[role=radio],[role=switch]';
  const draws = (e, box) => {  // does e paint something a user would take for the control at box?
    const r = e.getBoundingClientRect();
    if (!shown(e) || r.right <= box.left || r.left >= box.right || r.bottom <= box.top || r.top >= box.bottom)
      return false;
    const s = getComputedStyle(e);
    if (e.matches('svg,img,canvas') || s.backgroundImage !== 'none') return true;
    if (['::before', '::after'].some(p => !['none', 'normal'].includes(getComputedStyle(e, p).content))) return true;
    const small = Math.max(r.width, r.height) <= 3 * Math.max(box.width, box.height, 24);
    return small && (s.boxShadow !== 'none' || s.backgroundColor !== 'rgba(0, 0, 0, 0)' ||
                     (s.borderTopStyle !== 'none' && parseFloat(s.borderTopWidth) > 0));
  };
  const clickTarget = el => {  // what the user would click to use this control, or null
    if (clickable(el)) return el;
    const labels = [...(el.labels || [])];
    const box = el.getBoundingClientRect();
    // Transparent but in place: clickable if something is drawn there.
    if (el.checkVisibility({visibilityProperty: true}) && inView(box) &&
        (!el.parentElement || shown(el.parentElement))) {
      const top = hit(el, box);
      const near = [el.parentElement, ...el.parentElement.querySelectorAll('*')].filter(e => e !== el);
      if (top && near.some(e => draws(e, box))) return el;
    }
    // Not usable itself: a visible label stands in for it.
    return labels.find(l => clickable(l) && (l.innerText.trim() ||
      [l, ...l.querySelectorAll('*')].some(e => draws(e, l.getBoundingClientRect())))) || null;
  };

  const labelText = el => short([...(el.labels || [])].map(l => l.innerText).join(' '));
  const ownName = el => labelText(el) || short(el.getAttribute('aria-label') ||
      (el.getAttribute('aria-labelledby') || '').split(' ').map(i => document.getElementById(i)?.innerText || '').join(' ').trim() ||
      (el.matches('input') ? '' : el.innerText) || el.title);
  const checkables = [...document.querySelectorAll(CHECKABLE)];
  const names = new Map(checkables.map(el => [el, ownName(el)]));
  const proxies = new Map();  // click target -> control
  for (const el of checkables) {
    const target = clickTarget(el);
    if (target) proxies.set(target, el);
  }
  // Which item is it for? Needed when the name is missing, unseen or repeated.
  const context = el => {
    const name = names.get(el);
    const twins = checkables.filter(o => o !== el && names.get(o) === name);
    if (labelText(el) && !twins.length) return '';
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      if (twins.some(o => a.contains(o))) break;  // reached other items
      const text = short(a.innerText);
      if (text && text !== name) return text;
    }
    return '';
  };

  // The message that belongs to a field: what aria points at, else short text in its own wrapper.
  const NOT_MESSAGE = 'label,legend,button,a,select,option,textarea,script,style,h1,h2,h3,[contenteditable]';
  const FIELD = 'input:not([type=hidden]),select,textarea,button,[contenteditable=true],' + CHECKABLE;
  const messageText = (root, name, anywhere) => textNodes(root, anywhere)
    .filter(n => !n.parentElement.closest(NOT_MESSAGE))
    .map(n => n.data.replace(/\\s+/g, ' ').trim())
    .filter(t => t.length <= 120 && t !== name && t !== '*');
  const messageFor = (field, name, anywhere) => {
    const ids = ['aria-errormessage', 'aria-describedby']
      .flatMap(a => (field.getAttribute(a) || '').split(/\\s+/));
    let found = ids.map(i => i && document.getElementById(i)).filter(Boolean)
      .flatMap(e => messageText(e, name, anywhere));
    const sameGroup = o => o === field || (field.type === 'radio' && o.type === 'radio' && o.name === field.name);
    for (let a = field.parentElement, depth = 0; !found.length && a && depth < 3; a = a.parentElement, depth++) {
      if (a.matches('form,body,fieldset,main,table,tr,ul,ol') || [...a.querySelectorAll(FIELD)].some(o => !sameGroup(o))) break;
      found = messageText(a, name, anywhere);
    }
    return [...new Set(found)].map(t => t.slice(0, 200));
  };

  // An identity that survives renumbering, to compare a field's messages across a click.
  const keyOf = e => e ? (e.__srKey = e.__srKey || Math.random().toString(36).slice(2)) : null;
  const known = {};  // every rendered field's messages, on screen or not
  for (const f of document.querySelectorAll(FIELD)) {
    if (!f.matches('button') && (shown(f) || [...(f.labels || [])].some(shown)))
      known[keyOf(f)] = messageFor(f, checkables.includes(f) ? names.get(f) : '', true);
  }

  const elements = [];
  for (const el of document.querySelectorAll('body *')) {
    const pointer = getComputedStyle(el).cursor === 'pointer' &&
                    getComputedStyle(el.parentElement).cursor !== 'pointer';
    const control = proxies.get(el);  // set if clicking el works a checkbox or radio
    if (!control) {
      if (el.matches(CHECKABLE) || !(el.matches(SEL) || pointer) || !clickable(el)) continue;
    }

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
    if (control) {
      const kind = control.getAttribute('role') || control.type;
      const item = context(control);
      desc = `${control.tagName.toLowerCase()}[${kind}] "${names.get(control)}"` + (item ? ` in "${item}"` : '') +
             (control.checked || control.getAttribute('aria-checked') === 'true' ? ' (checked)' : ' (unchecked)');
    }
    if (tag === 'select') desc += ' options: ' + short([...el.options].map(o => o.text).join(' | '));
    if ((control || el).disabled) desc += ' (disabled)';

    const field = control || (el.matches(FIELD + ',[contenteditable]') && !el.matches('button') &&
                              !['submit', 'button', 'reset', 'image'].includes(type) ? el : null);
    let invalid = false, messages = [];
    if (field) {
      invalid = field.getAttribute('aria-invalid') === 'true' || field.matches(':user-invalid');  // only once the user would see it
      messages = messageFor(field, control ? names.get(control) : label);
    }

    // Extra strings the safety check reads but the model never sees.
    const form = el.form || el.closest('form');
    const submit = form && form.querySelector('button:not([type=button]):not([type=reset]),[type=submit]');
    const hidden = e => e ? [e.innerText, e.value, e.getAttribute('aria-label'), e.title, e.name,
        e.id, e.getAttribute('class'), e.getAttribute('href'), e.getAttribute('formaction')].join(' ') : '';
    const card = f => !!f && !!f.querySelector('[autocomplete^=cc-],[name*=card i],[name*=cvv i],[name*=cvc i]');
    const cardField = /^cc-/.test(el.autocomplete || '') || /card.?n|cvv|cvc/i.test(el.name + ' ' + el.id);

    const id = elements.length + 1;
    if (tag_elements) el.setAttribute('data-sr', id);
    const own = control || field;
    elements.push({id, desc, name: control ? names.get(control) : label,
      state: !own ? '' : control ? (control.checked || control.getAttribute('aria-checked') === 'true' ? 'checked' : 'unchecked')
             : (own.value ?? own.innerText).trim() ? 'filled' : 'empty',
      invalid, messages, field: keyOf(field), self: keyOf(el.control || field),
      risk: isField && !['submit', 'button'].includes(type) ? '' : hidden(el),
      enterRisk: form ? hidden(submit) + ' ' + (form.getAttribute('action') || '') : '',
      payment: card(form), cardField});
    if (elements.length >= 120) break;
  }

  const text = textNodes(document.body).map(n => n.data.trim());
  return {text: text.join('\\n').slice(0, 20000), elements, known, scroll: scrollY};
}"""

# Text that shows up after a click or Enter, even if it is gone before the next observation.
# Only text that was not rendered anywhere before counts, so scrolling adds nothing.
# ponytail: polled, so text shown for under 200ms, or on a page navigated to, can be missed.
RECORD_JS = """() => {
""" + TEXT_JS + """
  clearInterval(window.__srRec?.timer);
  const lines = anywhere => textNodes(document.body, anywhere)
    .filter(n => !n.parentElement.closest('textarea,[contenteditable],script,style'))
    .map(n => n.data.replace(/\\s+/g, ' ').trim().slice(0, 200));
  const before = new Set(lines(true)), seen = new Set();
  const look = () => { for (const t of lines(false)) if (!before.has(t) && seen.size < 50) seen.add(t); };
  window.__srRec = {timer: setInterval(look, 200), look, lines, seen};
}"""
# True if anything has appeared since recording began.
APPEARED_JS = "() => { window.__srRec?.look(); return !!window.__srRec?.seen.size; }"
# Stops recording; returns [text, gone] pairs.
STOP_JS = """() => {
  const r = window.__srRec;
  if (!r) return [];  // a new page: its text is in the observation
  r.look();
  clearInterval(r.timer);
  delete window.__srRec;
  const now = new Set(r.lines(true));
  return [...r.seen].map(t => [t, !now.has(t)]);
}"""
APPEARED_LIMIT = 10

# Resolves once scroll position and layout hold still, or after `limit` ms.
# Smooth scrolling is animated from script, so no load or network event ends it.
STILL_JS = """([quiet, limit]) => new Promise(done => {
  const state = () => {
    const root = document.documentElement;
    const boxes = [...document.querySelectorAll('h1,h2,h3,p,a,button,input,select,textarea,label,img')]
      .slice(0, 300).map(e => { const r = e.getBoundingClientRect();
                               return [r.x, r.y, r.width, r.height].map(Math.round).join(); });
    return [scrollX, scrollY, root.scrollWidth, root.scrollHeight, ...boxes].join(';');
  };
  const start = performance.now();
  let last = state(), since = start;
  const timer = setInterval(() => {
    const now = performance.now(), current = state();
    if (current !== last) { last = current; since = now; }
    if (now - since >= quiet || now - start >= limit) { clearInterval(timer); done(); }
  }, 100);
})"""
STILL_MS, STILL_LIMIT_MS = 400, 3000

DANGEROUS = re.compile(
    r"\b(delete|remove|destroy|erase|trash|deactivate|unsubscribe|pay|purchase|buy now|donate|"
    r"place( your)? order|(confirm|complete|submit) (order|payment|purchase)|"
    r"(close|cancel)( my)? (account|subscription))\b")


class Blocked(Exception):
    pass


def field_note(element, before):
    """`before` is the field's messages just before a click, or None."""
    old = element["messages"] if before is None else [m for m in element["messages"] if m in before]
    new = [] if before is None else [m for m in element["messages"] if m not in before]
    parts = ["[invalid]" if element["invalid"] else ""]
    for label, messages in (("message:", old), ("newly shown after your click:", new)):
        if messages:
            parts.append(f'{label} "{" ".join(messages)[:200]}"')
    return " ".join(filter(None, parts))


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
        self.last_text = None  # what the model was shown last time
        self.clicked = None  # (messages before the last click, clicked field)
        self.unsent = None  # page URL, if the last action's form sent nothing we saw
        self.typed_from = None  # where in the outgoing log the current typing began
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
            self.outgoing = Outgoing(context)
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
        try:
            self.page.evaluate(STILL_JS, [STILL_MS, STILL_LIMIT_MS])
        except PlaywrightError:
            pass  # a navigation replaced the page while we waited

    def observe(self):
        if self.page.is_closed():
            self.page = self.context.pages[-1]
        recorded = self.page.evaluate(STOP_JS)
        seen = self.page.evaluate(OBSERVE_JS, True)
        self.elements = {e["id"]: e for e in seen["elements"]}
        known, clicked_field = self.clicked or ({}, None)
        self.clicked = None
        appeared, field_messages = [], []
        for e in seen["elements"]:
            # Not for the clicked field itself: its help text may just be a focus effect.
            before = None if e["field"] == clicked_field else known.get(e["field"])
            e["note"] = field_note(e, before)
            if e["field"] and e["field"] == clicked_field:
                field_messages += e["messages"]  # so focus help text is not recorded below
            new = [] if before is None else [m for m in e["messages"] if m not in before]
            field_messages += new
            if new:  # kept in the action history, so it survives scrolling away
                appeared.append(f'under "{e["name"]}" ({e["state"]}): "{" ".join(new)[:200]}"')
        # Other new text, the vanished first. What a field already reports is not repeated.
        other = [(t, gone) for t, gone in recorded if not any(t in m for m in field_messages)]
        appeared += [f'"{t}"' + (" (gone now)" if gone else "")
                     for t, gone in sorted(other, key=lambda x: not x[1])[:APPEARED_LIMIT]]
        notices, self.notices = self.notices, []
        lines = seen["text"].split("\n")
        new = [] if self.last_text is None else list((Counter(lines) - self.last_text).elements())
        self.last_text = Counter(lines)
        return {"url": self.page.url, "notices": notices, "appeared": appeared, **seen,
                "text": seen["text"][:4000], "new_text": new[:30]}

    def screenshot(self):
        """PNG of what the window shows now."""
        return self.page.screenshot(animations="disabled")

    def _snapshot(self):
        seen = self.page.evaluate(OBSERVE_JS, False)  # keep the numbers the model saw
        state = [(e["desc"], e["invalid"], e["messages"]) for e in seen["elements"]]
        return (self.page.url, seen["scroll"], seen["text"], state), seen["known"]

    def _watch(self, element_id, before, known):
        start = len(self.outgoing.sent)
        form = self.page.evaluate(WATCH_JS, element_id)
        if form is None:
            return None
        if self.typed_from is not None:
            start = min(start, self.typed_from)
        return self.page, form, before, known, start, len(self.notices)

    def _check_sent(self, page, form, before, known, start, notices):
        """Set self.unsent if the form submitted, showed something new and sent nothing."""
        try:
            if page.is_closed() or not page.evaluate(SUBMITTED_JS):
                return
            self.typed_from = None
            if carried(form["values"], self.outgoing.sent[start:]) is not False:
                return
            # Look now: a thank-you message may vanish during the wait below.
            (_, _, text, _), known_now = self._snapshot()
            rejected = page.evaluate(FLAGGED_JS, form["keys"]) or any(
                set(known_now.get(key, [])) - set(known.get(key, [])) for key in form["keys"])
            page.wait_for_timeout(2000)  # some apps send a little later
            if carried(form["values"], self.outgoing.sent[start:]) is not False:
                return
            old_text = before[2]
            new_text = Counter(text.split("\n")) - Counter(old_text.split("\n"))
            if not rejected and (new_text or len(self.notices) > notices):
                self.unsent = before[0].split("?")[0].split("#")[0]  # a query may hold values
        except PlaywrightError:
            pass  # the page moved on while we looked; say nothing

    def act(self, decision):
        action = decision["action"]
        element = None
        if action in ("click", "type"):
            element = self.elements.get(decision.get("element"))
            if element is None:
                raise ValueError(f"No element number {decision.get('element')} on screen.")
        self.blocked = ""
        self.clicked = None
        self.unsent = None
        before, known = self._snapshot() if action != "type" else (None, {})
        notices = len(self.notices)
        watch = None  # set when this action may submit a form

        if action == "click":
            if is_dangerous(element["risk"]) or (element["payment"] and "submit" in element["desc"]):
                raise Blocked("Safety rule: this looks like it would pay for or delete something.")
            watch = self._watch(element["id"], before, known)
            self.page.evaluate(RECORD_JS)
            self.page.locator(f'[data-sr="{element["id"]}"]').click()
        elif action == "type":
            if element["cardField"]:
                raise Blocked("Safety rule: will not enter payment card details.")
            submit = decision.get("submit")
            if submit and (element["payment"] or is_dangerous(element["enterRisk"])):
                raise Blocked("Safety rule: pressing Enter here could pay for or delete something.")
            field = self.page.locator(f'[data-sr="{element["id"]}"]')
            if self.typed_from is None:  # data may leave while typing (autosave)
                self.typed_from = len(self.outgoing.sent)
            if element["desc"].startswith("select"):
                field.select_option(label=decision["text"])
            else:
                field.fill(decision["text"])
            if submit:
                watch = self._watch(element["id"], *self._snapshot())
                self.page.evaluate(RECORD_JS)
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
        if watch:
            self._check_sent(*watch)
        if (before and len(self.notices) == notices and self._snapshot()[0] == before
                and not self.page.evaluate(APPEARED_JS)):
            raise RuntimeError("Nothing visibly changed.")
        if action == "click":
            self.clicked = known, element["self"]
