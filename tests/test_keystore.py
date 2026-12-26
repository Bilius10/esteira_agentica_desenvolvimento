"""Guarda das chaves das conexões: permissões, gravação atômica, pasta compartilhada, ids
inválidos e Windows."""
import os
import stat
import uuid
from pathlib import Path

import pytest

import app.config as app_config
from app.processes import keystore

KEY = "sk-teste-SEGREDO-ABCD1234"


@pytest.fixture
def keys(monkeypatch, tmp_path):
    folder = tmp_path / "cofre" / "chaves"
    monkeypatch.setattr(app_config.settings, "keys_dir", str(folder))
    return folder


def _id():
    return str(uuid.uuid4())


def test_save_e_load_devolvem_a_chave(keys):
    cid = _id()
    assert keystore.load(cid) is None
    assert keystore.has_key(cid) is False and keystore.suffix(cid) == ""
    assert not keys.exists()             # a pasta só nasce na primeira gravação
    keystore.save(cid, KEY)
    assert keystore.keys_dir() == keys
    assert keystore.load(cid) == KEY
    assert keystore.has_key(cid) is True
    assert keystore.suffix(cid) == "1234"
    assert (keys / cid).read_text(encoding="utf-8") == KEY


def test_load_tira_as_quebras_de_linha_das_pontas(keys):
    cid = _id()
    keys.mkdir(parents=True)
    (keys / cid).write_text(KEY + "\n", encoding="utf-8")
    assert keystore.load(cid) == KEY and keystore.suffix(cid) == "1234"


@pytest.mark.skipif(os.name == "nt", reason="permissões POSIX")
def test_pasta_0700_e_arquivo_0600(keys):
    cid = _id()
    keystore.save(cid, KEY)
    assert stat.S_IMODE(keys.stat().st_mode) == 0o700
    assert stat.S_IMODE((keys / cid).stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="permissões POSIX")
def test_pasta_antiga_0755_fica_0700(keys):
    keys.mkdir(parents=True)
    keys.chmod(0o755)
    keystore.save(_id(), KEY)
    assert stat.S_IMODE(keys.stat().st_mode) == 0o700


def test_gravar_de_novo_substitui_e_nao_deixa_temporario(keys):
    cid = _id()
    keystore.save(cid, KEY)
    keystore.save(cid, "sk-outra-chave-9876")
    assert keystore.load(cid) == "sk-outra-chave-9876"
    assert keystore.suffix(cid) == "9876"
    assert os.listdir(keys) == [cid]     # o teste pode listar a pasta; o código não


def test_arquivo_de_outra_instalacao_fica_intacto(keys):
    keys.mkdir(parents=True)
    other = _id()
    (keys / other).write_text("chave de outra instalação", encoding="utf-8")
    cid = _id()
    keystore.save(cid, KEY)
    keystore.delete(cid)
    assert (keys / other).read_text(encoding="utf-8") == "chave de outra instalação"
    assert sorted(os.listdir(keys)) == [other]


def test_nunca_lista_a_pasta(keys, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("o keystore não pode listar a pasta de chaves")
    monkeypatch.setattr(os, "listdir", forbidden)
    monkeypatch.setattr(os, "scandir", forbidden)
    monkeypatch.setattr(Path, "glob", forbidden)
    monkeypatch.setattr(Path, "iterdir", forbidden)
    cid = _id()
    keystore.save(cid, KEY)
    assert keystore.load(cid) == KEY
    assert keystore.suffix(cid) == "1234" and keystore.has_key(cid) is True
    keystore.delete(cid)
    assert keystore.load(cid) is None


def test_delete_de_chave_inexistente_nao_falha(keys):
    cid = _id()
    keystore.delete(cid)
    keystore.save(cid, KEY)
    keystore.delete(cid)
    keystore.delete(cid)
    assert keystore.load(cid) is None and keystore.has_key(cid) is False
    assert not (keys / cid).exists()


@pytest.mark.parametrize("bad", ["../x", "abc", "", "../" + str(uuid.uuid4()),
                                 "{" + str(uuid.uuid4()) + "}", uuid.uuid4().hex, None])
def test_id_invalido_e_recusado_sem_criar_nada(keys, tmp_path, bad):
    actions = (lambda: keystore.save(bad, KEY), lambda: keystore.load(bad),
               lambda: keystore.delete(bad), lambda: keystore.has_key(bad),
               lambda: keystore.suffix(bad))
    for action in actions:
        with pytest.raises(keystore.KeyStoreError) as err:
            action()
        assert "SEGREDO" not in str(err.value)
    assert not keys.exists()
    assert not (tmp_path / "cofre" / "x").exists() and not (tmp_path / "x").exists()


def test_no_windows_nao_usa_chmod(keys, monkeypatch):
    def no_chmod(*args, **kwargs):
        raise AssertionError("chmod não pode ser chamado no Windows")
    monkeypatch.setattr(keystore, "_IS_WINDOWS", True)
    monkeypatch.setattr(os, "chmod", no_chmod)
    cid = _id()
    keystore.save(cid, KEY)
    keystore.save(cid, "sk-outra-chave-9876")
    assert keystore.load(cid) == "sk-outra-chave-9876"


def test_falha_no_meio_apaga_o_temporario_sem_vazar_a_chave(keys, monkeypatch):
    cid = _id()
    keystore.save(cid, "chave-antiga-0000")

    def broken(src, dst):
        raise OSError("disco cheio")
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(keystore.KeyStoreError) as err:
        keystore.save(cid, KEY)
    assert "SEGREDO" not in str(err.value)
    assert os.listdir(keys) == [cid]
    assert keystore.load(cid) == "chave-antiga-0000"
