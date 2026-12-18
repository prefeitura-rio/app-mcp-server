import ast
import json
import re
import time
import asyncio
import traceback
from functools import wraps
from typing import Dict, Any, List, Optional

import httpx
from opentelemetry import trace


from src.tools.pgm_token import invalidar_token, obter_token
from src.tools.utils import internal_request
from src.tools.valores_pagamento import valor_brl_para_numero, valor_da_guia
from src.middleware.request_context import get_user_id
from src.utils.log import logger
from src.utils.error_interceptor import (
    interceptor,
    marcar_como_reportada,
    send_general_error,
)
from src.config import env

# Prazo de conexão ao relay dentro do orçamento da PGM (CHATR-505), e a folga da
# rede de segurança do `asyncio.timeout` sobre o orçamento.
_PGM_CONNECT_TIMEOUT_S = 5.0
_PGM_FOLGA_S = 2.0


_NUMEROS = re.compile(r"\d+")

# Endpoints da PGM que só leem. Só neles repetir a chamada é sempre seguro: os
# demais emitem guia, e repetir por engano emitiria duas.
_ENDPOINTS_DE_CONSULTA = frozenset({"v2/cdas/dividas-contribuinte"})

# Recusa padrão do ASP.NET, dada antes de a chamada chegar ao controller.
_TEXTO_DA_RECUSA = "Authorization has been denied for this request."

_FALHA_DE_REDE = re.compile(r"time[d -]*out|connect|conex[ãa]o", re.IGNORECASE)
_FALA_DO_TOKEN = re.compile(
    r"\btoken\b|unauthori[sz]ed|authorization has been denied|n[ãa]o autorizad",
    re.IGNORECASE,
)


def e_a_recusa_padrao(resposta: Any) -> bool:
    """
    A resposta é a recusa do token, dada antes de o endpoint rodar (CHATR-496)?

    Pelo relay ela chega como `{"$id": "1", "message": <texto>}`, medido em
    18/12/2026 no endpoint de consulta; na emissão, o formato não foi medido. O
    ASP.NET sem a serialização da PGM manda só `Message`. É o que libera repetir
    a emissão de guia, então o texto tem de ser exato e, fora o `$id` (numeração
    de objeto do serializador), nenhum outro campo é aceito.
    """
    if not isinstance(resposta, dict):
        return False
    campos = [
        (str(campo).lower(), valor)
        for campo, valor in resposta.items()
        if campo != "$id"
    ]
    return campos == [("message", _TEXTO_DA_RECUSA)]


def token_sob_suspeita(resposta: Any) -> bool:
    """
    A resposta pode ser uma recusa do token que veio do cache (CHATR-496)?

    A recusa conhecida é a de `e_a_recusa_padrao`, mas outras podem chegar em
    outro formato, então vale o contrário do contrato: só a resposta com
    `success` é da PGM de verdade, e qualquer outra (vazia, texto, lista, dict
    sem `success`) põe o token sob suspeita. Suspeitar à toa custa um pedido de
    token; não suspeitar deixaria um token revogado no cache até o TTL, e a
    resposta vazia viraria "sem débitos". Ficam de fora as falhas de rede do
    relay, que nada dizem do token.
    """
    if not isinstance(resposta, dict):
        return True
    if resposta.get("success"):
        return False
    texto = " ".join(str(valor) for valor in resposta.values())
    if "success" in resposta:
        return bool(_FALA_DO_TOKEN.search(texto))
    return not _FALHA_DE_REDE.search(texto)


def modelo_da_mensagem_pgm(mensagem: Any) -> str:
    """
    A mensagem de erro da PGM com cada sequência de dígitos trocada por `#`.

    A mensagem traz o número da execução fiscal ou da CDA, e o número da
    execução é um processo consultável no TJRJ, com o nome do executado. Sem os
    números, a linha de log continua dizendo que tipo de erro foi.
    """
    return _NUMEROS.sub("#", str(mensagem))


def log_execution_time(func):
    """Decorator to log function execution time."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        parameters = args[0] if args else kwargs.get("parameters", {})

        if isinstance(parameters, dict) and "_request_start_time" in parameters:
            start_time = parameters.pop("_request_start_time")
            logger.info(
                {
                    "event": "function_processing_started",
                    "function": func.__name__,
                    "http_request_start": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(start_time)
                    ),
                    "timestamp": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(time.time())
                    ),
                }
            )
        else:
            start_time = time.time()
            logger.info(
                {
                    "event": "request_started",
                    "function": func.__name__,
                    "timestamp": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(start_time)
                    ),
                    "timestamp_epoch": start_time,
                }
            )

        try:
            result = await func(*args, **kwargs)
            end_time = time.time()
            elapsed = round(end_time - start_time, 3)

            logger.info(
                {
                    "event": "request_completed",
                    "function": func.__name__,
                    "timestamp": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(end_time)
                    ),
                    "timestamp_epoch": end_time,
                    "duration_seconds": elapsed,
                    "status": "success",
                }
            )

            return result

        except Exception as e:
            end_time = time.time()
            elapsed = round(end_time - start_time, 3)

            logger.error(
                {
                    "event": "request_failed",
                    "function": func.__name__,
                    "timestamp": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(end_time)
                    ),
                    "timestamp_epoch": end_time,
                    "duration_seconds": elapsed,
                    "status": "error",
                    "error_type": type(e).__name__,
                    "parametros": resumir_parametros_pgm(
                        args[0] if args else kwargs.get("parameters", {})
                    ),
                }
            )

            raise

    return wrapper


# Campos de lista da requisição à PGM: o resumo de log conta os itens, nunca os
# mostra.
_LISTAS_DA_REQUISICAO_PGM = ("cdas", "efs", "guias")


def _contar(valor: Any) -> Optional[int]:
    return len(valor) if isinstance(valor, (list, tuple)) else None


def resumir_parametros_pgm(parametros: Any) -> Dict[str, Any]:
    """
    Resumo para log da requisição à PGM: quais campos foram enviados e quantos
    itens por lista. Nunca os valores.

    Inscrição, CDA e número de execução fiscal ficam fora da redação de PII por
    decisão de projeto, e juntos com bairro e saldo formam a situação fiscal de
    uma pessoa identificável. Por isso o log da PGM é uma lista positiva montada
    aqui, e não o dump do payload confiando no redator.
    """
    if not isinstance(parametros, dict):
        return {"tipo": type(parametros).__name__}
    resumo: Dict[str, Any] = {"campos": sorted(str(campo) for campo in parametros)}
    for campo in _LISTAS_DA_REQUISICAO_PGM:
        quantidade = _contar(parametros.get(campo))
        if quantidade is not None:
            resumo[f"qtd_{campo}"] = quantidade
    return resumo


def resumir_resposta_pgm(dados: Any) -> Dict[str, Any]:
    """
    Resumo para log do `data` devolvido pela PGM: tipo, nomes de campos e
    contagens. Nunca os valores.

    A PGM devolve objeto na consulta, lista na emissão de guia e no erro, e às
    vezes `None`. Qualquer forma é aceita sem levantar: uma exceção aqui
    derrubaria a consulta do cidadão por causa de uma linha de log. Os nomes dos
    campos são do contrato da PGM, não do cidadão, e ficam porque denunciam
    mudança de contrato.
    """
    if isinstance(dados, list):
        campos = set()
        for item in dados:
            if isinstance(item, dict):
                campos.update(str(campo) for campo in item)
        return {"tipo": "lista", "qtd_registros": len(dados), "campos": sorted(campos)}

    if not isinstance(dados, dict):
        return {"tipo": type(dados).__name__}

    resumo: Dict[str, Any] = {
        "tipo": "objeto",
        "campos": sorted(str(campo) for campo in dados),
    }
    debitos = dados.get("debitosNaoParceladosComSaldoTotal")
    if isinstance(debitos, dict):
        for chave, nome in (
            ("cdasNaoAjuizadasNaoParceladas", "qtd_cdas"),
            ("efsNaoParceladas", "qtd_efs"),
        ):
            quantidade = _contar(debitos.get(chave))
            if quantidade is not None:
                resumo[nome] = quantidade
    parceladas = dados.get("guiasParceladasComSaldoTotal")
    if isinstance(parceladas, dict):
        quantidade = _contar(parceladas.get("guiasParceladas"))
        if quantidade is not None:
            resumo["qtd_parcelamentos"] = quantidade
    return resumo


def _input_body_do_pgm_api(args: tuple, kwargs: dict) -> Dict[str, Any]:
    """
    `input_body` do `pgm_api` no error interceptor (DEV-488).

    `data` é a requisição à PGM com CPF, inscrição, CDA, execução fiscal ou
    guia do contribuinte, e a falha de `internal_request` (JSON inválido do
    proxy, por exemplo) sobe por aqui. Vai o mesmo resumo do log local
    (`resumir_parametros_pgm`): campos e contagens, nunca os valores.
    `endpoint` e `consumidor` são constantes do código e ficam.
    """
    nomes = ("endpoint", "consumidor", "data")
    argumentos = dict(zip(nomes, args))
    argumentos.update({nome: kwargs[nome] for nome in nomes if nome in kwargs})
    endpoint = argumentos.get("endpoint", "")
    consumidor = argumentos.get("consumidor", "")
    return {
        "endpoint": endpoint if isinstance(endpoint, str) else None,
        "consumidor": consumidor if isinstance(consumidor, str) else None,
        "data": resumir_parametros_pgm(argumentos.get("data") or {}),
    }


async def _reportar_falha_da_pgm(
    erro: Exception,
    requisicao: tuple,
    fase: str,
    duracao_s: float,
    http_status_code: int = 0,
) -> None:
    """
    Reporta ao error interceptor a falha do `pgm_api`, com a fase e a duração.

    É o único alerta da falha (CHATR-495): o `internal_request` não reporta, e o
    `@interceptor` do `pgm_api` não vê o timeout, que sai como resposta de
    indisponibilidade, nem sabe a fase. `requisicao` são os argumentos do
    `pgm_api`; deles vai só o resumo (`_input_body_do_pgm_api`). Nunca levanta:
    é chamada no caminho da resposta ao cidadão.
    """
    try:
        input_body = _input_body_do_pgm_api(requisicao, {})
    except Exception as falha:
        # Só o tipo: a mensagem pode trazer o valor que se quis esconder.
        logger.error(
            f"Resumo da requisição à PGM falhou ({type(falha).__name__}); o "
            "report vai sem ele."
        )
        input_body = {}
    enviado = await send_general_error(
        user_id=get_user_id(),
        source={"source": "mcp", "tool": "divida_ativa", "function": "pgm_api"},
        error_type=type(erro).__name__,
        error_message=(
            f"Falha na PGM (fase {fase}, {duracao_s}s): "
            f"{str(erro) or type(erro).__name__}"
        ),
        traceback=traceback.format_exc(),
        http_status_code=http_status_code,
        input_body={**input_body, "fase": fase, "duracao_s": duracao_s},
    )
    if enviado:
        marcar_como_reportada(erro)


# O `@interceptor` só reporta se `_reportar_falha_da_pgm` não conseguiu enviar.
@interceptor(
    source={"source": "mcp", "tool": "divida_ativa"},
    extract_input_body=_input_body_do_pgm_api,
)
async def pgm_api(
    endpoint: str = "", consumidor: str = "", data: dict | None = None
) -> dict:
    """
    Makes authenticated requests to PGM API.

    Args:
        endpoint: API endpoint path
        consumidor: Consumer identifier
        data: Request data payload

    Returns:
        API response data

    Raises:
        Exception: If authentication or API request fails
    """
    if data is None:
        data = {}
    # Orçamento de tempo de token + chamada de negócio (CHATR-505). Cada fase
    # recebe como prazo do httpx o que sobra do orçamento, e o estouro sai como
    # `httpx.TimeoutException`, reportado uma vez, aqui (CHATR-495). O
    # `asyncio.timeout` com folga é só a rede de segurança para uma resposta
    # que chegue a conta-gotas (o prazo do httpx vale por leitura de socket).
    inicio = time.monotonic()
    fase = "token"

    def prazo_restante(teto: float = env.PGM_TOTAL_BUDGET_SECONDS) -> httpx.Timeout:
        restante = env.PGM_TOTAL_BUDGET_SECONDS - (time.monotonic() - inicio)
        segundos = min(teto, restante)
        if segundos <= 0:
            raise TimeoutError("orçamento de tempo da PGM esgotado")
        return httpx.Timeout(segundos, connect=min(_PGM_CONNECT_TIMEOUT_S, segundos))

    try:

        async def pedir_token() -> Any:
            return await internal_request(
                url=f"{env.CHATBOT_PGM_API_URL}/security/token",
                method="POST",
                request_kwargs={
                    "verify": False,
                    "headers": {},
                    "data": {
                        "grant_type": "password",
                        "Consumidor": consumidor,
                        "ChaveAcesso": env.CHATBOT_PGM_ACCESS_KEY,
                    },
                },
                timeout=prazo_restante(env.PGM_TOKEN_TIMEOUT_SECONDS),
            )

        async def chamar(access_token: str) -> Any:
            return await internal_request(
                url=f"{env.CHATBOT_PGM_API_URL}/{endpoint}",
                method="POST",
                request_kwargs={
                    "verify": False,
                    "headers": {"Authorization": f"Bearer {access_token}"},
                    "data": data,
                },
                timeout=prazo_restante(),
            )

        async with asyncio.timeout(env.PGM_TOTAL_BUDGET_SECONDS + _PGM_FOLGA_S):
            # O token vem do cache no Redis quando ainda vale (CHATR-496).
            access_token, do_cache = await obter_token(consumidor, pedir_token)
            logger.info(
                "Token de autenticação obtido com sucesso"
                + (" (cache)" if do_cache else "")
            )

            fase = "consulta"
            corpo_invalido: Optional[ValueError] = None
            try:
                response = await chamar(access_token)
            except json.JSONDecodeError as erro:
                # Corpo que não é JSON (ex.: a página HTML de um 401).
                if not do_cache:
                    raise
                response, corpo_invalido = None, erro

            if do_cache and token_sob_suspeita(response):
                await invalidar_token(consumidor, access_token)
                repetir = endpoint in _ENDPOINTS_DE_CONSULTA or e_a_recusa_padrao(
                    response
                )
                logger.warning(
                    {
                        "event": "pgm_token_sob_suspeita",
                        "endpoint": endpoint,
                        "consumidor": consumidor,
                        "repetir": repetir,
                        "resposta": resumir_resposta_pgm(response),
                    }
                )
                if repetir:
                    # Uma única vez, com outro token.
                    fase = "token"
                    access_token, _ = await obter_token(
                        consumidor, pedir_token, recusado=access_token
                    )
                    fase = "consulta"
                    response = await chamar(access_token)
                elif corpo_invalido is not None:
                    raise corpo_invalido

        resumo: Dict[str, Any] = {
            "event": "pgm_api_resposta",
            "endpoint": endpoint,
            "parametros": resumir_parametros_pgm(data),
        }
        if isinstance(response, dict):
            resumo["success"] = response.get("success")
            resumo["resposta"] = resumir_resposta_pgm(response.get("data"))
        else:
            resumo["resposta"] = resumir_resposta_pgm(response)
        logger.info(resumo)

        if response is None:
            logger.info(
                "A API não retornou nada. Valor esperado para o endpoint de cadastro de usuários."
            )
            return {"success": True}

        if response.get("success"):
            logger.info("A API retornou registros.")
            return response.get("data")

        # Mesmo acesso de antes: resposta de erro sem mensagem continua levantando.
        primeira_mensagem = response["data"][0]["value"]
        logger.info(
            {
                "event": "pgm_api_erro",
                "endpoint": endpoint,
                "mensagem": modelo_da_mensagem_pgm(primeira_mensagem),
            }
        )

        mensagens_unicas = list(
            set(
                item.get("value")
                for item in response.get("data", [])
                if item.get("value")
            )
        )
        motivos = (
            "\n\n".join(mensagens_unicas)
            if len(mensagens_unicas) > 1
            else mensagens_unicas[0]
            if mensagens_unicas
            else "Erro desconhecido"
        )

        return {"erro": True, "motivos": motivos}

    except (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException) as e:
        duracao_s = round(time.monotonic() - inicio, 1)
        logger.error(
            {
                "event": "pgm_api_timeout_error",
                "endpoint": endpoint,
                "consumidor": consumidor,
                "fase": fase,
                "duracao_s": duracao_s,
                "error": "Timeout ao conectar com o sistema de dívida ativa",
                "error_type": type(e).__name__,
            }
        )
        span = trace.get_current_span()
        span.set_attribute("pgm.timeout.fase", fase)
        span.set_attribute("pgm.timeout.duracao_s", duracao_s)
        await _reportar_falha_da_pgm(
            e, (endpoint, consumidor, data), fase, duracao_s, http_status_code=408
        )
        return {
            "erro": True,
            "motivos": "O sistema de dívida ativa está temporariamente indisponível. Por favor, tente novamente em alguns instantes.",
        }

    except Exception as e:
        logger.error(
            {
                "event": "pgm_api_general_error",
                "endpoint": endpoint,
                "consumidor": consumidor,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        )
        e_timeout = "timeout" in str(e).lower()
        await _reportar_falha_da_pgm(
            e,
            (endpoint, consumidor, data),
            fase,
            round(time.monotonic() - inicio, 1),
            http_status_code=408 if e_timeout else 0,
        )
        if e_timeout:
            return {
                "erro": True,
                "motivos": "O sistema de dívida ativa está temporariamente indisponível. Por favor, tente novamente em alguns instantes.",
            }
        raise


async def da_emitir_guia(
    parameters: Dict[str, Any], tipo: str
) -> Optional[Dict[str, Any]]:
    """
    Processa os parâmetros para emissão de guia.

    Args:
        parameters: Parâmetros da requisição
        tipo: Tipo de pagamento ("a_vista" ou "regularizacao")

    Returns:
        Parâmetros processados ou None se inválido
    """
    logger.info(
        {
            "event": "da_emitir_guia_started",
            "tipo": tipo,
            "parametros": resumir_parametros_pgm(parameters),
        }
    )

    itens_raw = parameters.get("itens_informados", [])
    try:
        if itens_raw:
            if isinstance(itens_raw, str):
                itens_informados = ast.literal_eval(itens_raw.strip())
                if not isinstance(itens_informados, (list, tuple)):
                    itens_informados = [str(int(float(itens_informados)))]
            elif isinstance(itens_raw, list):
                itens_informados = itens_raw
        else:
            itens_informados = [str(int(float(parameters.get("apenas_um_item"))))]

    except Exception as e:
        logger.error(
            {
                "event": "da_emitir_guia_parse_error",
                "error_type": type(e).__name__,
                "parametros": resumir_parametros_pgm(parameters),
                "itens_informados_tipo": type(itens_raw).__name__,
            }
        )
        itens_informados = [str(int(float(parameters.get("itens_informados", 1))))]

    try:
        dict_itens = ast.literal_eval(parameters.get("dicionario_itens", "{}"))
        if not isinstance(dict_itens, dict):
            raise ValueError("dict_itens não é um dicionário válido")

        def safe_eval(raw):
            if isinstance(raw, str) and raw.strip():
                return ast.literal_eval(raw)
            return raw or []

        lista_cdas = safe_eval(parameters.get("lista_cdas", "[]"))
        lista_efs = safe_eval(parameters.get("lista_efs", "[]"))
        lista_guias = safe_eval(parameters.get("lista_guias", "[]"))

        cdas, efs, guias = [], [], []

        for seq in itens_informados:
            valor = dict_itens.get(str(seq))

            if tipo == "a_vista":
                if valor in lista_cdas:
                    cdas.append(valor)
                elif valor in lista_efs:
                    efs.append(valor)
            elif tipo == "regularizacao" and valor in lista_guias:
                guias.append(valor)

        parametros_entrada = {"origem_solicitação": 0}
        if tipo == "a_vista":
            parametros_entrada.update({"cdas": cdas, "efs": efs})
        elif tipo == "regularizacao":
            parametros_entrada.update({"guias": guias})

        return parametros_entrada

    except Exception as e:
        logger.error(
            {
                "event": "da_emitir_guia_processing_error",
                "error_type": type(e).__name__,
                "parametros": resumir_parametros_pgm(parameters),
            }
        )
        return {"opcao_invalida": True}


# Campos que identificam um registro de guia na resposta da PGM.
CAMPOS_PGM_GUIA = ("codigoDeBarras", "pdf", "dataVencimento", "codigoQrEMVPix")

MENSAGEM_SEM_GUIA = (
    "A PGM respondeu sem nenhuma guia emitida. Nenhum pagamento pode ser "
    "feito com esta resposta; tente novamente."
)

# A PGM gera o PDF da guia num caminho terminado pelo GUID do documento:
# .../repositoriorelatorioscertidao/6a13bc0c-f48b-4459-858f-a836d673e210.pdf
GUID_NO_LINK = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def _id_da_guia(link: str) -> str:
    """
    Identificador da guia emitida.

    A PGM **não** devolve id de guia: o único campo parecido na resposta de
    emissão é `$id`, que é numeração de objeto do Json.NET — sequencial dentro
    da resposta, recomeça do 1 na chamada seguinte e não identifica nada.

    O GUID do PDF é o que sobra: é gerado pela PGM, único por guia emitida e
    estável. Não serve para consultar a guia na PGM depois, e o consumidor
    precisa saber disso (ver docs/decisions/CHATR-164-valor-e-itens.md).
    """
    if not isinstance(link, str):
        return ""

    encontrado = GUID_NO_LINK.search(link)
    return encontrado.group(1) if encontrado else ""


def _extrair_guias(registros: Any) -> List[Dict[str, Any]]:
    """
    Extrai todas as guias emitidas a partir da resposta da PGM.

    O EPGM emite uma guia por natureza de débito, então uma solicitação com N
    identificadores pode devolver N registros. Aceita também o registro único
    fora de lista.

    O valor não vem da PGM: é lido do próprio código de pagamento (campo 54 do
    Pix, com o código de barras como segunda fonte). Guia sem valor extraível
    segue no payload com `valor: None` — ela continua pagável, e omiti-la seria
    esconder do cidadão um débito em aberto.
    """
    if isinstance(registros, dict):
        registros = [registros]

    if not isinstance(registros, list):
        return []

    guias = []

    for item in registros:
        # `pgm_api` também devolve dicts que não são guia — {"success": True}
        # quando a resposta vem vazia. Sem o filtro, viraria guia em branco.
        if not isinstance(item, dict) or not any(
            item.get(campo) for campo in CAMPOS_PGM_GUIA
        ):
            continue

        link = item.get("pdf") or ""
        codigo_de_barras = item.get("codigoDeBarras") or ""
        # Lido, mas não devolvido: o EMV é a fonte primária do valor e continua
        # necessário aqui. Fora isso ele saiu do payload — o PDF da guia já
        # traz o QR Code e o copia-e-cola, e repetir o código cru na mensagem
        # só somava um bloco ilegível ao que o cidadão recebe (CHATR-176).
        pix = item.get("codigoQrEMVPix") or ""

        guias.append(
            {
                "id": _id_da_guia(link),
                "codigo_de_barras": codigo_de_barras,
                "link": link,
                "data_vencimento": item.get("dataVencimento") or "",
                "valor": valor_da_guia(pix, codigo_de_barras),
            }
        )

    return guias


async def processar_registros(
    endpoint: str, consumidor: str, parametros_entrada: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Processa os registros para emissão de guia.

    Devolve todas as guias emitidas em 'guias_emitidas'. Até CHATR-164 o loop
    sobrescrevia os mesmos campos a cada registro e só a última guia chegava ao
    consumidor, fazendo o cidadão pagar uma achando que quitou todas. Os campos
    no topo (codigo_de_barras, link, data_vencimento, pix) seguem existindo para
    os consumidores que ainda leem uma guia só, agora com a PRIMEIRA guia.

    Args:
        endpoint: Endpoint da API para processar
        consumidor: Identificador do consumidor
        parametros_entrada: Parâmetros de entrada processados

    Returns:
        Resultado do processamento
    """
    registros = await pgm_api(
        endpoint=endpoint, consumidor=consumidor, data=parametros_entrada
    )

    if isinstance(registros, dict) and "erro" in registros:
        return {
            "api_resposta_sucesso": False,
            "api_descricao_erro": registros["motivos"],
        }

    guias_emitidas = _extrair_guias(registros)

    # Sucesso sem nenhuma guia não é sucesso: o consumidor receberia
    # 'api_resposta_sucesso: true' sem nada para o cidadão pagar.
    if not guias_emitidas:
        logger.error(
            {
                "event": "processar_registros_sem_guia",
                "endpoint": endpoint,
                "resposta": resumir_resposta_pgm(registros),
            }
        )
        return {
            "api_resposta_sucesso": False,
            "api_descricao_erro": MENSAGEM_SEM_GUIA,
        }

    primeira = guias_emitidas[0]
    message = parametros_entrada.copy()
    message["api_resposta_sucesso"] = True
    message["guias_emitidas"] = guias_emitidas
    message["total_guias"] = len(guias_emitidas)
    # Campos no topo listados um a um, como a v2 faz no construtor de
    # EmitirGuiaResponse: um `update` com a guia inteira derramaria no topo
    # qualquer chave nova que `_extrair_guias` viesse a devolver.
    message["codigo_de_barras"] = primeira["codigo_de_barras"]
    message["link"] = primeira["link"]
    message["data_vencimento"] = primeira["data_vencimento"]

    return message


@interceptor(source={"source": "mcp", "tool": "divida_ativa"})
@log_execution_time
async def emitir_guia_regularizacao(parameters: Dict[str, Any]) -> Dict[str, Any]:
    """
    Emite guia de regularização.

    DEPRECATED (CHATR-120): use `emitir_guia_regularizacao_v2` de
    `src.tools.divida_ativa_v2`, exposta em POST /v2/emitir_guia_regularizacao.
    A v2 valida entrada e saída com Pydantic. Esta versão segue funcionando
    sem alterações enquanto os consumidores migram.
    """
    try:
        entrada = await da_emitir_guia(parameters, tipo="regularizacao")

        if not entrada:
            return {
                "api_resposta_sucesso": False,
                "api_descricao_erro": "Nenhum parâmetro válido fornecido",
            }

        return await processar_registros(
            endpoint="v2/guiapagamento/emitir/regularizacao",
            consumidor="emitir-guia-regularizacao",
            parametros_entrada=entrada,
        )

    except Exception as e:
        logger.error(
            {
                "event": "emitir_guia_regularizacao_error",
                "error_type": type(e).__name__,
                "parametros": resumir_parametros_pgm(parameters),
            }
        )
        return {
            "api_resposta_sucesso": False,
            "api_descricao_erro": (
                "Erro ao emitir guia de regularização. Tente novamente mais tarde."
            ),
        }


@interceptor(source={"source": "mcp", "tool": "divida_ativa"})
@log_execution_time
async def emitir_guia_a_vista(parameters: Dict[str, Any]) -> Dict[str, Any]:
    """
    Emite guia de pagamento à vista.

    DEPRECATED (CHATR-120): use `emitir_guia_a_vista_v2` de
    `src.tools.divida_ativa_v2`, exposta em POST /v2/emitir_guia. A v2 valida
    entrada e saída com Pydantic. Esta versão segue funcionando sem alterações
    enquanto os consumidores migram.
    """
    try:
        entrada = await da_emitir_guia(parameters, tipo="a_vista")

        if not entrada:
            return {
                "api_resposta_sucesso": False,
                "api_descricao_erro": "Nenhum parâmetro válido fornecido",
            }

        return await processar_registros(
            endpoint="v2/guiapagamento/emitir/avista",
            consumidor="emitir-guia-vista",
            parametros_entrada=entrada,
        )

    except Exception as e:
        logger.error(
            {
                "event": "emitir_guia_a_vista_error",
                "error_type": type(e).__name__,
                "parametros": resumir_parametros_pgm(parameters),
            }
        )

        return {
            "api_resposta_sucesso": False,
            "api_descricao_erro": (
                "Erro ao emitir guia à vista. Tente novamente mais tarde."
            ),
        }


def _itens_da_consulta(
    cdas: List[Any], efs: List[Any], guias: List[Any]
) -> List[Dict[str, Any]]:
    """
    Débitos do contribuinte como lista estruturada (CHATR-164).

    `debitos_msg` já levava algo parecido, mas com o tipo na chave do dict
    ('cda'/'ef'/'guia'), valor em texto e sem natureza — serve para montar
    mensagem, não para o consumidor processar. Aqui cada item tem a mesma
    forma, com valor numérico.

    É esta lista que permite ao consumidor rotular as guias emitidas: a PGM não
    diz a natureza de cada guia, mas o EPGM agrupa os débitos por natureza,
    então somar os itens por natureza reproduz o valor de cada guia.

    `valor` é float, e o casamento tem que arredondar: `round(soma, 2) ==
    round(valor_da_guia, 2)`. Igualdade exata de float falha em cerca de 29%
    das somas de 2 a 6 parcelas — os dois lados vêm de divisões por 100 que não
    são exatas em binário, então o erro aparece com os valores certos.

    Só a CDA traz `naturezaDivida`. A EF traz apenas número e saldo — a
    natureza dela sai por eliminação contra `naturezas_divida` (a lista
    agregada da consulta), e isso só é inequívoco quando sobra uma natureza
    para uma EF. A guia parcelada não tem natureza nem valor
    (`valorTotalGuia` vem vazio em todas as amostras).
    """
    itens: List[Dict[str, Any]] = []

    for cda in cdas:
        if not isinstance(cda, dict):
            continue
        itens.append(
            {
                "id": cda.get("cdaId") or "",
                "tipo": "cda",
                "natureza": cda.get("naturezaDivida") or None,
                "natureza_id": cda.get("naturezaDividaGrupoId") or None,
                "valor": valor_brl_para_numero(cda.get("valorSaldoTotal")),
            }
        )

    for ef in efs:
        if not isinstance(ef, dict):
            continue
        itens.append(
            {
                "id": ef.get("numeroExecucaoFiscal") or "",
                "tipo": "ef",
                # Lido mesmo sabendo que hoje não vem: se a PGM passar a
                # mandar, o campo é absorvido sem novo deploy.
                "natureza": ef.get("naturezaDivida") or None,
                "natureza_id": ef.get("naturezaDividaGrupoId") or None,
                "valor": valor_brl_para_numero(
                    ef.get("saldoExecucaoFiscalNaoParcelada")
                ),
            }
        )

    for guia in guias:
        if not isinstance(guia, dict):
            continue
        itens.append(
            {
                "id": guia.get("numero") or "",
                "tipo": "guia",
                "natureza": guia.get("naturezaDivida") or None,
                "natureza_id": guia.get("naturezaDividaGrupoId") or None,
                "valor": valor_brl_para_numero(guia.get("valorTotalGuia")),
            }
        )

    return itens


# Tipos aceitos em `consulta_debitos`, na ordem em que a mensagem de erro os
# lista. Cada um é também o nome do campo que traz o valor consultado.
TIPOS_CONSULTA_DEBITOS = (
    "cpfCnpj",
    "inscricaoImobiliaria",
    "cda",
    "numeroExecucaoFiscal",
    "numeroAutoInfracao",
)


def _erro_entrada_consulta(parameters: Any) -> Optional[str]:
    """Mensagem que nomeia o campo obrigatório ausente ou inválido, ou ``None``.

    Roda antes de qualquer chamada à PGM. O texto nunca ecoa o valor recebido
    em `consulta_debitos`: ele vem do cliente e não tem tamanho nem formato
    garantidos.
    """
    tipos = ", ".join(TIPOS_CONSULTA_DEBITOS)

    if not isinstance(parameters, dict):
        return (
            "Parâmetros inválidos: envie um objeto JSON com o campo 'consulta_debitos'."
        )

    tipo_consulta = parameters.get("consulta_debitos")
    if tipo_consulta is None or tipo_consulta == "":
        return (
            "Campo obrigatório 'consulta_debitos' ausente. "
            f"Informe o tipo da consulta: {tipos}."
        )

    if (
        not isinstance(tipo_consulta, str)
        or tipo_consulta not in TIPOS_CONSULTA_DEBITOS
    ):
        return f"Valor inválido em 'consulta_debitos'. Use um destes: {tipos}."

    valor = parameters.get(tipo_consulta)
    if valor is None:
        return (
            f"Campo obrigatório '{tipo_consulta}' ausente: informe o valor a "
            "consultar nesse campo."
        )

    if not isinstance(valor, str):
        return f"O campo '{tipo_consulta}' deve ser um texto."

    if tipo_consulta == "numeroAutoInfracao":
        ano = parameters.get("anoAutoInfracao")
        if ano is None:
            return (
                "Campo obrigatório 'anoAutoInfracao' ausente: informe o ano do "
                "Auto de Infração."
            )
        if not isinstance(ano, str):
            return "O campo 'anoAutoInfracao' deve ser um texto."

    return None


@interceptor(source={"source": "mcp", "tool": "divida_ativa"})
@log_execution_time
async def consultar_debitos(parameters: Dict[str, Any]) -> Dict[str, Any]:
    erro_entrada = _erro_entrada_consulta(parameters)
    if erro_entrada:
        return {"api_resposta_sucesso": False, "api_descricao_erro": erro_entrada}

    try:
        return_dict = {}

        tipo_consulta = parameters["consulta_debitos"]
        valor_usuario = parameters.get(tipo_consulta, "").strip()
        valor_limpo = "".join(c for c in valor_usuario if c.isdigit())

        if not valor_limpo:
            return {
                "api_resposta_sucesso": False,
                "api_descricao_erro": f"O valor informado '{valor_usuario}' não é válido.",
            }

        parametros_entrada = {"origem_solicitação": 0, tipo_consulta: valor_limpo}

        ano_limpo = ""

        if tipo_consulta == "numeroAutoInfracao":
            ano_usuario = parameters.get("anoAutoInfracao", "").strip()
            ano_limpo = "".join(c for c in ano_usuario if c.isdigit())

            if not ano_limpo:
                return {
                    "api_resposta_sucesso": False,
                    "api_descricao_erro": f"Por favor, informe apenas números para o ano do Auto de Infração. O valor informado '{ano_usuario}' não contém números válidos.",
                }

            parametros_entrada["anoAutoInfracao"] = ano_limpo

        registros = await pgm_api(
            endpoint="v2/cdas/dividas-contribuinte",
            consumidor="consultar-dividas-contribuinte",
            data=parametros_entrada,
        )

        if "erro" in registros:
            return {
                "api_resposta_sucesso": False,
                "api_descricao_erro": registros["motivos"],
            }

        return_dict["api_resposta_sucesso"] = True

        mapeia_descricoes = {
            "inscricaoImobiliaria": "Inscrição Imobiliária",
            "cda": "Certidão de Dívida Ativa",
            "cpfCnpj": "CPF/CNPJ",
            "numeroExecucaoFiscal": "Número de Execução Fiscal",
            "numeroAutoInfracao": "Nº e Ano do Auto de Infração",
        }

        msg, debitos, itens_pagamento = [], [], {}
        indice = 0

        msg.append(f"*{mapeia_descricoes[tipo_consulta]}*:")

        if tipo_consulta == "numeroAutoInfracao":
            msg.append(f"{valor_limpo} {ano_limpo}")
        else:
            msg.append(f"{valor_limpo}")

        if tipo_consulta == "inscricaoImobiliaria":
            msg.append("\n*Endereço do Imóvel:*")
            msg.append(f"{registros.get('enderecoImovel', 'N/A')}")

        debitos_np = registros.get("debitosNaoParceladosComSaldoTotal", {})
        cdas = debitos_np.get("cdasNaoAjuizadasNaoParceladas", [])
        efs = debitos_np.get("efsNaoParceladas", [])
        guias = registros.get("guiasParceladasComSaldoTotal", {}).get(
            "guiasParceladas", []
        )
        naturezas_divida = registros.get("naturezasDivida", [])

        if naturezas_divida:
            naturezas_divida_txt = (", ").join(naturezas_divida)
            msg.append(f"\n*Natureza da dívida:* {naturezas_divida_txt}")

        if cdas:
            msg.append("\n*Certidões de Dívida Ativa não parceladas:*")
            for cda in cdas:
                indice += 1
                itens_pagamento[indice] = cda["cdaId"]
                msg.append(f"*{indice}.* *CDA {cda['cdaId']}*")
                msg.append(f"Valor: {cda.get('valorSaldoTotal', 'N/A')}")
                debitos.append(
                    {"cda": cda["cdaId"], "valor": cda.get("valorSaldoTotal", "N/A")}
                )
            return_dict["lista_cdas"] = [c["cdaId"] for c in cdas]

        if efs:
            msg.append("\n*Execuções Fiscais não parceladas:*")
            for ef in efs:
                indice += 1
                itens_pagamento[indice] = ef["numeroExecucaoFiscal"]
                msg.append(f"*{indice}.* *EF {ef['numeroExecucaoFiscal']}*")
                msg.append(f"Valor: {ef.get('saldoExecucaoFiscalNaoParcelada', 'N/A')}")
                debitos.append(
                    {
                        "ef": ef["numeroExecucaoFiscal"],
                        "valor": ef.get("saldoExecucaoFiscalNaoParcelada", "N/A"),
                    }
                )
            return_dict["lista_efs"] = [e["numeroExecucaoFiscal"] for e in efs]

        if guias:
            msg.append("\n*Guias de parcelamento encontradas:*")
            for guia in guias:
                indice += 1
                itens_pagamento[indice] = guia["numero"]
                msg.append(
                    f"*{indice}.* *Guia nº {guia['numero']}* - Data do Último Pagamento: {guia.get('dataUltimoPagamento', 'N/A')}"
                )
                debitos.append(
                    {
                        "guia": guia["numero"],
                        "data_ultimo_pagamento": guia.get("dataUltimoPagamento", "N/A"),
                    }
                )
            return_dict["lista_guias"] = [g["numero"] for g in guias]

            msg.append("\n*Débitos não parcelados:*")
            msg.append("Valor total da dívida:")
            msg.append(f"{debitos_np.get('saldoTotalNaoParcelado', 'N/A')}")

        msg.append(f"\n*Data de Vencimento:* {registros.get('dataVencimento', 'N/A')}")

        return_dict.update(
            {
                "dicionario_itens": itens_pagamento,
                "total_itens_pagamento": indice,
                "mensagem_divida_contribuinte": "\n".join(msg),
                "guias_quantidade_total": len(return_dict.get("lista_guias", [])),
                "efs_cdas_quantidade_total": len(return_dict.get("lista_efs", []))
                + len(return_dict.get("lista_cdas", [])),
                "total_nao_parcelado": len(efs) + len(cdas),
                "total_parcelado": len(guias),
                "debitos_msg": debitos,
                "itens": _itens_da_consulta(cdas, efs, guias),
                # A lista agregada da consulta. Vai junto de `itens` porque é o
                # que permite deduzir a natureza da EF, que não a traz.
                "naturezas_divida": naturezas_divida,
            }
        )

        return return_dict

    except Exception as e:
        logger.error(
            {
                "event": "consultar_debitos_error",
                "error_type": type(e).__name__,
                "parametros": resumir_parametros_pgm(parameters),
            }
        )

        return {
            "api_resposta_sucesso": False,
            "api_descricao_erro": (
                "Erro ao consultar débitos. Tente novamente mais tarde."
            ),
        }
