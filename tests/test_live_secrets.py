import os

from pa_evals.live.secrets import load


def test_env_file_sets_missing_keys_only(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# keys\nexport PA_T_A="one"\nPA_T_B=two\nPA_T_C=file\nnot a line\n')
    monkeypatch.setenv("PA_T_C", "shell")
    monkeypatch.delenv("PA_T_A", raising=False)
    monkeypatch.delenv("PA_T_B", raising=False)
    assert sorted(load(f)) == ["PA_T_A", "PA_T_B"]
    assert (os.environ["PA_T_A"], os.environ["PA_T_B"], os.environ["PA_T_C"]) == ("one", "two", "shell")
    for k in ("PA_T_A", "PA_T_B"):
        monkeypatch.delenv(k)
