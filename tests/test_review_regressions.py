"""Regression tests for code-review security and correctness fixes in positronic-serve."""
from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from positronic_serve.audit import deny_bound_mismatch
from positronic_serve.auth import (
    BoundKeyManager,
    SingleKeyManager,
    host_matches_domain,
    mint_bound_token,
)
from positronic_serve.config import load_config
from positronic_serve.federation import _call_peer, rrf_fuse


def test_single_key_manager_rejects_empty_key():
    with pytest.raises(ValueError):
        SingleKeyManager("")
    mgr = SingleKeyManager("secret-123")
    assert mgr.validate("secret-123") is True
    assert mgr.validate("secret-124") is False
    assert mgr.validate(None) is False


def test_host_matches_domain_strict_brackets_and_ports():
    assert host_matches_domain("example.com:2114", "example.com") is True
    assert host_matches_domain("[::1]:2114", "::1") is True
    assert host_matches_domain("[localhost]evil.com", "localhost") is False
    assert host_matches_domain("example.com:abc", "example.com") is False


def test_bound_token_exp_nbf_and_oversize_sig():
    priv = Ed25519PrivateKey.generate()
    mgr = BoundKeyManager(priv.public_key())
    expired = mint_bound_token(priv, {
        "allowed_subnet": "127.0.0.0/8",
        "allowed_domain": "localhost",
        "exp": int(time.time()) - 10,
    })
    assert mgr.inspect(expired) is None
    valid = mint_bound_token(priv, {
        "allowed_subnet": "127.0.0.0/8",
        "allowed_domain": "localhost",
        "exp": int(time.time()) + 60,
    })
    assert mgr.inspect(valid) is not None
    hdr, claims, _sig = valid.split(".")
    assert mgr.inspect(f"{hdr}.{claims}.{'A' * 200}") is None


def test_rrf_fuse_deduplicates_within_single_peer():
    dup_peer = [
        {"episode_id": "e1", "source_host": "peer1"},
        {"episode_id": "e1", "source_host": "peer1"},
        {"episode_id": "e1", "source_host": "peer1"},
    ]
    honest_peer = [
        {"episode_id": "e2", "source_host": "peer2"},
    ]
    local = [
        {"episode_id": "e2", "source_host": "local"},
    ]
    res = rrf_fuse([dup_peer, honest_peer, local], k=5)
    assert res[0]["episode_id"] == "e2"


def test_call_peer_rejects_non_http_schemes():
    with pytest.raises(ValueError):
        _call_peer("file:///etc/passwd", "test", timeout=1.0, key=None)


def test_load_config_deep_copies_defaults(tmp_path: Path):
    c1 = load_config(tmp_path)
    c1["peers"].append("http://example.com:2114")
    c2 = load_config(tmp_path)
    assert c2["peers"] == []


def test_audit_log_caps_fields_and_sets_0600(tmp_path: Path):
    deny_bound_mismatch(
        {"dir": str(tmp_path)},
        origin="127.0.0.1",
        claims={"allowed_subnet": "10.0.0.0/8", "allowed_domain": "localhost"},
        path="/" + "a" * 500,
        forwarded_for="1.2.3.4, " * 100,
        host="evil.example",
        reason="domain_mismatch",
    )
    log = tmp_path / "audit.log"
    assert log.exists()
    mode = stat.S_IMODE(os.stat(log).st_mode)
    assert mode == 0o600
    import json
    rec = json.loads(log.read_text().strip())
    assert len(rec["path"]) == 256
    assert len(rec["forwarded_for"]) == 256
    assert rec["reason"] == "domain_mismatch"
    assert rec["host"] == "evil.example"
