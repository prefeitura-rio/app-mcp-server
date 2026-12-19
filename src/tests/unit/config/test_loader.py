"""Carregamento do `.env` para `os.environ` (CHATR-156 e CHATR-157)."""

import os
import runpy

import pytest

from src.config import loader
from src.utils.infisical import getenv_or_action

VARIAVEIS_DO_SGRC = ("SGRC_URL", "SGRC_AUTHORIZATION_HEADER", "SGRC_BODY_TOKEN")


@pytest.fixture(autouse=True)
def ambiente_isolado(monkeypatch, tmp_path):
    """Roda de um diretório vazio e desfaz o que o dotenv exportar."""
    (tmp_path / "src" / "config").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for nome in ("CHATR156_VAR", *VARIAVEIS_DO_SGRC):
        os.environ.pop(nome, None)
    loader.load_dotenv.cache_clear()
    yield
    loader.load_dotenv.cache_clear()


def test_exporta_para_os_environ():
    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")

    assert loader.load_dotenv() is True
    assert os.environ["CHATR156_VAR"] == "do-arquivo"


def test_precedencia_ambiente_arquivo_default():
    assert getenv_or_action("CHATR156_VAR", default="padrao") == "padrao"

    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")
    loader.load_dotenv.cache_clear()
    loader.load_dotenv()
    assert getenv_or_action("CHATR156_VAR", default="padrao") == "do-arquivo"

    os.environ["CHATR156_VAR"] = "do-ambiente"
    loader.load_dotenv.cache_clear()
    loader.load_dotenv()
    assert getenv_or_action("CHATR156_VAR", default="padrao") == "do-ambiente"


def test_carrega_uma_unica_vez():
    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")
    loader.load_dotenv()
    del os.environ["CHATR156_VAR"]

    loader.load_dotenv()

    assert "CHATR156_VAR" not in os.environ


def test_sem_arquivo_nao_falha():
    assert loader.load_dotenv() is False


def test_env_da_raiz_nao_e_mais_lido(tmp_path):
    """Havia um segundo parser que lia `.env` na raiz sem exportar."""
    (tmp_path / ".env").write_text("CHATR156_VAR=da-raiz\n")

    loader.load_dotenv()

    assert getenv_or_action("CHATR156_VAR", action="ignore") is None


def test_prefeitura_rio_enxerga_as_sgrc_do_arquivo():
    """O pacote lê as `SGRC_*` de `os.environ` só ao abrir o chamado.

    Trocar a exportação pelo `env_file` do pydantic quebraria aqui, e em uso só
    apareceria quando alguém abrisse um chamado de poda.
    """
    from prefeitura_rio.core import settings as settings_do_pacote

    loader.ARQUIVO_ENV.write_text(
        "SGRC_URL=https://sgrc.teste.local/\n"
        'SGRC_AUTHORIZATION_HEADER="Basic sintetico"\n'
        "SGRC_BODY_TOKEN=token-sintetico\n"
    )
    with pytest.raises(ValueError, match="SGRC_URL"):
        settings_do_pacote.SGRC_URL

    loader.load_dotenv()

    assert settings_do_pacote.SGRC_URL == "https://sgrc.teste.local"
    assert settings_do_pacote.SGRC_AUTHORIZATION_HEADER == "Basic sintetico"
    assert settings_do_pacote.SGRC_BODY_TOKEN == "token-sintetico"


def test_preflight_carrega_o_arquivo_no_import():
    from src.health import preflight

    loader.ARQUIVO_ENV.write_text("CHATR156_VAR=do-arquivo\n")
    loader.load_dotenv.cache_clear()

    # Executa uma cópia: um `reload` trocaria o módulo para o resto da suíte.
    runpy.run_path(preflight.__file__)

    assert os.environ["CHATR156_VAR"] == "do-arquivo"
