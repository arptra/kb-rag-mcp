from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from gigacode_api import __main__ as launcher_module
from gigacode_api.config import Settings


@pytest.fixture(scope="module")
def tls_material(tmp_path_factory):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl executable is needed to generate temporary TLS test material")
    directory = tmp_path_factory.mktemp("gigacode-api-tls")
    cert = directory / "fullchain.pem"
    key = directory / "privkey.pem"
    root_cert = directory / "root-ca.pem"
    root_key = directory / "root-ca-key.pem"
    leaf_cert = directory / "leaf.pem"
    leaf_csr = directory / "leaf.csr"
    wrong_key = directory / "unrelated-key.pem"
    encrypted_key = directory / "encrypted-key.pem"
    password = "test-only-tls-password"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=Temporary Test Root", "-keyout", str(root_key), "-out", str(root_cert)],
        check=True, capture_output=True, timeout=30,
    )
    subprocess.run(
        [openssl, "req", "-new", "-newkey", "rsa:2048", "-nodes",
         "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(leaf_csr)],
        check=True, capture_output=True, timeout=30,
    )
    subprocess.run(
        [openssl, "x509", "-req", "-in", str(leaf_csr), "-CA", str(root_cert),
         "-CAkey", str(root_key), "-CAcreateserial", "-days", "1", "-out", str(leaf_cert)],
        check=True, capture_output=True, timeout=30,
    )
    subprocess.run(
        [openssl, "verify", "-CAfile", str(root_cert), str(leaf_cert)],
        check=True, capture_output=True, timeout=30,
    )
    cert.write_bytes(leaf_cert.read_bytes() + root_cert.read_bytes())
    subprocess.run(
        [openssl, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
         "-out", str(wrong_key)],
        check=True, capture_output=True, timeout=30,
    )
    subprocess.run(
        [openssl, "pkey", "-in", str(key), "-aes-256-cbc", "-out", str(encrypted_key),
         "-passout", "stdin"],
        input=password + "\n", text=True, check=True, capture_output=True, timeout=30,
    )
    return SimpleNamespace(
        cert=cert, key=key, wrong_key=wrong_key, encrypted_key=encrypted_key,
        password=password,
    )


@pytest.fixture
def launch(monkeypatch):
    for key in os.environ:
        if key.startswith("GIGACODE_API_"):
            monkeypatch.delenv(key)
    state = SimpleNamespace(calls=[], settings=None, app=object())

    def create_app(settings):
        state.settings = settings
        return state.app

    def run(app, **kwargs):
        state.calls.append((app, kwargs))

    monkeypatch.setattr(launcher_module, "create_app", create_app)
    monkeypatch.setattr(launcher_module.uvicorn, "run", run)

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["gigacode-api", *map(str, args)])
        launcher_module.main()
        return state

    return invoke, state


def test_http_launch_without_tls_keeps_existing_defaults(launch):
    invoke, state = launch
    invoke()
    assert len(state.calls) == 1
    app, kwargs = state.calls[0]
    assert app is state.app
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8790
    assert not kwargs.get("ssl_certfile")
    assert not kwargs.get("ssl_keyfile")
    assert not kwargs.get("ssl_keyfile_password")


def test_real_leaf_and_issuer_fullchain_passes_tls_preflight(tls_material):
    assert tls_material.cert.read_text().count("-----BEGIN CERTIFICATE-----") == 2
    launcher_module.validate_tls(Settings(
        ssl_certfile=tls_material.cert, ssl_keyfile=tls_material.key,
    ))


@pytest.mark.parametrize("provided", ["ssl_certfile", "ssl_keyfile"])
def test_settings_require_certificate_and_key_together(provided):
    with pytest.raises(ValidationError):
        Settings(**{provided: Path("one-half.pem")})


def test_settings_merge_environment_and_cli_overrides_before_pair_validation(
    launch, tls_material, monkeypatch,
):
    monkeypatch.setenv("GIGACODE_API_SSL_CERTFILE", str(tls_material.cert))
    settings = Settings.from_env({"ssl_keyfile": tls_material.key})
    assert settings.ssl_certfile == tls_material.cert
    assert settings.ssl_keyfile == tls_material.key


@pytest.mark.parametrize("env_field,cli_flag", [
    ("SSL_CERTFILE", "--ssl-keyfile"),
    ("SSL_KEYFILE", "--ssl-certfile"),
])
def test_launcher_accepts_tls_pair_split_between_env_and_cli(
    launch, tls_material, monkeypatch, env_field, cli_flag,
):
    invoke, state = launch
    env_path = tls_material.cert if env_field == "SSL_CERTFILE" else tls_material.key
    cli_path = tls_material.key if env_field == "SSL_CERTFILE" else tls_material.cert
    monkeypatch.setenv("GIGACODE_API_" + env_field, str(env_path))
    invoke(cli_flag, cli_path)
    app, kwargs = state.calls[0]
    assert app is state.app
    assert Path(kwargs["ssl_certfile"]) == tls_material.cert
    assert Path(kwargs["ssl_keyfile"]) == tls_material.key


def test_explicit_cli_paths_override_invalid_environment_paths(launch, tls_material, monkeypatch):
    invoke, state = launch
    monkeypatch.setenv("GIGACODE_API_SSL_CERTFILE", "/nonexistent/env-certificate.pem")
    monkeypatch.setenv("GIGACODE_API_SSL_KEYFILE", "/nonexistent/env-private-key.pem")
    invoke("--ssl-certfile", tls_material.cert, "--ssl-keyfile", tls_material.key)
    assert len(state.calls) == 1
    kwargs = state.calls[0][1]
    assert Path(kwargs["ssl_certfile"]) == tls_material.cert
    assert Path(kwargs["ssl_keyfile"]) == tls_material.key


@pytest.mark.parametrize("missing", ["certificate", "key"])
def test_half_configured_tls_fails_before_uvicorn_and_hides_password(
    launch, tls_material, monkeypatch, capsys, missing,
):
    invoke, state = launch
    monkeypatch.setenv("GIGACODE_API_SSL_KEYFILE_PASSWORD", tls_material.password)
    args = (
        ("--ssl-keyfile", tls_material.key) if missing == "certificate"
        else ("--ssl-certfile", tls_material.cert)
    )
    with pytest.raises(SystemExit) as failure:
        invoke(*args)
    assert failure.value.code == 2
    assert not state.calls
    assert tls_material.password not in capsys.readouterr().err


@pytest.mark.parametrize("problem", ["missing-cert", "directory-cert", "invalid-pem", "wrong-key"])
def test_bad_tls_material_is_rejected_before_binding(launch, tls_material, tmp_path, problem):
    invoke, state = launch
    cert, key = tls_material.cert, tls_material.key
    if problem == "missing-cert":
        cert = tmp_path / "not-present.pem"
    elif problem == "directory-cert":
        cert = tmp_path
    elif problem == "invalid-pem":
        cert = tmp_path / "bad.pem"
        cert.write_text("this is not a PEM certificate")
    elif problem == "wrong-key":
        key = tls_material.wrong_key
    with pytest.raises(SystemExit) as failure:
        invoke("--ssl-certfile", cert, "--ssl-keyfile", key)
    assert failure.value.code == 2
    assert not state.calls


def test_encrypted_private_key_password_is_forwarded_but_not_in_settings_repr(
    launch, tls_material, monkeypatch, capsys,
):
    invoke, state = launch
    monkeypatch.setenv("GIGACODE_API_SSL_KEYFILE_PASSWORD", tls_material.password)
    invoke("--ssl-certfile", tls_material.cert, "--ssl-keyfile", tls_material.encrypted_key)
    kwargs = state.calls[0][1]
    assert kwargs["ssl_keyfile_password"] == tls_material.password
    assert tls_material.password not in repr(state.settings)
    captured = capsys.readouterr()
    assert tls_material.password not in captured.err + captured.out


@pytest.mark.parametrize("password", [None, "wrong-test-password"])
def test_encrypted_key_without_valid_password_fails_without_binding_or_secret_leak(
    launch, tls_material, monkeypatch, capsys, password,
):
    invoke, state = launch
    if password is not None:
        monkeypatch.setenv("GIGACODE_API_SSL_KEYFILE_PASSWORD", password)
    with pytest.raises(SystemExit) as failure:
        invoke("--ssl-certfile", tls_material.cert, "--ssl-keyfile", tls_material.encrypted_key)
    assert failure.value.code == 2
    assert not state.calls
    captured = capsys.readouterr()
    if password:
        assert password not in captured.err + captured.out


@pytest.mark.parametrize("legacy_key", [None, "legacy-api-key"])
@pytest.mark.parametrize("tls_enabled", [False, True])
def test_public_bind_needs_no_api_key_even_with_legacy_env(
    launch, tls_material, monkeypatch, legacy_key, tls_enabled,
):
    invoke, state = launch
    if legacy_key is not None:
        monkeypatch.setenv("GIGACODE_API_API_KEY", legacy_key)
    args = ["--host", "0.0.0.0"]
    if tls_enabled:
        args.extend(["--ssl-certfile", tls_material.cert, "--ssl-keyfile", tls_material.key])
    invoke(*args)
    assert len(state.calls) == 1
    assert state.calls[0][1]["host"] == "0.0.0.0"
    assert "api_key" not in state.settings.model_dump()
