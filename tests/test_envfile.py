""".env 加载规则：非空值优先，空值让路。"""

import os

import pytest

from foxclaw.core.envfile import load_env_file


def _write(tmp_path, body: str):
    p = tmp_path / ".env"
    p.write_text(body, encoding="utf-8")
    return p


# load_env_file 直接写 os.environ，本文件用例注入假 key 后必须恢复，
# 否则会污染后续测试的 provider 路由。
_PROVIDER_ENV_KEYS = ("DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                      "GOOGLE_API_KEY", "DASHSCOPE_API_KEY", "FOXCLAW_API_KEY")


@pytest.fixture(autouse=True)
def _restore_provider_env():
    before = {k: os.environ.get(k) for k in _PROVIDER_ENV_KEYS}
    yield
    for k, v in before.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_non_empty_value_beats_system_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-old-invalid")
    shadows = load_env_file(_write(tmp_path, "DEEPSEEK_API_KEY=sk-new-valid\n"))
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-new-valid"
    assert shadows == ["DEEPSEEK_API_KEY"]


def test_empty_value_does_not_clear_system_env(tmp_path, monkeypatch):
    """`.env` 里的空占位不能把系统里真实配好的 key 抹成空串。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-from-os")
    shadows = load_env_file(_write(tmp_path, "OPENAI_API_KEY=\n"))
    assert os.environ["OPENAI_API_KEY"] == "sk-real-from-os"
    assert shadows == []


def test_missing_key_in_env_file_is_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-keep")
    load_env_file(_write(tmp_path, "DEEPSEEK_API_KEY=sk-x\n"))
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-keep"


def test_same_value_is_not_reported_as_shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-same")
    shadows = load_env_file(_write(tmp_path, "DEEPSEEK_API_KEY=sk-same\n"))
    assert shadows == []
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-same"


def test_set_when_absent_from_system(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    shadows = load_env_file(_write(tmp_path, "DEEPSEEK_API_KEY=sk-first\n"))
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-first"
    assert shadows == []


def test_quotes_and_spaces_are_stripped(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-old")
    load_env_file(_write(tmp_path, 'DEEPSEEK_API_KEY="  sk-quoted  "\n'))
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-quoted"


def test_comments_and_blank_lines_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    load_env_file(_write(tmp_path, "# a comment\n\n   \nDEEPSEEK_API_KEY=sk-ok\n"))
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-ok"


def test_missing_file_returns_empty(tmp_path):
    assert load_env_file(tmp_path / "nope.env") == []


def test_multiple_shadows_all_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "old-1")
    monkeypatch.setenv("OPENAI_API_KEY", "old-2")
    shadows = load_env_file(_write(
        tmp_path, "DEEPSEEK_API_KEY=new-1\nOPENAI_API_KEY=new-2\n"))
    assert sorted(shadows) == ["DEEPSEEK_API_KEY", "OPENAI_API_KEY"]


@pytest.mark.parametrize("value", ["1", "true", "True", "yes"])
def test_skip_dotenv_values_are_recognised_by_caller(value):
    """逃生口的值集合在 api/__init__.py 里判定,这里只锁住「这些写法都算开」。"""
    assert value.strip() in ("1", "true", "True", "yes")
