"""Google Trends transport egress (2026-11-11). Open surfaces: the server's
own IP, a refused thread steps to the gateway exit
(config.GOOGLE_TRENDS_FALLBACK_EXIT), then residential. Explore surfaces:
the gateway exit (config.GOOGLE_TRENDS_EXPLORE_EXIT), a refused thread steps
to the sticky residential exit they always rode before. The box browser
comes last and never rides the gateway. Offline, no network.

    python -m pytest google_trends/test_fetch.py -q
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from google_trends import fetch as F  # noqa: E402
from scraper_utils.testing import hosted_only

RESI = "http://resi-us:1"
URL = "https://trends.google.com/trends/api/explore?hl=en-US"


class Resp:
    def __init__(self, status, text="{}"):
        self.status_code, self.text, self.url = status, text, URL


class Session:
    """What fetch._new_session() hands out, answering per exit from `plan`
    (exit -> a status, or an exception to raise)."""

    def __init__(self, exit, plan, seen):
        self.exit, self.plan, self.seen = exit, plan, seen

    def request(self, method, url, **kwargs):
        self.seen.append(self.exit)
        answer = self.plan[self.exit]
        answer = answer.pop(0) if isinstance(answer, list) else answer
        if isinstance(answer, Exception):
            raise answer
        return Resp(answer)

    get = lambda self, url, **kw: self.request("GET", url, **kw)    # noqa: E731

    def close(self):
        pass


@pytest.fixture
def ladder(monkeypatch):
    """(plan, seen): the exits' answers and the exit of every request sent."""
    plan, seen = {}, []
    for name, value in (("sessions", None), ("cooldowns", None), ("past_gateway", None)):
        monkeypatch.setattr(F._local, name, value, raising=False)
    monkeypatch.setattr(F, "_new_session", lambda proxy: Session(proxy, plan, seen))
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(F, "_box_fetch", lambda *a: seen.append("box") or "from-browser")
    monkeypatch.setattr(config, "residential_proxy", lambda c, states=None: f"http://resi-{c}:1")
    monkeypatch.setattr(config, "GOOGLE_TRENDS_MAX_ATTEMPTS", 4)
    monkeypatch.setattr(config, "GOOGLE_TRENDS_BROWSER_FALLBACK", True)
    monkeypatch.setattr(config, "GOOGLE_TRENDS_OPEN_PROXY_COUNTRY", None)
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_EXIT", "gateway")
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_PROXY_COUNTRY", "us")
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_CALLS_PER_EXIT", 30)
    monkeypatch.setattr(config, "GOOGLE_TRENDS_FALLBACK_EXIT", "gateway")
    monkeypatch.setattr(config, "GOOGLE_TRENDS_FALLBACK_PROXY_COUNTRY", "us")
    return plan, seen


def call(kind):
    return F.request("GET", URL, kind=kind, label="t", headers={})


@hosted_only
def test_defaults():
    assert config.GOOGLE_TRENDS_OPEN_PROXY_COUNTRY is None
    assert (config.GOOGLE_TRENDS_EXPLORE_EXIT, config.GOOGLE_TRENDS_EXPLORE_PROXY_COUNTRY) == ("gateway", "us")
    assert (config.GOOGLE_TRENDS_FALLBACK_EXIT, config.GOOGLE_TRENDS_FALLBACK_PROXY_COUNTRY) == ("gateway", "us")


@hosted_only
def test_exits_per_kind(ladder, monkeypatch):
    assert config.google_trends_exits("open") == ["direct", "gateway", "us"]
    assert [config.google_trends_exit_proxy("open", step) for step in (0, 1, 2, 3)] == [None, "gateway", RESI, RESI]
    assert config.google_trends_exits("explore") == ["gateway", "us"]
    assert [config.google_trends_exit_proxy("explore", step) for step in (0, 1, 2)] == ["gateway", RESI, RESI]
    # the box browser's exit: residential, in the request's country, never the gateway
    assert config.google_trends_fallback_proxy() == RESI and config.google_trends_fallback_proxy("de") == "http://resi-de:1"
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_EXIT", None)      # the exits before the gateway
    monkeypatch.setattr(config, "GOOGLE_TRENDS_FALLBACK_EXIT", None)
    assert config.google_trends_exits("explore") == ["us"] and config.google_trends_exit_proxy("explore") == RESI
    assert config.google_trends_exits("open") == ["direct", "us"]
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_PROXY_COUNTRY", None)     # dev: explore from the own IP
    assert config.google_trends_exits("explore") == ["direct"] and config.google_trends_exit_proxy("explore") is None
    monkeypatch.setattr(config, "GOOGLE_TRENDS_OPEN_PROXY_COUNTRY", "gateway")       # pinned: every open call
    assert config.google_trends_exits("open") == ["gateway"] and config.google_trends_exit_proxy("open", 1) == "gateway"


@hosted_only
def test_explore_rides_the_gateway_and_a_refusal_steps_to_residential(ladder):
    plan, seen = ladder
    plan.update({"gateway": 200, RESI: 200})
    for _ in range(3):
        assert call("explore") == "{}"
    assert seen == ["gateway"] * 3                              # no residential traffic while the gateway answers
    plan["gateway"] = 403
    assert call("explore") == "{}"
    assert seen[3:] == ["gateway", RESI]
    call("explore")                                         # the sticky residential exit for the cooldown
    assert seen[-1] == RESI and F._step("explore") == 1 and F._step("open") == 0
    F._local.cooldowns["explore"] = (1, time.time() - 1)    # cooldown over: the gateway again
    plan["gateway"] = 200
    call("explore")
    assert seen[-1] == "gateway"


@hosted_only
def test_the_first_429_of_a_cookie_less_gateway_session_is_the_nid_priming(ladder):
    plan, seen = ladder
    plan.update({"gateway": [429, 200, 200]})
    assert call("explore") == "{}" and call("explore") == "{}"
    assert seen == ["gateway"] * 3 and F._step("explore") == 0  # not a block: the same session retried once
    plan["gateway"] = [429]                                     # a 429 on a session that holds NID is one
    plan[RESI] = 200
    call("explore")
    assert seen[3:] == ["gateway", RESI]


@hosted_only
def test_explore_every_exit_refused_ends_in_the_box_browser(ladder):
    plan, seen = ladder
    plan.update({"gateway": 403, RESI: 403})
    assert call("explore") == "from-browser"
    assert seen == ["gateway", RESI, RESI, RESI, "box"]         # a fresh residential exit after each block


@hosted_only
def test_explore_last_attempt_of_a_call_the_gateway_keeps_failing_rides_residential(ladder):
    plan, seen = ladder
    plan.update({"gateway": [RuntimeError("GatewayError: gateway 504"), 502, 500, 200], RESI: 200})
    assert call("explore") == "{}"
    assert seen == ["gateway", "gateway", "gateway", RESI]
    assert call("explore") == "{}"                          # for that call only: no cooldown on the paid exit
    assert seen[-1] == "gateway" and F._step("explore") == 0
    plan.update({"gateway": [RuntimeError("GatewayError: gateway 504"), 502, 500, 200], RESI: 403})
    with pytest.raises(Exception):
        call("explore")                                     # the borrowed exit refused: no verdict on the gateway
    assert call("explore") == "{}" and seen[-1] == "gateway" and F._step("explore") == 0


@hosted_only
def test_explore_session_is_rebuilt_after_its_call_budget(ladder, monkeypatch):
    plan, seen = ladder
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_CALLS_PER_EXIT", 2)
    built = []
    monkeypatch.setattr(F, "_new_session", lambda proxy: built.append(proxy) or Session(proxy, plan, seen))
    plan.update({"gateway": 200})
    for _ in range(5):
        call("explore")
    assert built == ["gateway"] * 3


@hosted_only
def test_open_own_ip_then_the_gateway_then_residential(ladder):
    plan, seen = ladder
    plan.update({None: 429, "gateway": 200, RESI: 200})
    assert call("open") == "{}"
    assert seen == [None, "gateway"]
    assert F.page(URL, "t")[0] == "{}"                      # the Year in Search pages share the open session
    assert seen == [None, "gateway", "gateway"] and F._step("explore") == 0
    plan["gateway"] = 403
    call("open")
    assert seen[3:] == ["gateway", RESI] and F._step("open") == 2
    F._local.cooldowns["open"] = (2, time.time() - 1)       # cooldown over: the own IP again
    plan[None] = 200
    call("open")
    assert seen[-1] is None


@hosted_only
def test_without_the_gateway_knobs_the_old_exits(ladder, monkeypatch):
    plan, seen = ladder
    monkeypatch.setattr(config, "GOOGLE_TRENDS_EXPLORE_EXIT", None)
    monkeypatch.setattr(config, "GOOGLE_TRENDS_FALLBACK_EXIT", None)
    plan.update({None: [403, 200], RESI: [403, 200, 200]})
    assert call("explore") == "{}"
    assert seen == [RESI, RESI]                             # explore: residential, a fresh exit after a block
    del seen[:]
    assert call("open") == "{}"
    assert seen == [None, RESI]                             # open: own IP, then residential
