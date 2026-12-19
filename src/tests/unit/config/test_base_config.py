"""Infraestrutura de configuração por contexto (CHATR-156)."""

from typing import Annotated

import pytest
from pydantic import BeforeValidator, ValidationError, model_validator

from src.config import base, settings


@pytest.fixture(autouse=True)
def registro_isolado(monkeypatch):
    """Os contextos de mentira daqui não vazam para o registro real."""
    monkeypatch.setattr(base, "_registro", {})
    monkeypatch.setattr(base, "MODULOS_DE_CONTEXTO", ())
    for nome in ("FILA_URL", "FILA_LIMITE", "FILA_NOMES", "MAPA_TOKEN"):
        monkeypatch.delenv(nome, raising=False)
    base._reset()
    yield
    base._reset()


def _declara_fila():
    class FilaConfig(base.BaseConfig, contexto="fila"):
        FILA_URL: str
        FILA_LIMITE: int = 10

    return FilaConfig


def _declara_mapa():
    class MapaConfig(base.BaseConfig, contexto="mapa"):
        MAPA_TOKEN: str

    return MapaConfig


def test_declarar_o_contexto_nao_exige_as_variaveis():
    assert base._registro == {"fila": _declara_fila()}


def test_fachada_le_o_ambiente_e_converte_o_tipo(monkeypatch):
    _declara_fila()
    monkeypatch.setenv("FILA_URL", "redis://fila")
    monkeypatch.setenv("FILA_LIMITE", "25")

    assert settings.fila.FILA_URL == "redis://fila"
    assert settings.fila.FILA_LIMITE == 25


def test_contexto_e_instanciado_uma_vez_ate_o_reset(monkeypatch):
    _declara_fila()
    monkeypatch.setenv("FILA_URL", "redis://a")
    primeira = settings.fila
    monkeypatch.setenv("FILA_URL", "redis://b")

    assert settings.fila is primeira
    base._reset()
    assert settings.fila.FILA_URL == "redis://b"


def test_falha_nao_e_memoizada(monkeypatch):
    _declara_fila()
    with pytest.raises(ValidationError):
        settings.fila
    monkeypatch.setenv("FILA_URL", "redis://fila")

    assert settings.fila.FILA_URL == "redis://fila"


def test_contexto_desconhecido_vira_attribute_error():
    with pytest.raises(AttributeError, match="inexistente"):
        settings.inexistente
    assert not hasattr(settings, "_privado")


def test_constantes_atuais_de_settings_seguem_disponiveis():
    from src.config.settings import DISTRICTS_DATA, FEATURES_CONFIG, Settings

    assert Settings.VERSION and DISTRICTS_DATA and FEATURES_CONFIG


def test_validate_all_reporta_tudo_de_uma_vez(monkeypatch):
    _declara_fila()
    _declara_mapa()
    monkeypatch.setenv("FILA_LIMITE", "muitos")

    problemas = base.validate_all()

    assert [(p.contexto, p.variavel, p.tipo) for p in problemas] == [
        ("fila", "FILA_URL", "missing"),
        ("fila", "FILA_LIMITE", "int_parsing"),
        ("mapa", "MAPA_TOKEN", "missing"),
    ]


def test_validate_all_sem_problemas_devolve_lista_vazia(monkeypatch):
    _declara_fila()
    monkeypatch.setenv("FILA_URL", "redis://fila")

    assert base.validate_all() == []


def test_validate_all_importa_os_modulos_de_contexto(monkeypatch, tmp_path):
    (tmp_path / "contexto_de_teste_chatr156.py").write_text(
        "from src.config.base import BaseConfig\n"
        "class MapaConfig(BaseConfig, contexto='mapa'):\n"
        "    MAPA_TOKEN: str\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setattr(base, "MODULOS_DE_CONTEXTO", ("contexto_de_teste_chatr156",))

    assert [p.variavel for p in base.validate_all()] == ["MAPA_TOKEN"]


def test_validacao_condicional_e_reportada_sem_variavel(monkeypatch):
    """Caso do `GOOGLE_AUTH_MODE`: a obrigatoriedade depende de outro campo."""

    class FilaConfig(base.BaseConfig, contexto="fila"):
        FILA_LIMITE: int = 0

        @model_validator(mode="after")
        def _exige_limite(self):
            if not self.FILA_LIMITE:
                raise ValueError("FILA_LIMITE é obrigatória neste modo")
            return self

    (problema,) = base.validate_all()

    assert problema.variavel == ""
    assert "FILA_LIMITE é obrigatória" in problema.mensagem


@pytest.mark.parametrize("vazio", ["", "   "])
def test_variavel_em_branco_conta_como_ausente(monkeypatch, vazio):
    _declara_fila()
    monkeypatch.setenv("FILA_URL", vazio)
    monkeypatch.setenv("FILA_LIMITE", vazio)

    (problema,) = base.validate_all()
    assert (problema.variavel, problema.tipo) == ("FILA_URL", "missing")

    monkeypatch.setenv("FILA_URL", "redis://fila")
    assert settings.fila.FILA_LIMITE == 10


def test_lista_separada_por_virgula_chega_crua_ao_validador(monkeypatch):
    class FilaConfig(base.BaseConfig, contexto="fila"):
        FILA_NOMES: Annotated[
            frozenset[str], BeforeValidator(lambda v: v.split(","))
        ] = frozenset()

    monkeypatch.setenv("FILA_NOMES", "a,b")

    assert settings.fila.FILA_NOMES == frozenset({"a", "b"})


def test_valor_recebido_nunca_aparece_em_erro_nem_em_repr(monkeypatch):
    _declara_fila()
    monkeypatch.setenv("FILA_URL", "segredo-url")
    monkeypatch.setenv("FILA_LIMITE", "segredo-limite")

    with pytest.raises(ValidationError) as erro:
        settings.fila
    assert "segredo" not in str(erro.value)
    assert "segredo" not in repr(base.validate_all())

    monkeypatch.setenv("FILA_LIMITE", "1")
    assert "segredo" not in repr(settings.fila) + str(settings.fila)


def test_nome_de_contexto_repetido_e_recusado():
    _declara_fila()
    with pytest.raises(ValueError, match="'fila'"):

        class OutraConfig(base.BaseConfig, contexto="fila"):
            FILA_URL: str


def test_recarregar_a_mesma_classe_substitui_o_registro():
    _declara_fila()
    segunda = _declara_fila()

    assert base._registro["fila"] is segunda
