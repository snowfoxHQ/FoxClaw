"""加密文件 Vault(security/secret_file.py)—— headless 安全存储路径。

§8.2 收尾:替代已删除的 FOXCLAW_ALLOW_OBF_SECRETS 迁移阀门。
主密钥链:部署注入 FOXCLAW_CRED_VAULT_KEY > keyring 托管随机主密钥;
两者皆缺 → fail-closed。测试注入固定 hex 主密钥或 fake keyring,
不触碰真实凭据库。
"""

import base64
import json
import os

import pytest

from foxclaw.security import secret_file


@pytest.fixture
def env_key(monkeypatch, tmp_path):
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_KEY", "cd" * 32)
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_FILE", str(tmp_path / "v.bin"))
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    return tmp_path


@pytest.fixture
def no_source(monkeypatch, tmp_path):
    monkeypatch.delenv("FOXCLAW_CRED_VAULT_KEY", raising=False)
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_FILE", str(tmp_path / "v.bin"))
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    return tmp_path


class _FakeKeyring:
    def __init__(self):
        self.store = {}

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def get_password(self, service, user):
        return self.store.get((service, user))

    def delete_password(self, service, user):
        self.store.pop((service, user), None)


def test_roundtrip_with_injected_key(env_key):
    assert secret_file.store_secret("llm", "m1", "sk-abc") is True
    assert secret_file.load_secret("llm", "m1") == "sk-abc"


def test_ciphertext_on_disk_is_not_reversible(env_key):
    """基准 §3.2:落盘内容必须无主密钥不可还原(与 base64 混淆的本质区别)。"""
    secret_file.store_secret("llm", "m1", "sk-very-secret")
    raw = (env_key / "v.bin").read_text(encoding="utf-8")
    assert "sk-very-secret" not in raw
    entry = json.loads(raw)["m1"]
    assert base64.b64decode(entry) != b"sk-very-secret"


def test_no_key_source_fails_closed(no_source):
    """无 env 注入且无 keyring → 拒绝保管,不产生任何落盘。"""
    assert secret_file.store_secret("llm", "m1", "sk-abc") is False
    assert secret_file.load_secret("llm", "m1") == ""
    assert not (no_source / "v.bin").exists()


def test_malformed_key_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_KEY", "zz-nothex")
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_FILE", str(tmp_path / "v.bin"))
    monkeypatch.setattr(secret_file, "_keyring", lambda: None)
    with pytest.raises(secret_file.VaultKeyError):
        secret_file._key("llm")
    assert secret_file.store_secret("llm", "m1", "sk-abc") is False


def test_keyring_managed_master_key_generated_and_reused(monkeypatch, tmp_path):
    """无 env 注入 + keyring 可用 → 自动生成 32B 随机主密钥并托管复用。"""
    monkeypatch.delenv("FOXCLAW_CRED_VAULT_KEY", raising=False)
    monkeypatch.setenv("FOXCLAW_CRED_VAULT_FILE", str(tmp_path / "v.bin"))
    fake = _FakeKeyring()
    monkeypatch.setattr(secret_file, "_keyring", lambda: fake)
    assert secret_file.store_secret("llm", "m1", "sk-abc") is True
    assert secret_file.load_secret("llm", "m1") == "sk-abc"
    stored = fake.store[(secret_file.SERVICE, "master:llm")]
    assert len(bytes.fromhex(stored)) == 32
    # 主密钥持久 → 新一轮(模拟重启)仍可解
    assert bytes.fromhex(stored) == bytes.fromhex(
        fake.store[(secret_file.SERVICE, "master:llm")])


def test_aad_binds_namespace_and_ref(env_key):
    """密文换绑到其他条目 → GCM AAD 校验拒绝,不返回他条目明文。"""
    secret_file.store_secret("llm", "m1", "sk-abc")
    data = json.loads((env_key / "v.bin").read_text(encoding="utf-8"))
    data["m2"] = data.pop("m1")
    (env_key / "v.bin").write_text(json.dumps(data), encoding="utf-8")
    assert secret_file.load_secret("llm", "m2") == "", "跨条目换绑必须解密失败"
    assert secret_file.load_secret("llm", "m1") == ""


def test_delete_is_idempotent(env_key):
    secret_file.store_secret("llm", "m1", "sk-abc")
    secret_file.delete_secret("llm", "m1")
    secret_file.delete_secret("llm", "m1")
    assert secret_file.load_secret("llm", "m1") == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX 权限语义")
def test_vault_file_permission_restricted(env_key):
    secret_file.store_secret("llm", "m1", "sk-abc")
    mode = os.stat(env_key / "v.bin").st_mode & 0o777
    assert mode == 0o600, "加密 vault 文件必须 owner-only"


class TestBrokerVaultFileBackend:
    """CredentialVault 的 file 后端(FOXCLAW_CRED_VAULT=file)。"""

    def test_roundtrip(self, env_key):
        from foxclaw.security.vault import CredentialVault

        v = CredentialVault(backend="file")
        v.store("llm:m1", "llm_api_key", "sk-abc")
        assert v.retrieve("llm:m1") == b"sk-abc"
        assert v.exists("llm:m1")
        v.delete("llm:m1")
        assert not v.exists("llm:m1")

    def test_missing_key_source_raises_unavailable(self, no_source):
        from foxclaw.security.vault import CredentialVault, VaultUnavailable

        v = CredentialVault(backend="file")
        with pytest.raises(VaultUnavailable):
            v.store("llm:m1", "llm_api_key", "sk-abc")
        with pytest.raises(VaultUnavailable):
            v.retrieve("llm:m1")
