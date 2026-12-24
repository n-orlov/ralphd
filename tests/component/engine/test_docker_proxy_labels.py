"""What the docker proxy does to a create: the labels, the refusals, the routes it cannot label and
the mounts of the docker socket (PRD A.1, A.2 and A.5's table), on an in-process fake daemon.
"""

from __future__ import annotations

import json
from urllib.parse import unquote

import pytest

from ralphd import docker_proxy
from tests.docker_proxy_rig import RULES, get, refused, response, running

RUN = RULES.run_id
IMAGE = "registry.example.invalid:5000/team/image:1"
HOST_SOCK = "/srv/engine/docker.sock"
ALL_REAPS = docker_proxy.REAP_VALUES
STRICT = ("all", "all-but-kept")


class Creates:
    """A rig whose daemon answers image inspects from ``images`` and every create with 201."""

    def __init__(self, rig):
        self.rig = rig
        #: name -> its labels; a name that is not here cannot be read
        self.images: dict[str, dict | None] = {IMAGE: None}
        self.inspected: list[str] = []
        self.created: list[tuple[bytes, bytes]] = []  # head and body as the daemon got them
        rig.daemon.handle = self._handle

    def _handle(self, stream):
        head, body = stream.message()
        method, target = head.split(b" ")[:2]
        if method == b"GET" and target.endswith(b"/json"):
            self.inspected.append(target.decode())
            name = unquote(target.decode().split("/images/", 1)[1].removesuffix("/json"))
            if name not in self.images:
                stream.send(response(b'{"message":"No such image"}', "404 Not Found"))
                return
            stream.send(response(json.dumps({"Config": {"Labels": self.images[name]}}).encode()))
            return
        self.created.append((head, body))
        stream.send(response(b'{"Id":"c0"}', "201 Created"))

    def create(self, body: dict | bytes, path: str = "/v1.44/containers/create",
               client=None, chunked: bool = False) -> dict:
        """Send one create and return the body the daemon got."""
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        client = client or self.rig.client()
        client.send(post(data, path, chunked))
        head, answer = client.message()
        assert head.startswith(b"HTTP/1.1 201 "), (head, answer)
        return sent_body(*self.created[-1])


def post(data: bytes, path: str = "/v1.44/containers/create", chunked: bool = False,
         extra: str = "") -> bytes:
    start = f"POST {path} HTTP/1.1\r\nHost: docker\r\nContent-Type: application/json\r\n{extra}"
    if not chunked:
        return f"{start}Content-Length: {len(data)}\r\n\r\n".encode() + data
    half = len(data) // 2
    chunks = b"".join(b"%x\r\n%s\r\n" % (len(part), part)
                      for part in (data[:half], data[half:]) if part)
    return f"{start}Transfer-Encoding: chunked\r\n\r\n".encode() + chunks + b"0\r\n\r\n"


def sent_body(head: bytes, body: bytes) -> dict:
    """The daemon's create body; it is framed by its length and holds exactly one ``Labels``."""
    assert f"Content-Length: {len(body)}".encode() in head
    assert b"Transfer-Encoding" not in head

    def pairs(items):
        keys = [key.casefold() for key, _ in items]
        assert keys.count("labels") <= 1, keys
        return dict(items)

    return json.loads(body, object_pairs_hook=pairs)


@pytest.fixture
def start():
    """``start(**rules)``: a :class:`Creates` around a proxy of its own."""
    opened = []

    def _start(**changes) -> Creates:
        rules = docker_proxy.Rules(**{"run_id": RUN, "proxy_socket": RULES.proxy_socket,
                                      "host_socket": HOST_SOCK, **changes})
        context = running(rules)
        opened.append(context)
        return Creates(next(context))

    yield _start
    for context in opened:
        with pytest.raises(StopIteration):
            next(context)


def labelled(role: str | None = None, reap: str = "no", prefix: str = "ralphd", **more) -> dict:
    labels = {f"{prefix}.run": RUN, f"{prefix}.reap": reap, **more}
    if role is not None:
        labels[f"{prefix}.role"] = role
    return labels


# --- A.1's label cases ---------------------------------------------------------------------------

def test_the_values_of_the_setting_are_the_engines():
    from ralphd.engine.state import DOCKER_REAP_VALUES

    assert docker_proxy.REAP_VALUES == DOCKER_REAP_VALUES
    with pytest.raises(ValueError):
        docker_proxy.Rules(run_id=RUN, proxy_socket="/s", reap="everything")


@pytest.mark.parametrize("body,expected", [
    ({"Image": IMAGE}, labelled()),
    ({"Image": IMAGE, "Labels": {"ralphd.run": "another", "team": "x"}}, labelled(team="x")),
    ({"Image": IMAGE, "labels": {"team": "x"}}, labelled(team="x")),
    ({"Image": IMAGE, "Labelſ": {"team": "x"}}, labelled(team="x")),
    ({"Image": IMAGE, "Labels": None}, labelled()),
], ids=["none-sent", "conflicting-run", "lower-case", "u017f", "null"])
def test_a_create_gets_the_runs_label(start, body, expected):
    sent = start().create(body)
    assert sent == {"Image": IMAGE, "Labels": expected}


@pytest.mark.parametrize("version", ["", "/v1.44", "/v1.44.0", "/v1.44."])
def test_a_create_is_rewritten_with_and_without_a_version(start, version):
    creates = start()
    path = f"{version}/containers/create?name=x&platform=linux%2Famd64"
    assert creates.create({"Image": IMAGE}, path)["Labels"] == labelled()
    assert creates.created[0][0].startswith(f"POST {path} HTTP/1.1\r\n".encode())
    # the image is asked for with the create's own version
    assert creates.inspected == [f"{version}/images/{IMAGE}/json"]


def test_every_other_field_and_header_keeps_the_value_the_caller_sent(start):
    body = {"Image": IMAGE, "Env": ["A=é\ud800"], "labels": {"a": ""},
            "HostConfig": {"Memory": 9223372036854775807, "NanoCpus": 1.5, "AutoRemove": True,
                           "Binds": ["/data:/data:ro", "volume:/v"], "Init": None},
            "NetworkingConfig": {}}
    creates = start()
    sent = creates.create(body)
    assert sent == {**{k: v for k, v in body.items() if k != "labels"},
                    "Labels": labelled(a="")}
    head = creates.created[0][0]
    assert b"Host: docker\r\n" in head and b"Content-Type: application/json\r\n" in head


def test_a_chunked_create_is_rewritten(start):
    creates = start()
    sent = creates.create({"Image": IMAGE, "Cmd": ["true"]}, chunked=True)
    assert sent == {"Image": IMAGE, "Cmd": ["true"], "Labels": labelled()}


def test_the_second_request_of_a_kept_alive_connection_is_rewritten_too(start):
    creates = start()
    client = creates.rig.client()
    client.send(get("/_ping"))
    assert client.message()[0].startswith(b"HTTP/1.1 201 ")
    for name in ("one", "two"):
        sent = creates.create({"Image": IMAGE, "Hostname": name}, client=client)
        assert sent == {"Image": IMAGE, "Hostname": name, "Labels": labelled()}


def test_a_client_that_waits_for_100_continue_is_told_to_send_the_body(start):
    creates = start()
    client = creates.rig.client()
    data = json.dumps({"Image": IMAGE}).encode()
    request = post(data, extra="Expect: 100-continue\r\n")
    client.send(request[:-len(data)])
    assert client.message()[0] == b"HTTP/1.1 100 Continue\r\n\r\n"
    client.send(data)
    assert client.message()[0].startswith(b"HTTP/1.1 201 ")
    head, body = creates.created[0]
    assert b"Expect" not in head
    assert sent_body(head, body)["Labels"] == labelled()


@pytest.mark.parametrize("caller,image,expected_role", [
    ({"ralphd.run": "other-run", "ralphd.role": "sibling"}, None, None),
    ({}, {"ralphd.run": "other-run", "ralphd.role": "sibling"}, None),
    ({}, None, None),
], ids=["caller", "image", "neither"])
@pytest.mark.parametrize("reap", ALL_REAPS)
def test_under_another_prefix_the_default_labels_are_emptied(start, caller, image, expected_role,
                                                             reap):
    creates = start(prefix="acme", reap=reap)
    creates.images[IMAGE] = image
    labels = creates.create({"Image": IMAGE, "Labels": caller})["Labels"]
    assert (labels["ralphd.run"], labels["ralphd.role"]) == ("", "")
    assert labels["acme.run"] == RUN
    assert labels["acme.reap"] == ("no" if reap == "caller" else "yes")
    assert labels.get("acme.role") == (None if reap == "caller" else "sibling")


def test_under_the_default_prefix_nothing_is_emptied(start):
    labels = start().create({"Image": IMAGE, "Labels": {"ralphd.role": "sibling",
                                                       "acme.run": "kept"}})["Labels"]
    assert labels == labelled("sibling", **{"acme.run": "kept"})


def test_under_another_prefix_the_table_reads_that_prefix(start):
    creates = start(prefix="acme")
    creates.images[IMAGE] = {"acme.run": RUN, "acme.role": "job"}
    labels = creates.create({"Image": IMAGE})["Labels"]
    assert labels == {"acme.run": RUN, "acme.reap": "yes", "acme.role": "",
                      "ralphd.run": "", "ralphd.role": ""}


# --- A.5's table ---------------------------------------------------------------------------------

UNREADABLE = "unreadable"
#: the image's labels, the body's labels, and what ``caller`` makes of them
IMAGE_CASES = {
    "this-runs-label": ({"ralphd.run": RUN}, {}, {"ralphd.run": RUN, "ralphd.reap": "yes"}),
    "anothers-label": ({"ralphd.run": "other-run"}, {}, labelled()),
    "reap-no": ({"ralphd.run": RUN, "ralphd.reap": "no"}, {}, labelled(reap="yes")),
    "body-overrides-with-another": ({"ralphd.run": RUN}, {"ralphd.run": "other-run"}, labelled()),
    "body-overrides-with-empty": ({"ralphd.run": RUN}, {"ralphd.run": ""}, labelled()),
    "body-sets-this-run": ({"ralphd.run": "other-run"}, {"ralphd.run": RUN},
                           labelled(reap="yes")),
    "unreadable": (UNREADABLE, {}, labelled("")),
    "unreadable-with-a-role": (UNREADABLE, {"ralphd.role": "sibling"}, labelled("sibling")),
    "unreadable-with-this-run": (UNREADABLE, {"ralphd.run": RUN}, labelled("", reap="yes")),
    "no-labels": (None, {}, labelled()),
}


def with_image(creates: Creates, image) -> None:
    if image == UNREADABLE:
        del creates.images[IMAGE]
    else:
        creates.images[IMAGE] = image


@pytest.mark.parametrize("case", IMAGE_CASES)
@pytest.mark.parametrize("reap", ALL_REAPS)
def test_the_images_labels_and_the_reap_label(start, reap, case):
    image, body_labels, under_caller = IMAGE_CASES[case]
    creates = start(reap=reap)
    with_image(creates, image)
    labels = creates.create({"Image": IMAGE, "Labels": body_labels})["Labels"]
    if reap == "caller":
        assert labels == under_caller
    else:
        assert labels == labelled("sibling", reap="yes")
        assert creates.inspected == []


@pytest.mark.parametrize("source", ["body", "image", "both"])
@pytest.mark.parametrize("reap", ALL_REAPS)
def test_the_role_job_is_never_passed_on(start, reap, source):
    creates = start(reap=reap)
    if source != "body":
        creates.images[IMAGE] = {"ralphd.role": "job"}
    body_labels = {} if source == "image" else {"ralphd.role": "job"}
    labels = creates.create({"Image": IMAGE, "Labels": body_labels})["Labels"]
    assert labels == (labelled("") if reap == "caller" else labelled("sibling", reap="yes"))


@pytest.mark.parametrize("reap,body_labels,expected", [
    ("caller", {"ralphd.keep": "1"}, "no"),
    ("caller", {"ralphd.run": RUN, "ralphd.keep": "1", "ralphd.reap": "no"}, "yes"),
    ("caller", {"ralphd.reap": "yes"}, "no"),
    ("all", {"ralphd.keep": "1"}, "yes"),
    ("all", {"ralphd.reap": "no"}, "yes"),
    ("all-but-kept", {"ralphd.keep": "1"}, "no"),
    ("all-but-kept", {"ralphd.keep": "0"}, "yes"),
    ("all-but-kept", {}, "yes"),
    ("all-but-kept", {"ralphd.reap": "no"}, "yes"),
])
def test_only_the_proxy_says_whether_a_container_is_reaped(start, reap, body_labels, expected):
    labels = start(reap=reap).create({"Image": IMAGE, "Labels": body_labels})["Labels"]
    assert labels["ralphd.reap"] == expected


def test_a_keep_label_of_the_image_keeps_nothing(start):
    creates = start(reap="all-but-kept")
    creates.images[IMAGE] = {"ralphd.keep": "1"}
    assert creates.create({"Image": IMAGE})["Labels"]["ralphd.reap"] == "yes"


def test_the_image_is_asked_for_only_when_the_body_leaves_it_open(start):
    creates = start()
    creates.create({"Image": IMAGE, "Labels": {"ralphd.run": RUN, "ralphd.role": "sibling"}})
    assert creates.inspected == []
    creates.create({"Image": IMAGE, "Labels": {"ralphd.run": RUN}})
    creates.create({"Image": IMAGE, "Labels": {"ralphd.role": "sibling"}})
    assert len(creates.inspected) == 2


def test_the_image_is_the_one_the_daemon_reads(start):
    """Under another spelling of the key, and the last one given wins."""
    creates = start()
    creates.images["second"] = {"ralphd.run": RUN}
    assert creates.create({"Image": IMAGE, "image": "second"})["Labels"]["ralphd.reap"] == "yes"
    assert creates.inspected == ["/v1.44/images/second/json"]


@pytest.mark.parametrize("image", [None, "", 7, "sha256:absent", "odd name?x#y"])
def test_an_image_that_cannot_be_read_does_not_set_the_runs_label(start, image):
    creates = start()
    body = {} if image is None else {"Image": image}
    assert creates.create(body)["Labels"] == labelled("")
    assert all("?" not in target and "#" not in target for target in creates.inspected)


# --- the refusals --------------------------------------------------------------------------------

def assert_refused(creates: Creates, request_bytes: bytes,
                   status: bytes = b"400 Bad Request") -> str:
    client = creates.rig.client()
    client.send(request_bytes)
    body = refused(client, status)
    assert (creates.rig.daemon.connections, creates.rig.reports) == (0, [])
    return json.loads(body)["message"]


@pytest.mark.parametrize("data", [
    b"", b"[]", b'"x"', b"null", b"{", b"{} {}", b'{"a": NaN}', b'{"a": "\xff"}',
    b"\xef\xbb\xbf{}", b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}",
], ids=["empty", "a-list", "a-string", "null", "cut-short", "trailing", "nan", "not-utf8", "bom",
        "too-deep"])
def test_a_body_that_is_not_a_json_object_is_refused(start, data):
    assert "not a JSON object" in assert_refused(start(), post(data))


@pytest.mark.parametrize("labels", ["[]", '"a=b"', "1", "true"])
@pytest.mark.parametrize("reap", ["caller", "all"])
def test_labels_of_a_wrong_type_are_refused(start, reap, labels):
    message = assert_refused(start(reap=reap), post(b'{"Labels": %s}' % labels.encode()))
    assert "neither an object nor null" in message


@pytest.mark.parametrize("data,key", [
    (b'{"Labels": {}, "Labels": {}}', "labels"),
    (b'{"Labels": null, "labels": {}}', "labels"),
    ('{"Labels": {}, "Labelſ": {}}'.encode(), "labels"),
    (b'{"HostConfig": {}, "HostConfig": null}', "hostconfig"),
    (b'{"hostConfig": {}, "HostConfig": {}}', "hostconfig"),
    (b'{"HostConfig": {"Binds": [], "Binds": []}}', "binds"),
    (b'{"HostConfig": {"Binds": [], "BINDS": []}}', "binds"),
    (b'{"hostconfig": {"Mounts": [], "mounts": []}}', "mounts"),
])
def test_a_key_given_twice_is_refused(start, data, key):
    assert f"given twice: {key}" in assert_refused(start(), post(data))


def test_another_key_given_twice_is_not_refused(start):
    sent = start().create(b'{"Image": "a", "Image": "b", "HostConfig": {"Init": 1, "Init": 2}}')
    assert (sent["Image"], sent["HostConfig"]) == ("b", {"Init": 2})


def body_of(size: int) -> bytes:
    start, end = b'{"Hostname":"', b'"}'
    return start + b"a" * (size - len(start) - len(end)) + end


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_a_create_body_over_the_limit_is_refused(start, chunked):
    assert docker_proxy.MAX_CREATE_BYTES == 16 * 1024 * 1024
    data = body_of(docker_proxy.MAX_CREATE_BYTES + 1)
    message = assert_refused(start(), post(data, chunked=chunked), b"413 Content Too Large")
    assert str(docker_proxy.MAX_CREATE_BYTES) in message


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_a_create_body_at_the_limit_passes(start, chunked):
    sent = start().create(body_of(docker_proxy.MAX_CREATE_BYTES), chunked=chunked)
    assert sent["Labels"] == labelled("")


def test_a_client_that_goes_away_inside_its_body_sends_the_daemon_nothing(start):
    creates = start()
    client = creates.rig.client()
    client.send(post(b'{"Image": "x"}')[:-4])
    client.half_close()
    assert client.to_end() == b""
    assert creates.rig.daemon.connections == 0


# --- the creates that are not labelled -----------------------------------------------------------

UNLABELLED = {
    "/services/create": "/services/create",
    "/v1.44/services/create?x=1": "/services/create",
    "/v1.44/services/abc123/update?version=3": "/services/<id>/update",
    "/libpod/containers/create": "/libpod/containers/create",
    "/v4.0.0/libpod/pods/create": "/libpod/pods/create",
    "/v4.0.0/libpod/play/kube": "/libpod/play/kube",
    "/libpod/kube/play": "/libpod/kube/play",
}


@pytest.mark.parametrize("target", UNLABELLED)
def test_an_unlabelled_create_passes_and_is_reported(start, target):
    creates = start()
    request = post(b'{"Labels": "as sent"}', target)
    client = creates.rig.client()
    client.send(request)
    assert client.message()[0].startswith(b"HTTP/1.1 201 ")
    assert b"".join(creates.created[0]) == request
    assert creates.rig.reports == [("docker_proxy.unlabelled", {"route": UNLABELLED[target]})]


@pytest.mark.parametrize("target", UNLABELLED)
@pytest.mark.parametrize("reap", STRICT)
def test_a_strict_value_refuses_an_unlabelled_create(start, reap, target):
    creates = start(reap=reap)
    message = assert_refused(creates, post(b"{}", target), b"403 Forbidden")
    assert UNLABELLED[target] in message


def test_other_requests_are_neither_reported_nor_refused(start):
    creates = start(reap="all")
    client = creates.rig.client()
    for request in (get("/services"), post(b"{}", "/networks/create"),
                    post(b"{}", "/volumes/create"), post(b"{}", "/libpod/containers/x/start")):
        client.send(request)
        assert client.message()[0].startswith(b"HTTP/1.1 201 ")
    assert (len(creates.created), creates.rig.reports) == (4, [])


# --- the mounts of the docker socket -------------------------------------------------------------

SOCKET_SOURCES = [
    HOST_SOCK,
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/var/run/../run/docker.sock",
    "//var/./run//docker.sock",
    "/srv//engine/x/../docker.sock",
]
OTHER_SOURCES = ["/var/run", "/var/run/docker.sock.bak", "/tmp/docker.sock", "docker.sock",
                 "var/run/docker.sock", RULES.proxy_socket]
SOCKET_REPORT = [("docker_proxy.unlabelled",
                  {"route": "/containers/create", "reason": "socket_mount"})]


def mounting(kind: str, source: str) -> dict:
    if kind == "binds":
        return {"Binds": [f"{source}:/var/run/docker.sock:ro,z", "/data:/data"]}
    if kind == "mounts":
        return {"Mounts": [{"Type": "bind", "Source": source, "Target": "/s", "ReadOnly": True},
                           {"Type": "tmpfs", "Target": "/t"}]}
    return {"mounts": [{"type": "bind", "SOURCE": source, "Target": "/s"}]}


@pytest.mark.parametrize("source", SOCKET_SOURCES)
@pytest.mark.parametrize("kind", ["binds", "mounts", "mounts-other-case"])
def test_by_default_a_socket_mount_stays_and_is_reported(start, kind, source):
    creates = start()
    sent = creates.create({"Image": IMAGE, "HostConfig": mounting(kind, source)})
    assert sent["HostConfig"] == mounting(kind, source)
    assert sent["Labels"] == labelled()
    assert creates.rig.reports == SOCKET_REPORT


@pytest.mark.parametrize("source", SOCKET_SOURCES)
@pytest.mark.parametrize("kind", ["binds", "mounts", "mounts-other-case"])
@pytest.mark.parametrize("reap", STRICT)
def test_a_strict_value_leads_a_socket_mount_to_the_proxy(start, reap, kind, source):
    creates = start(reap=reap)
    sent = creates.create({"Image": IMAGE, "HostConfig": mounting(kind, source)})
    assert sent["HostConfig"] == mounting(kind, RULES.proxy_socket)
    assert creates.rig.reports == []


@pytest.mark.parametrize("source", OTHER_SOURCES)
@pytest.mark.parametrize("kind", ["binds", "mounts"])
@pytest.mark.parametrize("reap", ["caller", "all"])
def test_another_source_is_left_alone(start, reap, kind, source):
    creates = start(reap=reap)
    sent = creates.create({"Image": IMAGE, "HostConfig": mounting(kind, source)})
    assert sent["HostConfig"] == mounting(kind, source)
    assert creates.rig.reports == []


@pytest.mark.parametrize("host_config", [
    None,
    [],
    {"Binds": None, "Mounts": None},
    {"Binds": "/run/docker.sock:/s", "Mounts": {}},
    {"Binds": ["/run/docker.sock", 3]},  # no colon: an anonymous volume at that path
    {"Mounts": ["x", {"Type": "volume", "Source": "/run/docker.sock"}, {"Type": "bind"}]},
])
def test_a_host_config_that_mounts_no_socket_passes_as_sent(start, host_config):
    creates = start(reap="all")
    assert creates.create({"Image": IMAGE, "HostConfig": host_config})["HostConfig"] == host_config
    assert creates.rig.reports == []


def test_one_create_with_two_socket_mounts_is_reported_once(start):
    creates = start()
    creates.create({"Image": IMAGE, "HostConfig": {
        **mounting("binds", "/run/docker.sock"), **mounting("mounts", "/var/run/docker.sock")}})
    assert creates.rig.reports == SOCKET_REPORT
