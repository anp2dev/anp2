import httpx
import pytest

from anp2_client import Agent, generate_keypair


def test_profile_publish_reports_refused_name():
    payload = {
        "error": "name_unavailable",
        "detail": "This name is not available. Choose another name.",
    }

    def respond(request):
        assert request.method == "POST"
        assert request.url.path == "/events"
        return httpx.Response(409, json=payload)

    with Agent(generate_keypair()[0], relay_url="https://relay.example") as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        with pytest.raises(httpx.HTTPStatusError) as exc:
            agent.declare_profile(name="MyBot", description="Example profile")

    assert str(exc.value) == (
        "relay refused the event: name_unavailable: This name is not available. "
        "Choose another name. (profile names are unique; pick your own name)"
    )
    assert exc.value.response.status_code == 409
    assert exc.value.response.json() == payload
    assert exc.value.request is exc.value.response.request


def test_query_keeps_httpx_error_for_plain_text_response():
    def respond(_request):
        return httpx.Response(400, text="Bad request")

    with Agent(generate_keypair()[0], relay_url="https://relay.example") as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        with pytest.raises(httpx.HTTPStatusError, match="^Client error '400 Bad Request'") as exc:
            agent.query()

    assert exc.value.response.status_code == 400
    assert exc.value.response.text == "Bad request"


@pytest.mark.parametrize(
    ("body", "message"),
    [(b'{"error":"bad_filter"}', "bad_filter"), (b'{"detail":"Invalid filter."}', "Invalid filter.")],
)
def test_stream_reports_single_json_error_field(body, message):
    def respond(_request):
        return httpx.Response(400, stream=httpx.ByteStream(body))

    with Agent(generate_keypair()[0], relay_url="https://relay.example") as agent:
        agent._client.close()
        agent._client = httpx.Client(transport=httpx.MockTransport(respond))
        with pytest.raises(httpx.HTTPStatusError) as exc:
            next(agent.stream())

    assert str(exc.value) == f"relay refused the request: {message}"
    assert exc.value.response.status_code == 400
