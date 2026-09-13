import os

from kintsugi.cli import load_dot_env


def test_load_dot_env(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-123\n"
        'export LANGFUSE_PUBLIC_KEY="pk-lf-abc"\n'
        "SINGLE_QUOTED='v1'\n"
        "INLINE=value # a comment\n"
        "# commented = out\n"
        "NO_EQUALS\n"
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "shell-wins")
    load_dot_env(str(tmp_path))
    # Existing environment variables win — .env never overrides the shell.
    assert os.environ["ANTHROPIC_API_KEY"] == "shell-wins"
    assert os.environ["LANGFUSE_PUBLIC_KEY"] == "pk-lf-abc"
    assert os.environ["SINGLE_QUOTED"] == "v1"
    assert os.environ["INLINE"] == "value"
    assert "NO_EQUALS" not in os.environ


def test_load_dot_env_missing_or_broken(tmp_path):
    # No .env at all.
    load_dot_env(str(tmp_path))
    # A directory named .env makes open() throw — still no crash.
    (tmp_path / ".env").mkdir()
    load_dot_env(str(tmp_path))
