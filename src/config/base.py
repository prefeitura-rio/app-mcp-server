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
from typing import Annotated, Any, Mapping, NamedTuple

from loguru import logger
from pydantic import (
    BeforeValidator,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# Módulos que declaram contextos. Um contexto só existe para a fachada e para o
# `validate_all()` depois de importado, então todo módulo novo entra aqui.
MODULOS_DE_CONTEXTO: tuple[str, ...] = (
    "src.config.auth",
    "src.config.bigquery",
    "src.config.gcp",
    "src.config.gemini",
    "src.config.geo",
    "src.config.health",
    "src.config.observability",
    "src.config.pgm",
    "src.config.redis",
    "src.config.rmi",
    "src.config.rock_in_rio",
    "src.config.runtime",
    "src.config.search",
    "src.config.sgrc",
    "src.config.short_url",
    "src.config.workflows.equipments",
    "src.config.workflows.iptu",
    "src.config.workflows.poda",
)

# Nome do contexto -> classe. Preenchido por `BaseConfig.__init_subclass__`.
_registro: dict[str, type[BaseConfig]] = {}


def _separa_por_virgula(valor: Any) -> Any:
    if not isinstance(valor, str):
        return valor
    return frozenset(item.strip() for item in valor.split(",") if item.strip())


def _texto_para_bool(valor: Any) -> Any:
    if not isinstance(valor, str):
        return valor
    return valor.strip().lower() in {"1", "true", "yes", "y", "on"}


#: Lista separada por vírgula, sem vazios nem repetidos.
ConjuntoCsv = Annotated[frozenset[str], BeforeValidator(_separa_por_virgula)]
#: 1, true, yes, y ou on ligam, em qualquer caixa; qualquer outro texto desliga.
Booleano = Annotated[bool, BeforeValidator(_texto_para_bool)]
TextoAparado = Annotated[str, StringConstraints(strip_whitespace=True)]


def numero_invalido_vale_o_padrao(
    cls: type[BaseConfig], valor: Any, info: ValidationInfo
) -> Any:
    """Para `field_validator(..., mode="before")` em ajuste fino que não deve
    derrubar o boot: o que não for número vira o default, com aviso no log."""
    try:
        return float(valor)
    except (TypeError, ValueError):
        padrao = cls.model_fields[info.field_name].default
        logger.warning(f"{info.field_name} inválida; usando o padrão de {padrao}s.")
        return padrao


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

    @model_validator(mode="before")
    @classmethod
    def _em_branco_conta_como_ausente(cls, dados: Any) -> Any:
        """Vazia ou só com espaços: vale o default ou, se obrigatória, é
        reportada como faltante, como o preflight já faz."""
        if not isinstance(dados, dict):
            return dados
        return {
            nome: valor
            for nome, valor in dados.items()
            if not (isinstance(valor, str) and not valor.strip())
        }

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


def _mensagens(erro: Mapping[str, Any]) -> list[str]:
    """Erro levantado por validador nosso sai com o texto dele, sem o prefixo do
    pydantic. O que agrupa vários problemas em `errors` vira um por problema."""
    original = erro.get("ctx", {}).get("error")
    if not isinstance(original, Exception):
        return [erro["msg"]]
    agrupados = getattr(original, "errors", None)
    return agrupados if isinstance(agrupados, list) else [str(original)]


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
                    mensagem=mensagem,
                )
                for erro in exc.errors(include_url=False, include_input=False)
                for mensagem in _mensagens(erro)
            )
    return problemas


def _reset() -> None:
    """Descarta as instâncias criadas, para o teste que muda o ambiente."""
    get_config.cache_clear()
