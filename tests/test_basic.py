from __future__ import annotations

import pytest

from nl2cmd import config as C
from nl2cmd import lifecycle as L
from nl2cmd.cli import main


@pytest.fixture(autouse=True)
def xdg(tmp_path, monkeypatch):
    for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(k, str(tmp_path / k.lower()))
    monkeypatch.setenv("ZDOTDIR", str(tmp_path / "zd"))
    (tmp_path / "zd").mkdir()
    return tmp_path


def test_config_defaults_and_set():
    p, created = C.ensure_file()
    assert created and C.load().mode == "idle" and C.load().key == "^X^G"
    C.set_value("mode", '"fresh"')
    assert C.load().mode == "fresh"
    assert C.ensure_file() == (p, False)


def test_config_rejects_bad_mode():
    C.ensure_file()
    C.set_value("mode", '"always"')
    with pytest.raises(C.ConfigError):
        C.load()


def test_config_ignores_unknown_key(capsys):
    C.ensure_file()
    C.set_value("future_option", "1")
    assert C.load().mode == "idle"


def test_zshrc_line_idempotent_and_removed(xdg):
    rc = xdg / "zd" / ".zshrc"
    rc.write_text("export A=1\n")
    for _ in range(3):
        L.install_zshrc(lambda m: None)
    text = rc.read_text()
    assert text.count(L.ZSHRC_MARK) == 1 and text.startswith("export A=1\n")
    L.remove_zshrc(lambda m: None)
    assert rc.read_text() == "export A=1\n"


def test_units_per_mode():
    cfg = C.Config(mode="idle", idle_minutes=7)
    u = L.render_units(cfg)
    assert set(u) == {"nl2cmd.socket", "nl2cmd-proxy.service", "nl2cmd-llama.service"}
    assert "--exit-idle-time=7min" in u["nl2cmd-proxy.service"]
    assert "StopWhenUnneeded=yes" in u["nl2cmd-llama.service"]
    assert f"--port {cfg.port + 1}" in u["nl2cmd-llama.service"]
    r = L.render_units(C.Config(mode="resident"))
    assert set(r) == {"nl2cmd-llama.service"} and "[Install]" not in r["nl2cmd-llama.service"]
    assert L.render_units(C.Config(mode="fresh")) == {}


def test_flagcheck_catches_invented_option():
    from nl2cmd import flagcheck as F

    assert not F.check("ls --frobnicate").ok
    assert F.check("ls -la").ok


def test_ask_server_down_zle(capsys):
    C.ensure_file()
    C.set_value("mode", '"resident"')
    C.set_value("port", "1")
    assert main(["ask", "--zle", "list files"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("E") and "nl2cmd start" in out
