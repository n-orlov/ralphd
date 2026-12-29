"""`wss://` verification (PRD Decision 5, requirement B.4).

A loopback TLS listener in front of the real controller end, with certificates made by `openssl`
when the module runs, and the worker's real start against it. A worker whose CA file signed the
listener's certificate is admitted, and so is one with no CA file when the system store holds that
CA. A CA the worker does not trust, a certificate for another host and one that has expired each fail
the handshake, so no hello is sent. No configuration turns verification off.
"""

from __future__ import annotations

import contextlib
import functools
import ssl
import subprocess
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import links
from ralphd.dist.protocol import codec, transport
from ralphd.dist.worker import start as worker_start
from tests.component.distributed.test_dist_worker_start import (  # noqa: F401 - fixtures
    Admitting,
    Node,
    controller,
    node,
)
from tests.event_wait import wait_bound, wait_for_event_async

EC_KEY = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")


def openssl(directory: Path, *arguments: str) -> None:
    subprocess.run(["openssl", *arguments], cwd=directory, check=True, capture_output=True, timeout=wait_bound())


def authority(directory: Path, name: str) -> None:
    openssl(
        directory, "req", "-x509", *EC_KEY, "-keyout", f"{name}.key", "-out", f"{name}.pem", "-days", "2",
        "-subj", f"/CN={name}", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )


def certificate(directory: Path, name: str, signer: str, names: str, *, days: int = 2) -> None:
    """A server certificate for `names` (a subjectAltName), signed by `signer`, that expires `days`
    from now: -1 makes one that has expired."""
    openssl(directory, "req", *EC_KEY, "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={name}")
    (directory / f"{name}.ext").write_text(
        f"subjectAltName={names}\nauthorityKeyIdentifier=keyid\nextendedKeyUsage=serverAuth\n"
    )
    openssl(
        directory, "x509", "-req", "-in", f"{name}.csr", "-CA", f"{signer}.pem", "-CAkey", f"{signer}.key",
        "-CAcreateserial", "-out", f"{name}.pem", "-days", str(days), "-extfile", f"{name}.ext",
    )


@pytest.fixture(scope="module")
def certificates(tmp_path_factory) -> Path:
    """`ca` signed `loopback` (this host), `elsewhere` (another host) and `expired` (this host, and its
    time is over); `other-ca` signed none."""
    directory = tmp_path_factory.mktemp("certificates")
    authority(directory, "ca")
    authority(directory, "other-ca")
    certificate(directory, "loopback", "ca", "DNS:localhost,IP:127.0.0.1")
    certificate(directory, "elsewhere", "ca", "DNS:controller.example")
    certificate(directory, "expired", "ca", "DNS:localhost,IP:127.0.0.1", days=-1)
    return directory


@contextlib.asynccontextmanager
async def terminating(admitting: Admitting, certificates: Path, name: str):
    """The controller's link handler behind a TLS listener that presents certificate `name`."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / f"{name}.pem", certificates / f"{name}.key")
    handler = functools.partial(links.serve_link, admitting.controller, admitting.ledger, wait_bound())
    async with transport.listen(handler, "127.0.0.1", 0, ssl=context) as server:
        yield server.sockets[0].getsockname()[1]


def configure_ca(one: Node, ca_file: Path | None) -> None:
    """Have the node's worker configuration name `ca_file`."""
    plain = one.config

    def config(url: str) -> dict:
        written = plain(url) | {"ca_file": None if ca_file is None else str(ca_file)}
        one.config_file.write_bytes(codec.canonical_dumps(written))
        return worker_start.load_config(str(one.config_file))

    one.config = config


def system_store(monkeypatch, certificates: Path, name: str) -> None:
    """Make authority `name` the whole system store, the way OpenSSL lets an environment do."""
    monkeypatch.setenv("SSL_CERT_FILE", str(certificates / f"{name}.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(certificates / "no-such-directory"))


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_worker_is_admitted_when_its_ca_file_signed_the_certificate(node, controller, certificates, host) -> None:
    configure_ca(node, certificates / "ca.pem")
    async with node.launching(), terminating(controller, certificates, "loopback") as port:
        async with node.running(f"wss://{host}:{port}"):
            await controller.welcomed()

    assert [admission.outcome for admission in controller.admissions] == ["admitted"]


async def test_a_worker_with_no_ca_file_is_admitted_by_the_system_store(
    node, controller, certificates, monkeypatch
) -> None:
    system_store(monkeypatch, certificates, "ca")
    async with node.launching(), terminating(controller, certificates, "loopback") as port:
        async with node.running(f"wss://127.0.0.1:{port}"):
            await controller.welcomed()

    assert [admission.outcome for admission in controller.admissions] == ["admitted"]


@pytest.mark.parametrize(
    ("ca_file", "trusted", "presented", "host", "said"),
    [
        ("other-ca", None, "loopback", "127.0.0.1", "unable to get local issuer certificate"),
        (None, "other-ca", "loopback", "127.0.0.1", "unable to get local issuer certificate"),
        # the CA file is the only authority: the system store holding the signer does not count
        ("other-ca", "ca", "loopback", "127.0.0.1", "unable to get local issuer certificate"),
        ("ca", None, "elsewhere", "127.0.0.1", "IP address mismatch"),
        ("ca", None, "elsewhere", "localhost", "Hostname mismatch"),
        ("ca", None, "expired", "127.0.0.1", "certificate has expired"),
        (None, "ca", "expired", "localhost", "certificate has expired"),
    ],
    ids=[
        "ca-file-untrusted", "system-store-untrusted", "ca-file-replaces-the-store", "address", "hostname",
        "expired-ca-file", "expired-system-store",
    ],
)
async def test_an_untrusted_ca_and_a_hostname_mismatch_each_fail(
    node, controller, certificates, monkeypatch, capsys, ca_file, trusted, presented, host, said
) -> None:
    configure_ca(node, None if ca_file is None else certificates / f"{ca_file}.pem")
    if trusted is not None:
        system_store(monkeypatch, certificates, trusted)
    printed: list[str] = []

    def failed() -> str | None:
        printed.append(capsys.readouterr().err)
        err = "".join(printed)
        return err if "worker: link failed: " in err else None

    async with node.launching(), terminating(controller, certificates, presented) as port:
        async with node.running(f"wss://{host}:{port}"):
            err = await wait_for_event_async(failed, what="the dial to fail")
            assert await node.backoff() == 1  # and another follows

    assert "CERTIFICATE_VERIFY_FAILED" in err and said in err
    assert (controller.seen, controller.hellos) == ([], [])  # nothing reached the controller


async def test_the_adapter_verifies_a_wss_url_it_is_given_no_context_for(certificates, controller) -> None:
    context = transport.check_context("wss://controller.example/", None)
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)
    async with terminating(controller, certificates, "loopback") as port:
        with pytest.raises(ssl.SSLCertVerificationError):
            async with transport.dial(f"wss://127.0.0.1:{port}"):
                pass


def test_a_context_that_skips_the_hostname_is_refused() -> None:
    context = ssl.create_default_context()
    context.check_hostname = False
    with pytest.raises(transport.TransportRefusal) as caught:
        transport.dial("wss://controller.example/", ssl=context)
    assert caught.value.reason == "unverified_tls"


@pytest.mark.parametrize(
    ("url", "change"),
    [
        ("wss://controller.example", {"verify": False}),
        ("wss://controller.example", {"tls_verify": False}),
        ("wss://controller.example", {"insecure": True}),
        ("wss://controller.example", {"check_hostname": False}),
        ("wss://controller.example", {"ca_file": False}),
        ("ws://controller.example", {"ca_file": "/etc/ca.pem"}),  # it would protect nothing
    ],
    ids=["verify", "tls-verify", "insecure", "check-hostname", "ca-file-off", "ca-file-for-ws"],
)
def test_a_configuration_that_would_disable_verification_is_refused(node, capsys, url, change) -> None:
    written = node.config(url) | change
    node.config_file.write_bytes(codec.canonical_dumps(written))

    assert worker_start.main([str(node.config_file)]) == worker_start.EXIT_BAD_CONFIG
    assert capsys.readouterr().err.startswith("worker: bad config: ")


@pytest.mark.parametrize("content", [None, "", "no certificate here\n"], ids=["absent", "empty", "not-a-certificate"])
def test_a_start_whose_ca_file_cannot_be_loaded_is_refused_before_anything_is_written(
    node, tmp_path, capsys, content
) -> None:
    ca_file = tmp_path / "ca.pem"
    if content is not None:
        ca_file.write_text(content)
    configure_ca(node, ca_file)
    node.config("wss://controller.example")

    def state() -> dict:
        return {path: path.read_bytes() for path in node.state.rglob("*") if path.is_file()}

    before = state()
    assert worker_start.main([str(node.config_file)]) == worker_start.EXIT_BAD_CONFIG
    assert capsys.readouterr().err.startswith("worker: bad config: ca_file cannot be loaded: ")
    assert (state(), node.asked) == (before, [])
