#!/usr/bin/env python3
"""End-to-end checks of the sign-in with ChatGPT on the real binary: the
sign-in URL and its redirect, up to the exchange of the code; where the turns
of someone signed in go, and what they hold; an earlier sign-in, made the way
Codex does, that still works; an open session that follows a new sign-in.

usage: scripts/unharnessed-chatgpt-plan-e2e.py <out-dir>
       scripts/unharnessed-chatgpt-plan-e2e.py <out-dir> --live

Nothing reaches OpenAI: the model is a stand-in on 127.0.0.1 that answers as
the Responses API does, and a login's connections go to a proxy that writes
their host down and refuses them. So the exchange itself is not covered here
(its cases are the unit tests of crates/uh-ai/src/oauth/chatgpt.rs).
`--live` runs one turn with a tool call on the real plan instead, with the
sign-in saved in UNHARNESSED_CODING_AGENT_DIR (default ~/.unharnessed). Each scenario writes <out-dir>/<name>.out: the
command, then every line the binary printed; the requests the stand-in received
go to <out-dir>/<name>.requests.json. UNHARNESSED_BIN picks the binary (default
target/debug/unharnessed). Exits non-zero when a check fails.
"""
import base64
import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = os.environ.get("UNHARNESSED_BIN", str(ROOT / "target/debug/unharnessed"))
OUT = Path(sys.argv[1]).resolve()
LIVE = "--live" in sys.argv[2:]
WORK = OUT / "work"
WORK.mkdir(parents=True, exist_ok=True)
MODEL = "gpt-6.2-astra"
FAILED = []
# What the plan refuses:
# https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
REFUSED = {"background", "conversation", "max_output_tokens", "max_tool_calls", "metadata", "moderation",
           "multi_agent", "previous_response_id", "prompt", "prompt_cache_retention", "safety_identifier",
           "temperature", "top_logprobs", "top_p", "truncation", "user"}


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else f" ({str(detail)[:1500]})"), flush=True)
    if not ok:
        FAILED.append(name)


def finish():
    print(f"\n{'FAILED: ' + ', '.join(FAILED) if FAILED else 'all checks passed'}")
    sys.exit(1 if FAILED else 0)


BASE_ENV = {key: value for key, value in os.environ.items()
            if not key.startswith(("UNHARNESSED_", "UH_", "OPENAI_", "VIRTUAL_ENV", "PYTHON"))
            and not key.lower().endswith("_proxy")}
BASE_ENV.update(UNHARNESSED_PACKAGE_DIR=os.environ.get("UNHARNESSED_PACKAGE_DIR", str(ROOT)),
                UNHARNESSED_KERNEL_VENV=str(OUT / "kernel-venv"), DO_NOT_TRACK="1")

if LIVE:
    if "UNHARNESSED_CODING_AGENT_DIR" in os.environ:
        BASE_ENV["UNHARNESSED_CODING_AGENT_DIR"] = os.environ["UNHARNESSED_CODING_AGENT_DIR"]
    args = [BIN, "--mode", "json", "--no-session", "--provider", "openai-codex", "--thinking", "low",
            "Run print(6 * 7) in the ipython tool, then answer with the number it printed and nothing else."]
    done = subprocess.run(args, cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=BASE_ENV,
                          timeout=600)
    (OUT / "live.out").write_text(f"$ {' '.join(args)}\n{done.stdout}\nexit {done.returncode}\n")
    ends = [json.loads(line)["message"] for line in done.stdout.splitlines()
            if line.startswith("{") and json.loads(line).get("type") == "message_end"]
    said = [message for message in ends if message["role"] == "assistant"]
    last = said[-1] if said else {}
    check("live: the turn ran on the plan, on the public API",
          last.get("api") == "openai-responses" and not last.get("errorMessage"), last.get("errorMessage") or last)
    check("live: the model called the tool", any(message["role"] == "toolResult" for message in ends), last)
    answer = " ".join(block.get("text", "") for block in last.get("content", []))
    check("live: it answered from the tool's output", "42" in answer, answer or last.get("errorMessage"))
    finish()


def sse(answer, number):
    """One Responses API stream: a tool call or a text."""
    if "code" in answer:
        arguments = json.dumps(answer)
        item = {"type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}", "name": "ipython",
                "arguments": arguments, "status": "completed"}
        opened = dict(item, arguments="", status="in_progress")
        deltas = [{"type": "response.function_call_arguments.delta", "item_id": item["id"], "output_index": 0,
                   "delta": arguments},
                  {"type": "response.function_call_arguments.done", "item_id": item["id"], "output_index": 0,
                   "arguments": arguments}]
    else:
        part = {"type": "output_text", "text": answer["text"], "annotations": []}
        item = {"type": "message", "id": f"msg_{number}", "role": "assistant", "status": "completed",
                "content": [part]}
        opened = dict(item, content=[], status="in_progress")
        deltas = [{"type": "response.content_part.added", "item_id": item["id"], "output_index": 0,
                   "content_index": 0, "part": dict(part, text="")},
                  {"type": "response.output_text.delta", "item_id": item["id"], "output_index": 0,
                   "content_index": 0, "delta": answer["text"]}]
    response = {"id": f"resp_{number}", "object": "response", "status": "completed", "output": [item],
                "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
                          "input_tokens_details": {"cached_tokens": 0}}}
    events = [{"type": "response.created", "response": {"id": response["id"], "status": "in_progress"}},
              {"type": "response.output_item.added", "output_index": 0, "item": opened}, *deltas,
              {"type": "response.output_item.done", "output_index": 0, "item": item},
              {"type": "response.completed", "response": response}]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


ANSWERS, REQUESTS, HOSTS = [], [], []
NUMBERS = itertools.count(1)


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


class StandIn(Quiet):
    """Answers each POST with the next scripted answer; refuses a WebSocket,
    so Codex's provider falls back to plain requests."""

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        REQUESTS.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
        answer = ANSWERS.pop(0) if ANSWERS else {"text": "spare"}
        if "status" in answer:
            payload, kind, status = json.dumps(answer["body"]).encode(), "application/json", answer["status"]
        else:
            payload, kind, status = sse(answer, next(NUMBERS)), "text/event-stream", 200
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Refuser(Quiet):
    def do_CONNECT(self):
        HOSTS.append(self.path)
        self.send_error(502)


STAND_IN = serve(StandIn)
PROXY = serve(Refuser)


def token(name):
    """An access token shaped like Codex's: its account id is read."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "acct-e2e"}, "exp": 4102444800, "name": name}
    return f"{part({'alg': 'none'})}.{part(claims)}.e2e"


# Both expire in a day: nothing refreshes them.
CODEX = {"type": "oauth", "access": token("codex"), "refresh": "e2e", "accountId": "acct-e2e",
         "expires": int((time.time() + 86400) * 1000)}
PLAN = dict(CODEX, access=token("plan"), accountId="user-e2e", clientId="oaiapp_e2e")


def agent_dir(name, credential=None):
    path = OUT / name / "agent"
    path.mkdir(parents=True, exist_ok=True)
    (path / "models.json").write_text(json.dumps({"providers": {"openai-codex": {"baseUrl": f"{STAND_IN}/v1"}}}))
    (path / "auth.json").write_text(json.dumps({"openai-codex": credential} if credential else {}))
    return path


def env_for(path, login=False):
    env = dict(BASE_ENV, UNHARNESSED_CODING_AGENT_DIR=str(path), UNHARNESSED_OFFLINE="1")
    return dict(env, HTTPS_PROXY=PROXY, NO_PROXY="127.0.0.1") if login else env


def save_requests(name):
    (OUT / f"{name}.requests.json").write_text(json.dumps(REQUESTS, indent=1))


def turn(name, credential, answers, *flags, model=MODEL):
    ANSWERS[:], REQUESTS[:] = answers, []
    args = [BIN, "--mode", "json", "--no-session", "--provider", "openai-codex",
            *(["--model", model] if model else []), *flags, "go"]
    done = subprocess.run(args, cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          env=env_for(agent_dir(name, credential)), timeout=300)
    (OUT / f"{name}.out").write_text(f"$ {' '.join(args)}\n{done.stdout}\nexit {done.returncode}\n")
    save_requests(name)
    return list(REQUESTS), done.stdout


class Agent:
    """One `unharnessed --mode acp` process."""

    def __init__(self, name, credential=None):
        self.name = name
        self.dir = agent_dir(name, credential)
        self.out = open(OUT / f"{name}.out", "w")
        args = [BIN, "--mode", "acp"]
        self.out.write(f"$ {' '.join(args)}\n")
        self.child = subprocess.Popen(args, cwd=WORK, text=True, env=env_for(self.dir, login=credential is None),
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=open(OUT / name / "stderr.log", "w"))
        self.inbox, self.answers, self.updates, self.ids = queue.Queue(), {}, [], itertools.count(1)
        threading.Thread(target=self._read, daemon=True).start()
        self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    def _read(self):
        for line in self.child.stdout:
            self.out.write(f"< {line}")
            self.out.flush()
            if line.strip():
                self.inbox.put(json.loads(line))
        self.inbox.put(None)

    def _pump(self, deadline):
        frame = self.inbox.get(timeout=max(0.05, deadline - time.time()))
        if frame is None:
            raise EOFError("the agent closed stdout")
        if "id" in frame and "method" not in frame:
            self.answers[frame["id"]] = frame
        elif frame.get("method") == "_unharnessed/providers/login_update":
            self.updates.append(frame["params"]["update"])

    def send(self, method, params, notify=False):
        frame = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            frame["id"] = next(self.ids)
        self.out.write(f"> {json.dumps(frame)}\n")
        self.child.stdin.write(json.dumps(frame) + "\n")
        self.child.stdin.flush()
        return frame.get("id")

    def wait(self, request_id, timeout=120):
        deadline = time.time() + timeout
        while request_id not in self.answers:
            self._pump(deadline)
        return self.answers[request_id]

    def request(self, method, params):
        return self.wait(self.send(method, params))

    def url(self):
        """The sign-in URL of the login that runs."""
        deadline = time.time() + 30
        while not any(update["kind"] == "url" for update in self.updates):
            self._pump(deadline)
        found = next(update for update in self.updates if update["kind"] == "url")["url"]
        self.updates.clear()
        return found

    def stored(self):
        return json.loads((self.dir / "auth.json").read_text()).get("openai-codex")

    def close(self):
        self.child.stdin.close()
        try:
            return self.child.wait(10)
        except subprocess.TimeoutExpired:
            self.child.kill()
            return "still running"


LOGIN = "_unharnessed/providers/login"
SET_API_KEY = "_unharnessed/providers/set_api_key"


def visit(url):
    """What the browser shows at the end of a sign-in: (status, page)."""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=10) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def scenario_url():
    agent = Agent("url")
    login = agent.send(LOGIN, {"providerId": "openai-codex"})
    url = agent.url()
    address, _, query = url.partition("?")
    asked = dict(urllib.parse.parse_qsl(query))
    check("url: OpenAI's sign-in for open-source apps",
          address == "https://auth.openai.com/api/accounts/authorize", url)
    check("url: Unharnessed registers under its own name, not as Codex",
          asked.get("client_id") == "dynamic_agent_client" and asked.get("agent_name_hint") == "Unharnessed", asked)
    check("url: it asks for the permission to use the plan",
          "chatgpt.tokens.use.direct" in asked.get("scope", "").split()
          and asked.get("resource") == "https://api.openai.com/v1", asked)
    check("url: the browser comes back to 127.0.0.1",
          asked.get("redirect_uri", "").startswith("http://127.0.0.1:")
          and asked["redirect_uri"].endswith("/auth/callback"), asked)
    check("url: it carries a state, a nonce and an S256 challenge",
          all(asked.get(name) for name in ("state", "nonce", "code_challenge"))
          and asked.get("code_challenge_method") == "S256", asked)
    agent.send("_unharnessed/providers/login_cancel", {}, notify=True)
    check("url: a cancel ends the login", agent.wait(login)["result"]["outcome"] == "cancelled")

    login = agent.send(LOGIN, {"providerId": "openai-codex"})
    again = dict(urllib.parse.parse_qsl(agent.url().partition("?")[2]))
    host_id = asked.get("ext_agent_host_id")
    check("url: the next login gives the same install id, and a new state",
          host_id and host_id.startswith("urn:uuid:") and again.get("ext_agent_host_id") == host_id
          and again["state"] != asked["state"], (host_id, again))
    agent.send("_unharnessed/providers/login_cancel", {}, notify=True)
    agent.wait(login)
    check("url: nothing is stored", agent.stored() is None, agent.stored())
    check("url: the agent exits when stdin closes", agent.close() == 0)


def scenario_redirect():
    agent = Agent("redirect")

    def login(**answer):
        """One login whose browser comes back with `answer`: (page, result)."""
        request = agent.send(LOGIN, {"providerId": "openai-codex"})
        asked = dict(urllib.parse.parse_qsl(agent.url().partition("?")[2]))
        HOSTS.clear()
        # Another login's redirect: refused, and the login goes on.
        stray = visit(f"{asked['redirect_uri']}?code=stolen&state=another&client_id=oaiapp_e2e")
        page = visit(f"{asked['redirect_uri']}?{urllib.parse.urlencode(dict(answer, state=asked['state']))}")
        return stray, page, agent.wait(request)["result"]

    stray, page, result = login(error="access_denied")
    check("redirect: another login's state is refused", stray[0] == 400 and "State mismatch" in stray[1], stray)
    check("redirect: a refusal in the browser ends the login and says so",
          result["outcome"] == "failed" and "not given permission" in result.get("message", ""), result)
    check("redirect: the refused login asks OpenAI for no token", "auth.openai.com:443" not in HOSTS, HOSTS)

    _, page, result = login(code="e2e-code")
    check("redirect: a code without a client id of ours is refused",
          result["outcome"] == "failed" and "did not register" in result.get("message", ""), result)

    _, page, result = login(code="e2e-code", client_id="oaiapp_e2e", scope="openid")
    check("redirect: the browser is told the sign-in completed", page[0] == 200 and "completed" in page[1], page)
    check("redirect: the code is then exchanged at auth.openai.com",
          "auth.openai.com:443" in HOSTS and "token exchange" in result.get("message", ""), (HOSTS, result))
    check("redirect: a failed exchange stores nothing", agent.stored() is None, agent.stored())
    check("redirect: the agent exits when stdin closes", agent.close() == 0)


def scenario_plan_turn():
    requests, out = turn("plan-turn", PLAN, [{"code": "print(6 * 7)"}, {"text": "42"}], "--thinking", "low")
    check("plan: a turn with a tool call makes two requests", len(requests) == 2, out[-1500:])
    for number, request in enumerate(requests, 1):
        body = request["body"]
        check(f"plan: request {number} goes to the Responses API", request["path"] == "/v1/responses", request["path"])
        check(f"plan: request {number} carries the plan's token and no Codex header",
              request["headers"].get("authorization") == f"Bearer {PLAN['access']}"
              and not {"chatgpt-account-id", "originator", "openai-beta"} & set(request["headers"]), request["headers"])
        check(f"plan: request {number} streams and is not stored",
              body.get("stream") is True and body.get("store") is False, body.keys())
        check(f"plan: request {number} has no field the plan refuses", not REFUSED & set(body), REFUSED & set(body))
        check(f"plan: request {number} has no system item",
              not [item for item in body["input"] if item.get("role") == "system"])
        check(f"plan: request {number} gives function tools only",
              {tool["type"] for tool in body.get("tools", [])} == {"function"}, body.get("tools"))
    outputs = [item["output"] for item in requests[-1]["body"]["input"] if item.get("type") == "function_call_output"]
    check("plan: the tool's output goes back to the model", len(outputs) == 1 and "42" in str(outputs), outputs)


def save_catalog(path):
    """The catalog as a first start online leaves it. The fixture is older
    than gpt-6.2-sol: its gpt-6-sol gives the entry."""
    catalog = json.loads((ROOT / "crates/uh-models/tests/fixtures/catalog.v1.json").read_text())
    sol = next(m for m in catalog["models"] if m["provider"] == "openai-codex" and m["id"] == "gpt-6-sol")
    catalog["models"].append(dict(sol, id="gpt-6.2-sol", name="GPT-6.2 Sol"))
    (path / "models").mkdir(exist_ok=True)
    (path / "models/provider-model-catalog.v1.json").write_text(json.dumps(
        {"url": "https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent-catalog/main/models/catalog.v1.json",
         "scope": "public", "fetchedAt": int(time.time() * 1000), "payload": catalog}))


def scenario_plan_default():
    save_catalog(agent_dir("plan-default"))
    requests, out = turn("plan-default", PLAN, [{"text": "ok"}], model=None)
    # The plan refuses gpt-5.5, the default before: this one is in the
    # list OpenAI gives of a plan's models (GET /v1/models).
    check("default: without a chosen model, a turn asks for one the plan has",
          [request["body"]["model"] for request in requests] == ["gpt-6.2-sol"],
          [request["body"].get("model") for request in requests] or out[-1500:])


def scenario_plan_limit():
    error = {"error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "Your plan's limit is reached."}}
    requests, out = turn("plan-limit", PLAN, [{"status": 429, "body": error}] * 10)
    check("limit: OpenAI's reason reaches the user", "Your plan's limit is reached." in out, out[-1500:])


def scenario_codex_turn():
    requests, out = turn("codex-turn", CODEX, [{"text": "ok"}])
    check("earlier sign-in: its turns still go to Codex's backend",
          [request["path"] for request in requests] == ["/v1/codex/responses"]
          and requests[0]["headers"].get("chatgpt-account-id") == "acct-e2e",
          [request["path"] for request in requests] or out[-1500:])


def scenario_open_session():
    agent = Agent("open-session", CODEX)
    ANSWERS[:], REQUESTS[:] = [{"text": "one"}, {"text": "two"}], []
    session = agent.request("session/new", {"cwd": str(WORK), "mcpServers": []})["result"]["sessionId"]
    agent.request("session/set_config_option",
                  {"sessionId": session, "configId": "model", "value": f"openai-codex/{MODEL}"})

    def prompt():
        agent.request("session/prompt", {"sessionId": session, "prompt": [{"type": "text", "text": "go"}]})
    prompt()
    # The new sign-in as a login saves it; saving another provider's key
    # then makes the agent read its credentials again, as a login does.
    (agent.dir / "auth.json").write_text(json.dumps({"openai-codex": PLAN}))
    agent.request(SET_API_KEY, {"providerId": "xai", "apiKey": "e2e"})
    prompt()
    save_requests("open-session")
    seen = [(request["path"], request["headers"].get("authorization")) for request in REQUESTS]
    check("open session: it goes on, on the plan, after a new sign-in",
          seen == [("/v1/codex/responses", f"Bearer {CODEX['access']}"), ("/v1/responses", f"Bearer {PLAN['access']}")],
          [path for path, _ in seen])
    check("open session: the agent exits when stdin closes", agent.close() == 0)


for scenario in (scenario_url, scenario_redirect, scenario_plan_turn, scenario_plan_default, scenario_plan_limit,
                 scenario_codex_turn, scenario_open_session):
    try:
        scenario()
    except Exception as error:  # a crash fails the scenario, the others still run
        check(scenario.__name__, False, f"{type(error).__name__}: {error}")

finish()
