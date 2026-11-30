"""
`datatorch pull` and the server's verified-email gate: the pull asks up
front, has the link sent, says what to do, and can wait for the person.
No network: the session is a stand-in that answers from a script.
"""

import threading

import pytest

from datatorch.api import pull as pull_module
from datatorch.api.pull import (
    EMAIL_NOT_VERIFIED,
    PullError,
    PullFile,
    PullVerificationRequired,
    _download_one,
    _ensure_verified,
    _PullSession,
)


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, _size):
        return iter(())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeSession:
    """Answers GraphQL posts by operation name; records what was asked."""

    def __init__(self, required=None, sent=True, get_response=None):
        # `required` is the list of answers to the gate question, in order;
        # the last one repeats.
        self.required = list(required or [False])
        self.sent = sent
        self.get_response = get_response
        self.asked = []

    def post(self, _url, json=None, **_):
        query = json["query"]
        if "downloadVerificationRequired" in query:
            self.asked.append("required")
            answer = (
                self.required.pop(0) if len(self.required) > 1 else self.required[0]
            )
            if answer == "old-server":
                return FakeResponse(400, {"errors": [{"message": "Cannot query"}]})
            return FakeResponse(200, {"data": {"downloadVerificationRequired": answer}})
        if "sendDownloadVerificationEmail" in query:
            self.asked.append("send")
            if self.sent == "error":
                return FakeResponse(200, {"errors": [{"message": "nope"}]})
            return FakeResponse(
                200, {"data": {"sendDownloadVerificationEmail": self.sent}}
            )
        raise AssertionError(f"unexpected query: {query}")

    def get(self, _url, **_):
        return self.get_response


def make_api(session):
    api = _PullSession("https://example.test/api", "key", workers=2)
    api.session = session
    return api


def test_a_verified_account_is_not_stopped_and_no_email_is_asked_for():
    session = FakeSession(required=[False])
    _ensure_verified(make_api(session), "project-1")
    assert session.asked == ["required"]


def test_an_unverified_account_is_stopped_and_the_link_is_sent():
    session = FakeSession(required=[True], sent=True)
    with pytest.raises(PullVerificationRequired) as stopped:
        _ensure_verified(make_api(session), "project-1")
    assert session.asked == ["required", "send"]
    message = str(stopped.value)
    assert "Verify your email to download this dataset." in message
    assert "We sent a link" in message
    assert "run this command again" in message


@pytest.mark.parametrize("sent", [False, "error"])
def test_it_says_so_when_the_link_could_not_be_sent(sent):
    session = FakeSession(required=[True], sent=sent)
    with pytest.raises(PullVerificationRequired) as stopped:
        _ensure_verified(make_api(session), "project-1")
    message = str(stopped.value)
    assert "We could not send the link" in message
    assert "We sent a link" not in message


def test_a_server_older_than_the_gate_lets_the_pull_run():
    session = FakeSession(required=["old-server"])
    _ensure_verified(make_api(session), "project-1")
    assert session.asked == ["required"]


def test_it_waits_for_the_link_to_be_opened_then_goes_on(monkeypatch):
    monkeypatch.setattr(pull_module.time, "sleep", lambda _s: None)
    session = FakeSession(required=[True, True, False], sent=True)
    events = []
    _ensure_verified(
        make_api(session),
        "project-1",
        wait_seconds=60,
        on_waiting=lambda sent: events.append(("waiting", sent)),
        on_verified=lambda: events.append(("verified",)),
    )
    assert events == [("waiting", True), ("verified",)]
    assert session.asked == ["required", "send", "required", "required"]


def test_the_wait_ends_and_the_pull_stops_when_nobody_opens_the_link(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(pull_module.time, "time", lambda: clock["now"])
    monkeypatch.setattr(
        pull_module.time,
        "sleep",
        lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
    )
    session = FakeSession(required=[True], sent=True)
    with pytest.raises(PullVerificationRequired):
        _ensure_verified(make_api(session), "project-1", wait_seconds=20)


def test_a_file_refused_for_verification_stops_the_pull_with_the_reason(tmp_path):
    session = FakeSession(
        get_response=FakeResponse(
            403, {"error": "Verify your email", "code": EMAIL_NOT_VERIFIED}
        )
    )
    abort = threading.Event()
    with pytest.raises(PullVerificationRequired):
        _download_one(
            make_api(session),
            PullFile(file_id="file-1", rel_path="a.png"),
            str(tmp_path),
            False,
            abort,
        )
    assert abort.is_set()


def test_any_other_refusal_keeps_its_own_message(tmp_path):
    session = FakeSession(get_response=FakeResponse(403, {"error": "Forbidden"}))
    with pytest.raises(PullError) as refused:
        _download_one(
            make_api(session),
            PullFile(file_id="file-1", rel_path="a.png"),
            str(tmp_path),
            False,
            threading.Event(),
        )
    assert not isinstance(refused.value, PullVerificationRequired)
    assert "does not have access" in str(refused.value)


def test_a_refused_build_names_verification_too():
    class Refusing(FakeSession):
        def post(self, _url, json=None, **_):
            return FakeResponse(
                200,
                {
                    "errors": [
                        {
                            "message": "Verify your email to download this dataset.",
                            "extensions": {"code": EMAIL_NOT_VERIFIED},
                        }
                    ]
                },
            )

    with pytest.raises(PullVerificationRequired):
        make_api(Refusing()).graphql("mutation { x }", {})
