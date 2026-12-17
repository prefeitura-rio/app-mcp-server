"""
Emissão de guias de dívida ativa — v2.

Diferenças em relação à v1 (`src/tools/divida_ativa.py`):

- A entrada é validada por Pydantic antes de qualquer uso; não há
  `ast.literal_eval` nem `float()` sobre o payload cru.
- Falha de validação nunca resulta em chamada à PGM. A v1 retorna
  ``{"opcao_invalida": True}`` no except (divida_ativa.py:290), valor truthy
  que passa pelo guard ``if not entrada`` e deixa a PGM ser chamada com
  payload inválido.
- A saída é um modelo tipado (`EmitirGuiaResponse`), preservando o mesmo
  contrato JSON da v1.
"""

from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

from pydantic import ValidationError

# CAMPOS_PGM_GUIA e MENSAGEM_SEM_GUIA vêm da v1 para não existirem em duas
# cópias: descrevem o contrato da PGM, que é o mesmo para as duas versões, e
# um rename de campo lá precisa valer para ambas. A v2 já depende da v1 por
# `pgm_api`; a dependência inversa não existe.
from src.tools.divida_ativa import (
    CAMPOS_PGM_GUIA,
    MENSAGEM_SEM_GUIA,
    log_execution_time,
    pgm_api,
    resumir_parametros_pgm,
    resumir_resposta_pgm,
)
from src.tools.divida_ativa_v2.models import (
    EmitirGuiaRequest,
    EmitirGuiaResponse,
    GuiaEmitida,
    _contem_placeholder,
)
from src.utils.error_interceptor import interceptor, send_general_error
from src.utils.log import logger

ENDPOINT_A_VISTA = "v2/guiapagamento/emitir/avista"
ENDPOINT_REGULARIZACAO = "v2/guiapagamento/emitir/regularizacao"

CONSUMIDOR_A_VISTA = "emitir-guia-vista"
CONSUMIDOR_REGULARIZACAO = "emitir-guia-regularizacao"

# Congelada (CHATR-153) e sempre espalhada (`{**SOURCE_V2, ...}`) antes de ir ao
# interceptor: o `MappingProxyType` cru não sobrevive ao `json.dumps` do report.
SOURCE_V2: Mapping[str, str] = MappingProxyType(
    {"source": "mcp", "tool": "divida_ativa_v2"}
)

MENSAGEM_SELECAO_VAZIA = (
    "Nenhum item válido selecionado. Verifique se 'itens_informados'/"
    "'apenas_um_item' correspondem a chaves de 'dicionario_itens' e se o "
    "identificador consta nas listas enviadas."
)


# Limites do resumo do payload: o SFMC manda meia dúzia de campos, e um payload
# com centenas de chaves não pode inflar o report.
_MAX_CAMPOS_NO_RESUMO = 30
_MAX_CHARS_NOME_CAMPO = 64


def _resumir_campo(valor: Any) -> Dict[str, Any]:
    """Tipo, tamanho e presença de placeholder de um campo. Nunca o valor."""
    resumo: Dict[str, Any] = {"tipo": type(valor).__name__}
    if isinstance(valor, (str, list, tuple, dict)):
        resumo["tamanho"] = len(valor)
    try:
        if _contem_placeholder(valor):
            resumo["placeholder"] = True
    except RecursionError:
        # Campo ignorado pelo modelo pode chegar aninhado sem limite; sem isto o
        # report inteiro se perderia por causa de um campo.
        resumo["aninhamento_excessivo"] = True
    return resumo


def resumir_payload_emissao(parameters: Any) -> Dict[str, Any]:
    """
    Resumo do payload de emissão para o error interceptor (DEV-448).

    O payload carrega CDA, execução fiscal e guia do contribuinte em
    `lista_cdas`/`lista_efs`/`lista_guias`/`dicionario_itens`. Esses números
    não têm formato que a redação por padrão do interceptor reconheça, então
    o report leva só a forma de cada campo: tipo, tamanho e se veio com
    placeholder não renderizado — o que basta para acompanhar o SFMC
    (CHATR-120). Os nomes dos campos são do contrato com o SFMC, não do
    cidadão, e ficam porque denunciam campo renomeado.
    """
    if not isinstance(parameters, dict):
        return {"tipo": type(parameters).__name__}

    campos = {
        str(chave)[:_MAX_CHARS_NOME_CAMPO]: _resumir_campo(valor)
        for chave, valor in list(parameters.items())[:_MAX_CAMPOS_NO_RESUMO]
    }
    resumo: Dict[str, Any] = {"campos": campos}
    if len(parameters) > _MAX_CAMPOS_NO_RESUMO:
        resumo["qtd_campos"] = len(parameters)
    return resumo


def _input_body_da_tool(args: tuple, kwargs: dict) -> Dict[str, Any]:
    """`input_body` do `@interceptor` das tools v2: o resumo, nunca o payload cru."""
    parameters = kwargs["parameters"] if "parameters" in kwargs else args[0]
    return {"parameters": resumir_payload_emissao(parameters)}


def _descrever_erro_validacao_para_report(
    erro: ValidationError, resumo_payload: Dict[str, Any]
) -> str:
    """
    Mensagem da falha de validação para o error interceptor, sem o valor recebido.

    `formatar_erro_validacao` repete o valor (o validador embute `{texto!r}` e
    `{chave!r}`) e segue só na resposta, que volta a quem o enviou.
    """
    resumo_erro = _resumir_erro_validacao(erro)
    mensagem = (
        "Parâmetros inválidos. Campos: "
        f"{', '.join(resumo_erro['campos_invalidos'])}. Tipos de erro: "
        f"{', '.join(resumo_erro['tipos_de_erro'])}."
    )
    com_placeholder = sorted(
        campo
        for campo, forma in resumo_payload.get("campos", {}).items()
        if forma.get("placeholder")
    )
    if com_placeholder:
        mensagem += (
            " Campo(s) com placeholder de template não renderizado: "
            f"{', '.join(com_placeholder)}. Verifique a configuração do SFMC."
        )
    return mensagem


async def _reportar_falha_validacao(
    tipo_erro: str,
    tipo: str,
    descricao: str,
    parameters: Any,
    contexto: Dict[str, Any],
) -> None:
    """
    Reporta uma falha de validação ao error interceptor.

    Falha de validação não levanta exceção (o contrato é HTTP 200 com
    `api_resposta_sucesso=false`), então o decorator `@interceptor` nunca
    dispara para esses casos. Sem este report a v2 ficaria muda justamente
    para os padrões que motivaram o CHATR-120 — e é por ela que se acompanha
    se o SFMC parou de enviar placeholder.

    O `input_body` é o resumo do payload mais o `contexto` do chamador, nunca
    o payload cru: a redação do interceptor não reconhece CDA, execução fiscal
    nem guia (DEV-448). `descricao` também não pode carregar o valor recebido.
    """
    user_id = "unknown"
    if isinstance(parameters, dict):
        user_id = str(parameters.get("user_id", "unknown"))

    await send_general_error(
        user_id=user_id,
        source={**SOURCE_V2, "function": f"emitir_guia_{tipo}_v2"},
        error_type=tipo_erro,
        error_message=descricao,
        input_body={"payload": resumir_payload_emissao(parameters), **contexto},
    )


def formatar_erro_validacao(erro: ValidationError) -> str:
    """Converte um ValidationError do Pydantic em mensagem legível em PT-BR."""
    partes: List[str] = []
    for detalhe in erro.errors():
        campo = ".".join(str(item) for item in detalhe["loc"]) or "payload"
        mensagem = detalhe["msg"]
        # Pydantic prefixa erros de ValueError com "Value error, "
        mensagem = mensagem.removeprefix("Value error, ")
        partes.append(f"{campo}: {mensagem}")

    return "Parâmetros inválidos. " + " | ".join(partes)


def _resumir_erro_validacao(erro: ValidationError) -> Dict[str, List[str]]:
    """
    Resumo para log da falha de validação: campos e tipos de erro, nunca a mensagem.

    A mensagem do Pydantic e a dos validadores repetem o valor recebido. Num
    payload malformado, esse valor é o número da CDA ou da execução fiscal.
    """
    detalhes = erro.errors()
    return {
        "campos_invalidos": sorted(
            {str(d["loc"][0]) if d["loc"] else "payload" for d in detalhes}
        ),
        "tipos_de_erro": sorted({d["type"] for d in detalhes}),
    }


def _resolver_sequencial(
    requisicao: EmitirGuiaRequest, sequencial: str, tipo: str
) -> Optional[Tuple[str, str]]:
    """
    Resolve um sequencial escolhido para ``(campo, identificador)``.

    Retorna ``None`` quando o sequencial não consta em `dicionario_itens` ou
    quando o identificador não aparece em nenhuma das listas do tipo pedido.
    """
    valor = requisicao.dicionario_itens.get(sequencial)
    if valor is None:
        return None

    if tipo == "a_vista":
        if valor in requisicao.lista_cdas:
            return "cdas", valor
        if valor in requisicao.lista_efs:
            return "efs", valor
        return None

    if valor in requisicao.lista_guias:
        return "guias", valor
    return None


def montar_parametros_entrada(
    requisicao: EmitirGuiaRequest, tipo: str
) -> Dict[str, Any]:
    """
    Monta o payload enviado à PGM a partir da requisição validada.

    Espelha a lógica de divida_ativa.py:263-280, mas sobre dados já validados.
    Sequenciais que não resolvem são descartados (como na v1) e registrados em
    log; cabe ao chamador recusar a emissão quando nada resolveu.
    """
    encontrados: Dict[str, List[str]] = {"cdas": [], "efs": [], "guias": []}
    descartados: List[str] = []

    for sequencial in requisicao.sequenciais_escolhidos():
        resolvido = _resolver_sequencial(requisicao, sequencial, tipo)
        if resolvido is None:
            descartados.append(sequencial)
            continue
        campo, valor = resolvido
        encontrados[campo].append(valor)

    # Descarte parcial não impede a emissão, mas precisa ser visível: é o
    # sintoma de dicionario_itens fora de sincronia com as listas enviadas.
    if descartados:
        logger.warning(
            {
                "event": "emitir_guia_v2_sequenciais_descartados",
                "tipo": tipo,
                "qtd_sequenciais": len(descartados),
            }
        )

    parametros: Dict[str, Any] = {"origem_solicitação": 0}
    if tipo == "a_vista":
        parametros.update({"cdas": encontrados["cdas"], "efs": encontrados["efs"]})
    else:
        parametros.update({"guias": encontrados["guias"]})

    return parametros


def _e_registro_de_guia(registro: Any) -> bool:
    """
    Diz se o registro da PGM é mesmo uma guia.

    `pgm_api` também devolve dicts que não são guia — ``{"success": True}``
    quando a resposta vem vazia. Sem este filtro, um deles viraria "guia" com
    os quatro campos em branco e o consumidor receberia sucesso sem nada para
    o cidadão pagar.
    """
    return isinstance(registro, dict) and any(
        registro.get(campo) for campo in CAMPOS_PGM_GUIA
    )


def _extrair_guias(registros: Any) -> List[GuiaEmitida]:
    """
    Extrai todas as guias emitidas a partir da resposta da PGM.

    O EPGM emite uma guia por natureza de débito, então uma solicitação com N
    identificadores pode devolver N registros. Até CHATR-164 este trecho
    sobrescrevia os mesmos campos a cada volta do loop e devolvia só o último,
    fazendo o cidadão pagar uma guia achando que quitou todas.

    Aceita a lista de registros e também o registro único fora de lista, que
    antes era descartado em silêncio pelo teste de tipo.
    """
    if isinstance(registros, dict):
        registros = [registros]

    if not isinstance(registros, list):
        return []

    return [
        GuiaEmitida.de_registro(registro)
        for registro in registros
        if _e_registro_de_guia(registro)
    ]


def _identificadores_selecionados(
    parametros_entrada: Dict[str, Any], tipo: str
) -> List[str]:
    """Identificadores que serão efetivamente enviados à PGM."""
    if tipo == "a_vista":
        return parametros_entrada.get("cdas", []) + parametros_entrada.get("efs", [])
    return parametros_entrada.get("guias", [])


async def _emitir(parameters: Dict[str, Any], tipo: str) -> EmitirGuiaResponse:
    """Valida a entrada, chama a PGM e monta a resposta tipada."""
    endpoint, consumidor = _rota_da_pgm(tipo)

    try:
        requisicao = EmitirGuiaRequest.model_validate(parameters or {})
    except ValidationError as erro:
        descricao = formatar_erro_validacao(erro)
        resumo_erro = _resumir_erro_validacao(erro)
        logger.error(
            {
                "event": "emitir_guia_v2_validation_error",
                "tipo": tipo,
                **resumo_erro,
            }
        )
        await _reportar_falha_validacao(
            "ValidationError",
            tipo,
            _descrever_erro_validacao_para_report(
                erro, resumir_payload_emissao(parameters)
            ),
            parameters,
            {"validacao": resumo_erro},
        )
        return EmitirGuiaResponse.de_erro(descricao)

    parametros_entrada = montar_parametros_entrada(requisicao, tipo)

    # Um payload sintaticamente válido ainda pode não selecionar nada (chave
    # ausente em dicionario_itens, identificador fora das listas, ou campo
    # renomeado absorvido por extra="ignore"). Chamar a PGM com listas vazias
    # só transforma um erro de entrada em erro remoto.
    if not _identificadores_selecionados(parametros_entrada, tipo):
        logger.error(
            {
                "event": "emitir_guia_v2_selecao_vazia",
                "tipo": tipo,
                "parametros": resumir_parametros_pgm(parametros_entrada),
            }
        )
        await _reportar_falha_validacao(
            "SelecaoVaziaError",
            tipo,
            MENSAGEM_SELECAO_VAZIA,
            parameters,
            {"parametros_pgm": resumir_parametros_pgm(parametros_entrada)},
        )
        return EmitirGuiaResponse.de_erro(MENSAGEM_SELECAO_VAZIA)

    logger.info(
        {
            "event": "emitir_guia_v2_started",
            "tipo": tipo,
            "parametros": resumir_parametros_pgm(parametros_entrada),
        }
    )

    registros = await pgm_api(
        endpoint=endpoint, consumidor=consumidor, data=parametros_entrada
    )

    if isinstance(registros, dict) and "erro" in registros:
        return EmitirGuiaResponse.de_erro(registros.get("motivos") or "Erro na PGM")

    guias_emitidas = _extrair_guias(registros)

    # Sucesso sem nenhuma guia não é sucesso: o consumidor receberia
    # 'api_resposta_sucesso: true' sem nada para o cidadão pagar.
    if not guias_emitidas:
        logger.error(
            {
                "event": "emitir_guia_v2_sem_guia",
                "tipo": tipo,
                "resposta": resumir_resposta_pgm(registros),
            }
        )
        return EmitirGuiaResponse.de_erro(MENSAGEM_SEM_GUIA)

    logger.info(
        {
            "event": "emitir_guia_v2_concluida",
            "tipo": tipo,
            "total_guias": len(guias_emitidas),
        }
    )

    # Campos passados explicitamente: `**parametros_entrada` contra o
    # extra="forbid" de EmitirGuiaResponse transformaria uma guia emitida com
    # sucesso em erro caso o payload da PGM ganhasse qualquer chave nova.
    primeira = guias_emitidas[0]
    return EmitirGuiaResponse(
        api_resposta_sucesso=True,
        origem_solicitação=parametros_entrada["origem_solicitação"],
        cdas=parametros_entrada.get("cdas"),
        efs=parametros_entrada.get("efs"),
        guias=parametros_entrada.get("guias"),
        guias_emitidas=guias_emitidas,
        total_guias=len(guias_emitidas),
        codigo_de_barras=primeira.codigo_de_barras,
        link=primeira.link,
        data_vencimento=primeira.data_vencimento,
    )


def _rota_da_pgm(tipo: str) -> Tuple[str, str]:
    """Endpoint e consumidor da PGM para o tipo de emissão."""
    if tipo == "a_vista":
        return ENDPOINT_A_VISTA, CONSUMIDOR_A_VISTA
    return ENDPOINT_REGULARIZACAO, CONSUMIDOR_REGULARIZACAO


@interceptor(
    source={"source": "mcp", "tool": "divida_ativa_v2"},
    extract_input_body=_input_body_da_tool,
)
@log_execution_time
async def emitir_guia_a_vista_v2(parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Emite guia de pagamento à vista com validação Pydantic da entrada."""
    try:
        resposta = await _emitir(parameters, tipo="a_vista")
    except Exception as e:
        logger.error(
            {
                "event": "emitir_guia_a_vista_v2_error",
                "error_type": type(e).__name__,
            }
        )
        resposta = EmitirGuiaResponse.de_erro(
            "Erro ao emitir guia à vista. Tente novamente mais tarde."
        )

    return resposta.para_dict()


@interceptor(
    source={"source": "mcp", "tool": "divida_ativa_v2"},
    extract_input_body=_input_body_da_tool,
)
@log_execution_time
async def emitir_guia_regularizacao_v2(parameters: Dict[str, Any]) -> Dict[str, Any]:
    """Emite guia de regularização com validação Pydantic da entrada."""
    try:
        resposta = await _emitir(parameters, tipo="regularizacao")
    except Exception as e:
        logger.error(
            {
                "event": "emitir_guia_regularizacao_v2_error",
                "error_type": type(e).__name__,
            }
        )
        resposta = EmitirGuiaResponse.de_erro(
            "Erro ao emitir guia de regularização. Tente novamente mais tarde."
        )

    return resposta.para_dict()
