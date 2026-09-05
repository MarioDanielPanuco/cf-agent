import base64

from cf_agent.bridge import parse_sse


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def test_parse_sse_events():
    raw = f"event: stdout\ndata: {b64('hi\n')}\n\nevent: exit\ndata: {{\"exit_code\":0}}\n\n"
    evs = list(parse_sse(raw.splitlines()))
    assert evs == [("stdout", b64("hi\n")), ("exit", '{"exit_code":0}')]


def test_parse_sse_trailing_without_blank():
    evs = list(parse_sse(["event: error", "data: boom"]))
    assert evs == [("error", "boom")]
