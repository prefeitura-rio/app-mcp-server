"""`tools_description` (PEP 562) é calculada uma vez e reaproveitada (CHATR-152)."""

import pytest

from src.tools.multi_step_service import core


@pytest.fixture(autouse=True)
def _cache_limpo():
    # O cache é do processo: sem isso, o resultado do teste (ou o de quem já
    # leu `tools_description` no import do app) vazaria para os demais.
    core._get_workflow_descriptions.cache_clear()
    yield
    core._get_workflow_descriptions.cache_clear()


@pytest.fixture
def orquestradores(monkeypatch):
    """Substitui o `Orchestrator` por um que conta quantas vezes é instanciado."""
    instancias = []

    class OrchestratorFalso:
        def __init__(self):
            instancias.append(self)

        def list_workflows(self):
            return {"servico_falso": "descrição do serviço falso"}

    monkeypatch.setattr(core, "Orchestrator", OrchestratorFalso)
    return instancias


def test_tools_description_e_calculada_uma_vez(orquestradores):
    primeira = core.tools_description
    segunda = core.tools_description

    assert len(orquestradores) == 1, "não deve instanciar o Orchestrator de novo"
    assert segunda is primeira
    assert "- servico_falso: descrição do serviço falso" in primeira


def test_cache_clear_forca_novo_calculo(orquestradores):
    core.tools_description
    core._get_workflow_descriptions.cache_clear()
    core.tools_description

    assert len(orquestradores) == 2


def test_tools_description_nao_vira_atributo_do_modulo(orquestradores):
    """O `__getattr__` continua resolvendo sob demanda, sem estado de módulo."""
    core.tools_description

    assert "tools_description" not in vars(core)
    assert not hasattr(core, "_tools_description_cache")


def test_atributo_inexistente_continua_levantando_attribute_error():
    with pytest.raises(AttributeError, match="inexistente"):
        core.inexistente
