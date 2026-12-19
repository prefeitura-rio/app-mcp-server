"""Carregamento do `.env` para `os.environ` (CHATR-156)."""

import os

import pytest

from src.config import loader


@pytest.fixture(autouse=True)
def ambiente_isolado(monkeypatch, tmp_path):
    """Aponta para um `.env` de teste e desfaz o que o dotenv exportar."""
    monkeypatch.setattr(loader, "ARQUIVO_ENV", tmp_path / ".env")
    monkeypatch.setattr(os, "environ", os.environ.copy())
    os.environ.pop("CHATR156_VAR", None)
    loader.load_dotenv.cache_clear()
    yield
    loader.load_dotenv.cache_clear()


def test_exporta_para_os_environ():
    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")

    assert loader.load_dotenv() is True
    assert os.environ["CHATR156_VAR"] == "do-arquivo"


def test_ambiente_tem_precedencia_sobre_o_arquivo():
    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")
    os.environ["CHATR156_VAR"] = "do-ambiente"

    loader.load_dotenv()

    assert os.environ["CHATR156_VAR"] == "do-ambiente"


def test_carrega_uma_unica_vez():
    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")
    loader.load_dotenv()
    del os.environ["CHATR156_VAR"]

    loader.load_dotenv()

    assert "CHATR156_VAR" not in os.environ


def test_sem_arquivo_nao_falha():
    assert loader.load_dotenv() is False
