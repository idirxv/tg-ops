import threading

import pytest
import requests
import responses

from bot.dockhand import DockhandClient, DockhandError, DockhandTimeout

BASE = "http://dockhand:3000"


@pytest.fixture
def client():
    return DockhandClient(BASE, "dh_test")


@responses.activate
def test_list_stacks_success_and_auth_header(client):
    responses.get(f"{BASE}/api/stacks", json=[{"name": "media"}])
    assert client.list_stacks() == [{"name": "media"}]
    assert responses.calls[0].request.headers["Authorization"] == "Bearer dh_test"


@responses.activate
def test_env_param_sent_when_configured():
    client = DockhandClient(BASE, "dh_test", env="prod")
    responses.get(f"{BASE}/api/stacks", json=[])
    client.list_stacks()
    assert "env=prod" in responses.calls[0].request.url


@responses.activate
def test_no_env_param_by_default(client):
    responses.get(f"{BASE}/api/stacks", json=[])
    client.list_stacks()
    assert "env=" not in responses.calls[0].request.url


@responses.activate
def test_actions_post_to_right_endpoints(client):
    for action in ("start", "stop", "restart"):
        responses.post(f"{BASE}/api/stacks/media/{action}", json={"success": True})
        client.stack_action("media", action)
    assert len(responses.calls) == 3


@responses.activate
def test_stack_name_is_url_quoted(client):
    responses.post(f"{BASE}/api/stacks/my%20stack/restart", json={"success": True})
    client.stack_action("my stack", "restart")


@responses.activate
def test_action_accepts_empty_body(client):
    """Only the status code carries the outcome; an empty 204 is success."""
    responses.post(f"{BASE}/api/stacks/media/stop", status=204, body="")
    client.stack_action("media", "stop")


@responses.activate
def test_401_raises_token_error(client):
    responses.get(f"{BASE}/api/stacks", status=401, json={})
    with pytest.raises(DockhandError, match="token"):
        client.list_stacks()


@responses.activate
def test_5xx_raises(client):
    responses.post(f"{BASE}/api/stacks/media/stop", status=500, json={})
    with pytest.raises(DockhandError, match="500"):
        client.stack_action("media", "stop")


@responses.activate
def test_connection_error_raises(client):
    responses.get(
        f"{BASE}/api/stacks", body=requests.exceptions.ConnectionError("boom")
    )
    with pytest.raises(DockhandError, match="unreachable"):
        client.list_stacks()


@responses.activate
def test_invalid_json_raises(client):
    responses.get(f"{BASE}/api/stacks", body="<html>login</html>")
    with pytest.raises(DockhandError, match="JSON"):
        client.list_stacks()


@responses.activate
def test_read_timeout_raises_timeout(client):
    """The request reached Dockhand: the action may still be running."""
    responses.post(
        f"{BASE}/api/stacks/media/restart", body=requests.exceptions.ReadTimeout()
    )
    with pytest.raises(DockhandTimeout, match="did not answer"):
        client.stack_action("media", "restart")


@responses.activate
def test_403_raises_permission_error(client):
    responses.post(f"{BASE}/api/stacks/media/stop", status=403, json={})
    with pytest.raises(DockhandError, match="403"):
        client.stack_action("media", "stop")


@responses.activate
def test_redirect_not_followed_and_raises_on_action(client):
    """A 302 to a login page must never turn into a 200 OK false success."""
    responses.post(
        f"{BASE}/api/stacks/media/stop",
        status=302,
        headers={"Location": f"{BASE}/login"},
    )
    with pytest.raises(DockhandError, match="redirect"):
        client.stack_action("media", "stop")
    assert len(responses.calls) == 1


@responses.activate
def test_redirect_raises_on_list(client):
    responses.get(
        f"{BASE}/api/stacks",
        status=301,
        headers={"Location": "https://other.example.com/api/stacks"},
    )
    with pytest.raises(DockhandError, match="redirect"):
        client.list_stacks()


def test_session_disables_trust_env_and_isolates_threads(client):
    sessions = []
    barrier = threading.Barrier(2)

    def grab():
        s = client._get_session()
        sessions.append(s)
        barrier.wait()

    t1 = threading.Thread(target=grab)
    t2 = threading.Thread(target=grab)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(sessions) == 2
    assert sessions[0] is not sessions[1]
    assert all(s.trust_env is False for s in sessions)
    client.close()
    assert client._sessions == []


@responses.activate
def test_connect_timeout_is_unreachable_not_timeout(client):
    """Nothing reached Dockhand, so nothing can be running."""
    responses.post(
        f"{BASE}/api/stacks/media/restart", body=requests.exceptions.ConnectTimeout()
    )
    with pytest.raises(DockhandError, match="unreachable") as exc:
        client.stack_action("media", "restart")
    assert not isinstance(exc.value, DockhandTimeout)
