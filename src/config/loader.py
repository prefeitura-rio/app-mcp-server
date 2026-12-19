"""Carregamento do `.env` local para `os.environ` (CHATR-154)."""

from functools import lru_cache
from pathlib import Path

import dotenv

ARQUIVO_ENV = Path(__file__).with_name(".env")


@lru_cache(maxsize=1)
def load_dotenv() -> bool:
    """Exporta `src/config/.env` para `os.environ`, uma única vez por processo.

    Exportar é obrigatório: o pacote `prefeitura_rio` lê as `SGRC_*` direto de
    `os.environ`, na hora de abrir o chamado. O `env_file` do pydantic só
    preencheria o modelo, e a abertura quebraria em runtime.

    O que já está no ambiente tem precedência sobre o arquivo. Devolve se o
    arquivo definiu alguma variável; sem arquivo (o normal no pod), `False`.
    """
    return dotenv.load_dotenv(dotenv_path=ARQUIVO_ENV)
