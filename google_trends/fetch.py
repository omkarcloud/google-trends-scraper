"""Google Trends transport: plain curl_cffi with Chrome TLS, a headful
patchright in-page fetch as the last resort. Validated 2026-09-24..26.

Upstreams
---------
  OPEN (no cookie, no token, never rate limited in testing; direct egress)
    POST trends.google.com/_/TrendsUi/data/batchexecute?rpcids=<id,…>
         f.req=[[["<rpc>","<json args>",null,"<tag>"],…]]  + x-same-domain: 1
           i0OFE  [null,null,<geo>,<articles per trend>,<hl>,<hours>,1]
                  -> [null, [trend, …]]  (trending now; null for an unknown geo)
           w4opAf [[[news id, lang, geo], …], <n ≤ 30>]  -> [[article, …]]
           DqDTgb [<hl>, 1, 0]  -> trending countries + their subregions
           wAgrOe [<geo>, <hl>]  -> [<geo name>]
    GET  trends.withgoogle.com/[<lang>/]year-in-search/<year>/[<cc>/]
         (trends.google.com/trends/yis/... redirects there) — server HTML.

  EXPLORE (need an NID cookie + an IP that is not captcha'd; since 2026-11-11
  through the shared gateway exit, a fresh gateway address per request, with the
  residential exit behind it — the numbers are in config.py)
    GET  /trends/api/explore?hl&tz&req={comparisonItem, category, property}
           -> widgets, each with a `request` and a `token` bound to it
    GET  /trends/api/widgetdata/multiline|multirange|comparedgeo|relatedsearches
           ?hl&tz&req=<widget request>&token=<widget token>
    GET  /trends/api/autocomplete/<query>?hl
    GET  /trends/api/explore/pickers/geo|category?hl
    Every body starts with the `)]}'` anti-XSSI prefix. The FIRST call of a
    cookie-less session answers 429 and sets NID; the retry then passes
    (through the gateway too: the NID one gateway address was given is honoured
    from the next ones). A 429 on a session that already holds NID is
    Google's /sorry captcha for that IP — the session moves one step down
    (the gateway -> a fresh residential exit).

Escalation per call (config.GOOGLE_TRENDS_*): the thread's session -> after
a block the thread moves one step down its kind's exits
(config.google_trends_exits: open = own IP -> the gateway exit ->
residential; explore = the gateway exit -> residential) for
GOOGLE_TRENDS_DIRECT_COOLDOWN seconds, a fresh exit after every block on
the last step; a call the gateway keeps failing without a refusal (the
gateway's own errors) makes its last attempt on the residential exit ->
after GOOGLE_TRENDS_MAX_ATTEMPTS blocked attempts, one headful patchright
Chrome on a fresh residential exit (never the gateway) replays the call as
an in-page fetch from trends.google.com.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  TrendsUpstreamError  transport failure / 5xx / unparseable body  -> 502
  TrendsBlocked        403 / 429 / captcha                         -> 502
  TrendsBadRequest     Google rejected the parameters (HTTP 400)   -> 400
  TrendsNotFound       unknown geo / year / no data                -> 404
"""
import json
import fastjson
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import browser_client  # noqa: E402
import config  # noqa: E402
import egress  # noqa: E402
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError  # noqa: E402
from scraper_utils import debug, fanout

SITE = "https://trends.google.com"
SITE_KEY = "google-trends"           # recipe name on the browser box
YIS_SITE = "https://trends.withgoogle.com"
BATCH_PATH = "/_/TrendsUi/data/batchexecute"
IMPERSONATE = "chrome"
TIMEOUT = 30
PAGE_TIMEOUT = 45
XSSI_PREFIX = ")]}'"
FANOUT_WORKERS = 4

PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": egress.site_accept_language("google-trends"),
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "upgrade-insecure-requests": "1",
}
API_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": egress.site_accept_language("google-trends"),
    "referer": f"{SITE}/trends/explore",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}
BATCH_HEADERS = {
    "accept": "*/*",
    "accept-language": egress.site_accept_language("google-trends"),
    "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
    "origin": SITE,
    "referer": f"{SITE}/trending",
    "x-same-domain": "1",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}


class TrendsUpstreamError(UpstreamError):
    """Transport failure, 5xx or an unparseable body — retryable."""


class TrendsBlocked(TrendsUpstreamError, Blocked):
    """403 / 429 / captcha — retryable on a fresh exit."""


class TrendsBadRequest(BadRequest):
    """Google rejected the parameters — never retried."""


class TrendsNotFound(NotFound):
    """Unknown geo / year, or no data for the request — never retried."""


def dump_debug(name, text):
    """Write a raw body to $GOOGLE_TRENDS_DEBUG_DIR/<name>.txt."""
    debug.dump("GOOGLE_TRENDS_DEBUG_DIR", name, text, render=repr)


# ---- curl sessions ---------------------------------------------------------------------------
# One session per worker thread and kind (a curl handle must not be shared
# across threads; egress.new_session: curl_cffi, or the gateway exit's
# look-alike). Each kind walks its own exits (config.google_trends_exits):
#   "open"     the server's own IP; after a block the thread moves down to
#              the gateway exit, then a residential exit, for
#              GOOGLE_TRENDS_DIRECT_COOLDOWN seconds
#   "explore"  the gateway exit; after a block a sticky residential exit for
#              the cooldown. Any explore session is rebuilt after
#              GOOGLE_TRENDS_EXPLORE_CALLS_PER_EXIT calls or on any block; it
#              keeps the NID cookie the explore API needs
_local = threading.local()


def _sessions():
    store = getattr(_local, "sessions", None)
    if store is None:
        store = _local.sessions = {}
    return store


def _new_session(proxy):
    return egress.new_session(proxy, impersonate=IMPERSONATE)     # None, a proxy URL, or the gateway exit ("gateway")


def _cooldowns():
    """{kind: (step, until)}: the step a blocked kind rides and until when."""
    store = getattr(_local, "cooldowns", None)
    if store is None:
        store = _local.cooldowns = {}
    return store


def _gateway_step(kind, step):
    """True when step `step` of the kind's exits is the gateway exit with
    another exit configured behind it."""
    exits = config.google_trends_exits(kind)
    return step + 1 < len(exits) and bool(config.gateway_exit(exits[step]))


def _step(kind):
    """The index in config.google_trends_exits(kind) this thread's `kind`
    session rides now: 0, or the step a block moved it to while that
    cooldown runs; one step past the gateway for the last attempt of a call
    the gateway keeps failing (_retry_fresh)."""
    step, until = _cooldowns().get(kind, (0, 0))
    if until <= time.time():
        step = 0
    if getattr(_local, "past_gateway", None) == kind and _gateway_step(kind, step):
        step += 1
    return step


def _session(kind):
    store = _sessions()
    entry = store.get(kind)
    step = _step(kind)
    if entry is not None and entry["step"] != step:
        _drop_session(kind)
        entry = None
    if kind != "open":
        budget = max(1, int(config.GOOGLE_TRENDS_EXPLORE_CALLS_PER_EXIT or 1))
        if entry is not None and entry["used"] >= budget:
            _drop_session(kind)
            entry = None
    if entry is None:
        entry = store[kind] = {"session": _new_session(config.google_trends_exit_proxy(kind, step)), "used": 0,
                               "step": step}
    entry["used"] += 1
    return entry["session"]


def _drop_session(kind):
    entry = _sessions().pop(kind, None)
    if entry is not None:
        try:
            entry["session"].close()
        except Exception:
            pass


def _on_blocked(kind):
    """The current exit was refused: the kind's sessions move one step down
    its exits for a while (open: own IP -> the gateway exit -> residential;
    explore: the gateway exit -> residential); on the last step, or with no
    step behind, just a fresh session (a fresh sticky exit)."""
    exits = config.google_trends_exits(kind)
    if getattr(_local, "past_gateway", None) == kind:
        # the refused exit was the one borrowed behind the gateway for this
        # call's last attempt (_retry_fresh): no verdict on the gateway, the
        # kind keeps its own step and cooldown
        _drop_session(kind)
        return
    step = min(_step(kind) + 1, len(exits) - 1)
    if step:
        if any(config.gateway_exit(e) for e in exits):     # how often each step is refused is the number to watch
            print(f"google-trends: {kind} exit refused, thread on step {step} ({exits[step]}) "
                  f"for {config.GOOGLE_TRENDS_DIRECT_COOLDOWN} s")
        _cooldowns()[kind] = (step, time.time() + config.GOOGLE_TRENDS_DIRECT_COOLDOWN)
    _drop_session(kind)


def _retry_fresh(kind, attempt, attempts):
    """A transport failure / 5xx, not a refusal: the retry rides a fresh
    session. While the kind is on the gateway exit the LAST attempt of the
    call rides the exit behind it (residential), for that call only: the
    gateway's own errors (its throttle, its 29 s timeout) are no verdict on
    the exit, so they must not park the thread on the paid proxy."""
    if attempt + 1 == attempts and _gateway_step(kind, _step(kind)):
        _local.past_gateway = kind
    _drop_session(kind)


# ---- classification --------------------------------------------------------------------------

def _is_sorry(status, url, text):
    return "/sorry/" in (url or "") or (status in (200, 429) and "unusual traffic" in (text or "")[:8000])


def _classify(status, url, text, label):
    """Raise the failure a response represents, or return its text."""
    if status in (403, 429) or _is_sorry(status, url, text):
        dump_debug(f"blocked_{label}", text)
        raise TrendsBlocked(f"HTTP {status} on {label}")
    if status == 400:
        raise TrendsBadRequest(f"{label}: Google Trends rejected the request")
    if status == 404:
        raise TrendsNotFound(f"{label}: not found")
    if status != 200:
        # 401 = the widget token did not match its request (re-explore);
        # 5xx = transient upstream failure
        raise TrendsUpstreamError(f"HTTP {status} on {label}")
    return text


def _curl(method, url, kind, label, headers, timeout, body=None):
    sess = _session(kind)
    try:
        resp = sess.request(method, url, headers=headers, data=body, timeout=timeout, allow_redirects=True)
    except Exception as e:
        raise TrendsUpstreamError(f"{label}: request failed: {type(e).__name__}: {e}")
    status, text, final = resp.status_code, resp.text or "", str(resp.url or url)
    if kind == "explore" and status == 429 and not _is_sorry(status, final, text) and not getattr(sess, "_gt_primed", False):
        # A cookie-less session: this 429 SET the NID cookie; the retry passes.
        sess._gt_primed = True
        try:
            resp = sess.request(method, url, headers=headers, data=body, timeout=timeout, allow_redirects=True)
        except Exception as e:
            raise TrendsUpstreamError(f"{label}: request failed: {type(e).__name__}: {e}")
        status, text, final = resp.status_code, resp.text or "", str(resp.url or url)
    sess._gt_primed = True
    return _classify(status, final, text, label)


# ---- browser fallback (on the browser box) ---------------------------------------------------

# One sticky US residential exit for the box's parked trends.google.com page; the
# token-less calls replay as in-page fetches there (recipes/google_trends.py).
# A refusal (403/429/sorry) burns the exit: the box closes that browser and
# the next fallback call starts on a fresh one. Chrome left GKE 2026-10-22.
# Sticky residential exits per parked box browser (browser_client.ExitPool:
# the box keys its browser by the proxy URL; rotate only the exit a call
# failed on). INPAGE_BROWSER_SLOTS browsers per geo are the share; the pool
# offers share x BROWSER_BURST_FACTOR candidates and the box picks an idle
# one or opens another while it has headroom (2026-11-04).
class _GeoExits(browser_client.ExitPool):
    """One sticky-exit family per request geo (the pool key): a geo=DE call
    rides a German exit, so the box browser announces de-DE and a Berlin
    clock (owner decision 2026-10-29); "" = the configured default."""
    def _mint_for(self, key):
        return config.google_trends_fallback_proxy(key or None)


_EXITS = _GeoExits(SITE_KEY, lambda: config.google_trends_fallback_proxy(),
                   size=lambda: config.INPAGE_BROWSER_SLOTS, burst=True)
# `"geo":"XX"` as it appears in a request, also JSON-escaped (\"geo\":\"XX\")
# inside a batchexecute f.req string.
_GEO_RE = re.compile(r'\\?"geo\\?"\s*:\s*\\?"([A-Za-z]{2})(?:-[A-Za-z0-9-]+)?\\?"')
# trending.py: the position of the geo in the args of the batchexecute rpcs
_BATCH_GEO_ARG = {"i0OFE": 2, "wAgrOe": 0}


def _geo_in(value):
    """The first geo named inside a decoded request: a `"geo": "DE"` (the
    explore req) or a `"geo": {"country": "DE"}` (a widgetdata req), at
    any depth; "" when none."""
    if isinstance(value, dict):
        geo = value.get("geo")
        if isinstance(geo, dict):
            geo = geo.get("country")
        if isinstance(geo, str) and geo:
            return geo
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            geo = _geo_in(item)
            if geo:
                return geo
    return ""


def _batch_geo(body):
    """The geo of a batchexecute body (f.req=[[[rpcid, "<json args>", …], …]]):
    the rpc's known geo position (_BATCH_GEO_ARG), else a geo named inside
    its args; "" when none."""
    try:
        f_req = fastjson.loads((parse_qs(body).get("f.req") or [""])[0] or "null")
        for rpc in (f_req or [[]])[0] or []:
            args = fastjson.loads(rpc[1] or "null")
            pos = _BATCH_GEO_ARG.get(rpc[0])
            geo = args[pos] if pos is not None and isinstance(args, list) and len(args) > pos else None
            geo = geo if isinstance(geo, str) and geo else _geo_in(args)
            if geo:
                return geo
    except Exception:
        pass
    return ""


def _request_country(url, body):
    """The country of a Trends call: its `geo` query param, else the geo
    inside its `req` (explore / widgetdata) or its batchexecute f.req
    (trending: a positional arg); "" when none or US (the default exit)."""
    try:
        query = parse_qs(urlsplit(url).query)
    except Exception:
        query = {}
    geo = (query.get("geo") or [""])[0]
    if not geo:
        try:
            geo = _geo_in(fastjson.loads((query.get("req") or [""])[0] or "null"))
        except ValueError:
            geo = ""
    if not geo and isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    if not geo and isinstance(body, str):
        geo = _batch_geo(body)
    if not geo:
        m = _GEO_RE.search(unquote(url)) or (_GEO_RE.search(unquote(body)) if isinstance(body, str) else None)
        geo = m.group(1) if m else ""
    cc = geo.split("-")[0].strip().lower()
    return cc if len(cc) == 2 and cc != "us" else ""


def _box_fetch(method, url, headers, body, label):
    """Replay one blocked call on the box's parked page -> text (classified)."""
    key = _request_country(url, body)
    try:
        _proxy, res = _EXITS.fetch_any(SITE_KEY, key, url=url, method=method, headers=headers or {}, body=body)
    except browser_client.BoxRefused as e:
        _EXITS.rotate(e.proxy, key)              # only the exit the box was using
        raise TrendsBlocked(f"{label}: refused in the box browser: {e}") from e
    except browser_client.BoxUnavailable as e:
        raise TrendsUpstreamError(f"{label}: browser box unavailable: {e}") from e
    status = int(res.get("status") or 0)
    return _classify(status, res.get("final_url") or "", res.get("body") or "", label)


# ---- requests with the escalation ladder -----------------------------------------------------

def request(method, url, *, kind, label, headers, timeout=TIMEOUT, body=None, browser=True):
    """One call -> response text. Every block moves the thread to a fresh
    exit; after GOOGLE_TRENDS_MAX_ATTEMPTS blocked attempts the headful
    browser replays it (when `browser`)."""
    attempts = max(1, int(config.GOOGLE_TRENDS_MAX_ATTEMPTS))
    last, blocked_only = None, True
    _local.past_gateway = None        # a new call starts on the thread's own step again
    for attempt in range(1, attempts + 1):
        try:
            return _curl(method, url, kind, label, headers, timeout, body)
        except (TrendsBadRequest, TrendsNotFound):
            raise
        except TrendsBlocked as e:
            last = e
            _on_blocked(kind)
        except TrendsUpstreamError as e:
            last, blocked_only = e, False
            _retry_fresh(kind, attempt, attempts)
        if attempt < attempts:
            time.sleep(min(config.RETRY_BACKOFF * attempt * 0.5, 3))
    if browser and blocked_only and config.GOOGLE_TRENDS_BROWSER_FALLBACK:
        print(f"google-trends: every curl attempt on {label} was blocked; replaying it in a browser")
        return _box_fetch(method, url, headers, body, label)
    raise last


def strip_xssi(text):
    """Drop Google's `)]}'` anti-XSSI prefix (and the comma/newline after it)."""
    text = (text or "").lstrip()
    if text.startswith(XSSI_PREFIX):
        text = text[len(XSSI_PREFIX):].lstrip(",\n\r ")
    return text


def parse_json(text, label):
    try:
        return fastjson.loads(strip_xssi(text))
    except ValueError:
        dump_debug(f"badjson_{label}", text)
        raise TrendsUpstreamError(f"{label}: could not parse the JSON body")


def api(path, params, label):
    """GET one /trends/api/* endpoint on an explore session -> parsed JSON."""
    url = f"{SITE}{path}?{urlencode(params)}"
    return parse_json(request("GET", url, kind="explore", label=label, headers=API_HEADERS), label)


def page(url, label):
    """GET one server-rendered page (open session) -> (html, final url)."""
    holder = {}

    def once():
        sess = _session("open")
        try:
            resp = sess.get(url, headers=PAGE_HEADERS, timeout=PAGE_TIMEOUT, allow_redirects=True)
        except Exception as e:
            raise TrendsUpstreamError(f"{label}: request failed: {type(e).__name__}: {e}")
        holder["url"] = str(resp.url or url)
        return _classify(resp.status_code, holder["url"], resp.text or "", label)

    attempts = max(1, int(config.GOOGLE_TRENDS_MAX_ATTEMPTS))
    last = None
    _local.past_gateway = None        # a new call starts on the thread's own step again
    for attempt in range(1, attempts + 1):
        try:
            return once(), holder.get("url") or url
        except (TrendsBadRequest, TrendsNotFound):
            raise
        except TrendsBlocked as e:
            last = e
            _on_blocked("open")
        except TrendsUpstreamError as e:
            last = e
            _retry_fresh("open", attempt, attempts)
        if attempt < attempts:
            time.sleep(min(config.RETRY_BACKOFF * attempt * 0.5, 3))
    raise last


# ---- batchexecute ----------------------------------------------------------------------------

def decode_batch(text, label="batchexecute"):
    """A batchexecute body -> {tag: (rpcid, data | None, error code | None)}.
    Handles the plain `)]}'` JSON form and the `rt=c` chunked form."""
    body = strip_xssi(text)
    chunks = []
    try:
        chunks.append(fastjson.loads(body))
    except ValueError:
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("[["):
                try:
                    chunks.append(fastjson.loads(line))
                except ValueError:
                    continue
    out = {}
    for chunk in chunks:
        for item in chunk if isinstance(chunk, list) else []:
            if not (isinstance(item, list) and len(item) >= 3 and item[0] == "wrb.fr"):
                continue
            rpcid, payload = item[1], item[2]
            tag = str(item[6]) if len(item) > 6 and item[6] is not None else "generic"
            code = item[5][0] if len(item) > 5 and isinstance(item[5], list) and item[5] else None
            data = None
            if isinstance(payload, str):
                try:
                    data = fastjson.loads(payload)
                except ValueError:
                    dump_debug(f"badjson_{label}_{rpcid}", payload)
                    code = code or "unparseable"
            out[tag] = (rpcid, data, code)
    if not out:
        dump_debug(f"nodata_{label}", text)
        raise TrendsUpstreamError(f"{label}: no rpc payload in the response")
    return out


def batch(calls, *, language="en-US", label=None):
    """Run several rpcs in ONE POST: [(rpcid, args), …] -> [data | None, …]
    aligned with `calls`. An rpc answered with an error code (or null) yields
    None — the caller decides whether that means "not found"."""
    if not calls:
        return []
    label = label or "+".join(dict.fromkeys(c[0] for c in calls))
    f_req = [[rpcid, json.dumps(args, separators=(",", ":"), ensure_ascii=False), None, str(i + 1)]
             for i, (rpcid, args) in enumerate(calls)]
    params = {"rpcids": ",".join(dict.fromkeys(c[0] for c in calls)), "source-path": "/trending",
              "hl": language or "en-US"}
    body = urlencode({"f.req": json.dumps([f_req], separators=(",", ":"), ensure_ascii=False)})
    text = request("POST", f"{SITE}{BATCH_PATH}?{urlencode(params)}", kind="open", label=label,
                   headers=BATCH_HEADERS, timeout=PAGE_TIMEOUT, body=body)
    replies = decode_batch(text, label)
    out = []
    for i, (rpcid, _args) in enumerate(calls):
        reply = replies.get(str(i + 1))
        if reply is None and len(calls) == 1:
            reply = next(iter(replies.values()))
        out.append(reply[1] if reply and reply[2] is None else None)
    return out


# ---- memo + fan-out --------------------------------------------------------------------------
# Reference datasets (geo / category pickers, trending geos, the 7-day
# trending list a news lookup searches) are shared by many requests; the memo
# keeps one fetch per process for a while, the response cache shares it
# across pods.
_memo = OrderedDict()
_memo_lock = threading.Lock()
MEMO_MAX = 128


def memoized(key, fn, ttl):
    now = time.monotonic()
    with _memo_lock:
        hit = _memo.get(key)
        if hit and now - hit[0] < ttl:
            _memo.move_to_end(key)
            return hit[1]
    value = fn()
    with _memo_lock:
        _memo[key] = (now, value)
        _memo.move_to_end(key)
        while len(_memo) > MEMO_MAX:
            _memo.popitem(last=False)
    return value


def cached_call(namespace, data, fn, ttl):
    """fn(**data) through the scrapers service's response cache (cache.py);
    run standalone (no cache module) the call is simply made."""
    try:
        from cache import cached_call as service_cached_call
    except ImportError:
        return fn(**data)
    return service_cached_call(namespace, data, fn, ttl)


def dataset(name, params, build, ttl):
    """A whole reference dataset: in-process memo, then the response cache
    (shared across pods), then build()."""
    seconds = ttl.total_seconds() if hasattr(ttl, "total_seconds") else float(ttl)
    key = (name, json.dumps(params, sort_keys=True))
    return memoized(key, lambda: cached_call(f"google-trends.dataset.{name}", params, lambda **_: build(), ttl),
                    ttl=min(seconds, 3600))


def run_parallel(fns, workers=FANOUT_WORKERS):
    """Run zero-arg callables concurrently, results in order; exceptions propagate."""
    return fanout.per_call_map(fns, workers)
