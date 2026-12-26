"""Test-only policy key and synthetic v4 decisions."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import secrets
import pytest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sovereign_workbench import adapters, staging

KEY = Ed25519PrivateKey.generate()
PUBLIC = KEY.public_key().public_bytes_raw().hex()


def settings(root):
    return {"SKW_REQUESTER_ID": "test", "SKW_SOVEREIGN_VERIFYING_KEY": PUBLIC,
            "SKW_GRANT_LEDGER": str(root / "test-grants.db")}


def sign(proposal, approved=True, version="v4"):
    bounded = dict(proposal, requester_identity="test", authorization_nonce=secrets.token_hex(32))
    encoded = json.dumps(bounded, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    now = datetime.now(timezone.utc) - timedelta(seconds=1)
    receipt = dict(contract_version="sovereign.authorization.receipt." + version,
                   authorized=approved, operation=proposal["operation"], target=proposal["target"],
                   grant_id=secrets.token_hex(32), capability_request_id=secrets.token_hex(32),
                   proposal_sha256=sha256(encoded).hexdigest(), policy_id="synthetic",
                   requester_identity="test", authorization_nonce=bounded["authorization_nonce"],
                   issued_at=now.isoformat(), expires_at=(now + timedelta(minutes=5)).isoformat(),
                   verifying_key=PUBLIC)
    receipt["signature"] = KEY.sign(adapters._receipt_payload(receipt)).hex()
    return receipt


def grant(plan, rollback=False):
    return sign(staging.staging_proposal(plan, rollback=rollback))


@pytest.fixture(autouse=True)
def stage_keys(tmp_path, monkeypatch):
    for name, value in settings(tmp_path).items():
        monkeypatch.setenv(name, value)
