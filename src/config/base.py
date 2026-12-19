"""Base das configurações por contexto (CHATR-154).

Cada contexto da aplicação (Redis, BigQuery, IPTU...) é uma subclasse de
`BaseConfig` num módulo próprio, com um campo por variável de ambiente:

    class RedisConfig(BaseConfig, contexto="redis"):
        REDIS_URL: str
        REDIS_TTL_SECONDS: int

Quem consome usa a fachada, `settings.redis.REDIS_URL` (`src/config/settings.py`).

Importar um módulo de contexto nunca falha por variável ausente: só instanciar
falha, e isso acontece no primeiro acesso ou em `validate_all()`.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import import_module
from typing import Any, NamedTuple

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

# Módulos que declaram contextos. Um contexto só existe para a fachada e para o
# `validate_all()` depois de importado, então todo módulo novo entra aqui.
MODULOS_DE_CONTEXTO: tuple[str, ...] = ()

# Nome do contexto -> classe. Preenchido por `BaseConfig.__init_subclass__`.
_registro: dict[str, type[BaseConfig]] = {}


class ContextoDesconhecidoError(LookupError):
    """Nenhum módulo registrado declara o contexto pedido."""


class ProblemaDeConfig(NamedTuple):
    """Uma variável ausente ou inválida. Nunca carrega o valor recebido."""

    contexto: str
    #: Vazia quando o erro é do contexto inteiro (`model_validator`).
    variavel: str
    #: Tipo do erro no pydantic; `missing` é variável ausente ou vazia.
    tipo: str
    mensagem: str


class BaseConfig(BaseSettings):
    """Configuração de um contexto, lida do ambiente."""

    model_config = SettingsConfigDict(
        # O ambiente do pod tem dezenas de variáveis alheias (`KUBERNETES_*`).
        extra="ignore",
        # Campo em maiúsculas, igual à variável. Sem `env_prefix`: o prefixo do
        # nome não corresponde ao contexto que consome a variável.
        case_sensitive=True,
        # Variável vazia conta como ausente: vale o default ou, se obrigatória,
        # é reportada como faltante, como o preflight já faz.
        env_ignore_empty=True,
        # Listas e conjuntos chegam ao validador como texto. O padrão seria
        # decodificar JSON, e as nossas são separadas por vírgula.
        enable_decoding=False,
        # O valor recebido pode ser um segredo e não aparece na mensagem de erro.
        hide_input_in_errors=True,
    )

    def __init_subclass__(cls, *, contexto: str, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        registrada = _registro.get(contexto)
        # Recarregar o mesmo módulo é normal nos testes; dois contextos com o
        # mesmo nome é erro, e um deles ficaria fora do `validate_all()`.
        if registrada is not None and registrada.__qualname__ != cls.__qualname__:
            raise ValueError(
                f"Contexto de configuração {contexto!r} declarado por "
                f"{registrada.__qualname__} e por {cls.__qualname__}."
            )
        _registro[contexto] = cls

    def __repr_args__(self) -> list[tuple[str | None, Any]]:
        """Omite os campos de `repr` e `str`: há segredo entre os valores."""
        return []


def _importar_contextos() -> None:
    for modulo in MODULOS_DE_CONTEXTO:
        import_module(modulo)


@lru_cache(maxsize=None)
def get_config(contexto: str) -> BaseConfig:
    """Instância única do contexto, criada no primeiro acesso.

    Levanta `ValidationError` se faltar variável. A falha não é memoizada.
    """
    _importar_contextos()
    try:
        classe = _registro[contexto]
    except KeyError:
        raise ContextoDesconhecidoError(
            f"Contexto de configuração desconhecido: {contexto!r}"
        ) from None
    return classe()


def validate_all() -> list[ProblemaDeConfig]:
    """Instancia todos os contextos e devolve todos os problemas de uma vez."""
    _importar_contextos()
    problemas: list[ProblemaDeConfig] = []
    for contexto in sorted(_registro):
        try:
            get_config(contexto)
        except ValidationError as exc:
            problemas.extend(
                ProblemaDeConfig(
                    contexto=contexto,
                    variavel=".".join(str(parte) for parte in erro["loc"]),
                    tipo=erro["type"],
                    mensagem=erro["msg"],
                )
                for erro in exc.errors(
                    include_url=False, include_context=False, include_input=False
                )
            )
    return problemas


def _reset() -> None:
    """Descarta as instâncias criadas, para o teste que muda o ambiente."""
    get_config.cache_clear()
