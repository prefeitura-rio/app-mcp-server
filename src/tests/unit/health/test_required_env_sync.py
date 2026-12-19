"""Guarda contra drift entre `REQUIRED_ENV_VARS` e os contextos de `src/config/`.

A lista do preflight duplica o conjunto de campos obrigatórios dos contextos.
Este teste garante que a duplicação não se desatualize: se alguém tornar uma
variável obrigatória (ou deixar de tornar) sem mexer no preflight, o teste aponta
exatamente qual. Os dois saem no CHATR-159, quando o preflight passar a usar
`validate_all()`.
"""

from src.config import base
from src.health.preflight import REQUIRED_ENV_VARS


def test_required_env_vars_espelha_os_contextos():
    base._importar_contextos()
    declared = {
        nome
        for classe in base._registro.values()
        for nome, campo in classe.model_fields.items()
        if campo.is_required()
    }
    listed = set(REQUIRED_ENV_VARS)

    assert declared == listed, (
        "REQUIRED_ENV_VARS saiu de sincronia com src/config/.\n"
        f"  obrigatórias nos contextos mas ausentes do preflight: {sorted(declared - listed)}\n"
        f"  no preflight mas não mais obrigatórias nos contextos: {sorted(listed - declared)}"
    )


def test_lista_nao_esta_vazia():
    # Protege contra o registro silenciosamente parar de enxergar os contextos.
    assert len(REQUIRED_ENV_VARS) > 20
