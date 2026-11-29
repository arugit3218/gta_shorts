"""The API judge loop, with a fake client (no network): tools are called through DirectorService and images
come back as image blocks. A real run needs ANTHROPIC_API_KEY and is never part of the test suite."""

from types import SimpleNamespace as NS

from clipstudio.picking.eval_agent import result_content, run, tools_for_api
from tests.director_setup import dctx, make_project  # noqa: F401


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.beta = NS(messages=NS(create=self.create))

    def create(self, **kw):
        self.seen.append(kw | {"messages": list(kw["messages"])})
        content = self.script.pop(0)
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
        return NS(content=content, stop_reason=stop, usage=NS(input_tokens=100, output_tokens=10, cache_read_input_tokens=0))


def test_tools_and_images():
    t = tools_for_api()
    assert len(t) == 10 and all({"name", "description", "input_schema"} == set(x) for x in t)
    c = result_content({"text": "hi", "images": [{"data": "AAAA", "mime": "image/jpeg", "w": 1, "h": 1}]})
    assert c[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}}


def test_loop_drives_the_director(dctx):  # noqa: F811
    make_project(dctx)
    tu = lambda i, name, inp: NS(type="tool_use", id=i, name=name, input=inp)  # noqa: E731
    client = FakeClient([[tu("a", "list_work", {})], [tu("b", "open_video", {"video": "p_test"})], [NS(type="text", text="Done: 0 clips.")]])
    out = run(dctx, "p_test", client=client)
    assert out["stop_reason"] == "end_turn" and out["final"] == "Done: 0 clips."
    assert out["logged"]["calls"] == 2 and out["api_usage"]["input_tokens"] == 300
    last_user = client.seen[-1]["messages"][-1]
    assert last_user["role"] == "user" and last_user["content"][0]["type"] == "tool_result" and "BRIEF" in last_user["content"][0]["content"][0]["text"]
    assert client.seen[0]["model"] == "claude-opus-5-5" and client.seen[0]["fallbacks"] == "default"
