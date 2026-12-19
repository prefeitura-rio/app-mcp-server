"""Carregamento do `.env` local para `os.environ` (CHATR-154)."""

from functools import lru_cache
from pathlib import Path

import dotenv

# Relativo ao diretório corrente de propósito: os testes que não podem ver as
# credenciais locais rodam de um diretório vazio (ver `test_bq_sigterm.py`).
ARQUIVO_ENV = Path("src/config/.env")


@lru_cache(maxsize=1)
def load_dotenv() -> bool:
    """Exporta `src/config/.env` para `os.environ`, uma única vez por processo.

    Exportar é obrigatório: o pacote `prefeitura_rio` lê as `SGRC_*` direto de
    `os.environ`, na hora de abrir o chamado. O `env_file` do pydantic só
    preencheria o modelo, e a abertura quebraria em runtime.

    O que já está no ambiente tem precedência sobre o arquivo. Devolve se o
    arquivo definiu alguma variável; sem arquivo (o normal no pod), `False`.

    Quem chama é o preflight, o primeiro a ler configuração no boot, e o
    `env.py`, para os processos que não passam pelo preflight. Não vai em
    `src/__init__.py` porque lá rodaria antes de `src/tests/conftest.py`, e as
    credenciais locais ganhariam dos valores falsos dos testes.
    """
    return dotenv.load_dotenv(dotenv_path=ARQUIVO_ENV)
