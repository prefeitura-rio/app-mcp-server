"""
Serviço de API para consulta de IPTU - Integração Real

Este módulo implementa a integração com a API real da Prefeitura do Rio
para consulta de IPTU e geração de guias de pagamento.
"""

import asyncio
import re
from typing import List, Optional, Dict, Any
import httpx
import base64
import textwrap
import datetime as dt
from types import MappingProxyType

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
import uuid

from src.config import env
from src.tools.multi_step_service.workflows.iptu_pagamento.core.models import (
    DadosGuias,
    Guia,
    Cota,
    DadosCotas,
    Darm,
    DadosDarm,
    DadosDividaAtiva,
)
from src.tools.multi_step_service.workflows.iptu_pagamento.api.exceptions import (
    APIUnavailableError,
    DataNotFoundError,
    AuthenticationError,
    InvalidInscricaoError,
)
from src.tools.multi_step_service.workflows.iptu_pagamento.core.constants import (
    API_ASSINATURA_RECONEXAO,
    API_BACKOFF_BASE_SECONDS,
    API_CODIGO_RECONEXAO,
    API_MAX_TENTATIVAS,
    API_STATUS_ALERTA,
    API_STATUS_TRANSITORIOS,
)
from src.tools.multi_step_service.workflows.iptu_pagamento.pix_page_service import (
    IPTUPixPageService,
)

from loguru import logger
from pydantic import ValidationError
from src.utils.gcs_storage import upload_to_gcs
from src.utils.http_client import InterceptedHTTPClient
from src.utils.short_url import format_expires_at, get_short_url


# Origem das chamadas para o interceptor de erros. Mesma para todas as
# integrações deste workflow. Congelada (CHATR-500): o `error_interceptor`
# serializa `Mapping`, então o `MappingProxyType` chega íntegro ao report.
ERROR_SOURCE = MappingProxyType(
    {
        "source": "mcp",
        "tool": "multi_step_service",
        "workflow": "iptu_pagamento",
    }
)

# Campos dos parâmetros enviados às APIs do IPTU e da Dívida Ativa que
# identificam o contribuinte ou o imóvel (inscrição imobiliária, número da guia,
# cotas e exercício). No report ao error interceptor externo viram só tamanho e
# tipo (`resumir_texto_livre`), nunca o valor; a requisição de saída não muda
# (DEV-510).
CAMPOS_DO_CONTRIBUINTE = (
    "inscricao",
    "exercicio",
    "guia",
    "cotas",
    "inscricaoImobiliaria",
)

# Validade do PDF do DARM: vale para a signed URL do GCS e para o link curto,
# que não faz sentido sobreviver ao destino.
PDF_DARM_TTL = dt.timedelta(days=7)


def _corpo_resposta(response) -> str:
    """Lê o corpo da resposta com segurança (respostas binárias podem falhar ao decodificar)."""
    try:
        return response.text or ""
    except Exception:
        return ""


def _sanitizar_erro(mensagem: str) -> str:
    """
    Remove query strings da mensagem de erro antes de logar ou exibir.

    O token da API vai na query string, e algumas exceções do httpx (TooManyRedirects,
    UnsupportedProtocol, InvalidURL) embutem a URL completa na mensagem. Sem isso, o
    token chegaria ao log, ao interceptor e ao bloco "Detalhes técnicos" que o cidadão
    vê no chat.
    """
    return re.sub(r"\?[^\s'\"]*", "?<redacted>", mensagem or "")


def _resumo_corpo(response) -> str:
    """
    Metadado do corpo de uma resposta de erro para o log: só o tamanho.

    O corpo vem do backend do IPTU e pode ecoar a inscrição, a guia ou dados do
    contribuinte; a redação global não alcança esses valores sem formato nem
    rótulo (DEV-514).
    """
    return f"{len(_corpo_resposta(response))} chars"


def _resumo_lista(dados: Any) -> str:
    """Formato de uma resposta da API para o log, sem o conteúdo (DEV-514)."""
    if isinstance(dados, list):
        return f"list with {len(dados)} items"
    if isinstance(dados, dict):
        cotas = dados.get("Cotas")
        if isinstance(cotas, list):
            return f"dict with {len(cotas)} cotas"
        return f"dict with {len(dados)} keys"
    return type(dados).__name__


def _detalhe_erro(erro: Exception, inscricao: str) -> str:
    """
    Detalhe de uma exceção inesperada para o log e para a mensagem de erro, sem
    dado do contribuinte (DEV-514).

    Tira a query string (token), troca a inscrição (que vai no caminho da URL do
    imóvel) por um marcador e, num erro de validação do Pydantic, cuja mensagem
    repete os valores recebidos (CDA, nome, endereço), fica só com o tipo.
    """
    if isinstance(erro, ValidationError):
        return type(erro).__name__
    detalhe = _sanitizar_erro(str(erro))
    if inscricao:
        detalhe = detalhe.replace(inscricao, "<inscricao>")
    return detalhe


def _e_erro_transitorio(response) -> bool:
    """
    Indica se o erro é uma falha de conexão interna da fachada do IPTU (CHATR-121).

    Gateway errors são sempre transitórios. Já um 500 só é considerado transitório
    quando o corpo traz a assinatura de reconexão ("6000 - Connect required before
    calling other methods.") — um 500 genérico costuma ser erro de dado e insistir
    nele só atrasaria a resposta ao cidadão.
    """
    if response.status_code in API_STATUS_TRANSITORIOS:
        return True

    if response.status_code == 500:
        corpo = _corpo_resposta(response).strip().lower()
        return API_ASSINATURA_RECONEXAO in corpo or corpo.startswith(
            API_CODIGO_RECONEXAO
        )

    return False


def _tratar_resposta(endpoint: str, response, expect_json: bool) -> Any:
    """
    Converte a resposta da API no dado útil ou levanta a exceção de domínio correspondente.

    Raises:
        DataNotFoundError: Quando endpoint não existe (404)
        AuthenticationError: Quando falha autenticação (401)
        APIUnavailableError: Demais erros de comunicação
    """
    if response.status_code == 200:
        if expect_json:
            logger.info(f"API response successful for {endpoint}")
            return response.json()

        logger.info(f"API response successful for {endpoint} (binary/text)")
        return response.text

    if response.status_code == 404:
        logger.warning(f"API endpoint not found: {endpoint}")
        raise DataNotFoundError(f"Endpoint não encontrado: {endpoint}")

    if response.status_code == 401:
        logger.error(f"API authentication failed for {endpoint}")
        raise AuthenticationError("Falha na autenticação do serviço IPTU")

    if response.status_code in [500, 503]:
        logger.error(
            f"API internal error for {endpoint} "
            f"(HTTP {response.status_code}, body {_resumo_corpo(response)})"
        )
        raise APIUnavailableError(
            f"Serviço IPTU temporariamente indisponível (HTTP {response.status_code})"
        )

    logger.error(
        f"API error {response.status_code} for {endpoint} "
        f"(body {_resumo_corpo(response)})"
    )
    raise APIUnavailableError(
        f"Erro ao comunicar com serviço IPTU (HTTP {response.status_code})"
    )


class IPTUAPIService:
    """
    Serviço de API para consulta de IPTU da Prefeitura do Rio.

    Integra com a API real para:
    - Consultar guias disponíveis (ConsultarGuias)
    - Consultar cotas/parcelas (ConsultarCotas)
    - Gerar DARM para pagamento (ConsultarDARM)
    - Download PDF do DARM (DownloadPdfDARM)
    """

    def __init__(self, user_id: str = "unknown"):
        """
        Inicializa o serviço com configurações da API.

        Args:
            user_id: ID do usuário (WhatsApp number) para tracking de erros
        """
        self.api_base_url = env.IPTU_API_URL
        self.api_token = env.IPTU_API_TOKEN
        self.proxy = env.PROXY_URL
        self.user_id = user_id

        logger.info(f"IPTUAPIService initialized with API URL: {self.api_base_url}")

    @staticmethod
    def _limpar_inscricao(inscricao: str) -> str:
        """
        Remove caracteres não numéricos da inscrição imobiliária.

        Args:
            inscricao: Inscrição imobiliária

        Returns:
            Inscrição apenas com números
        """
        return re.sub(r"[^0-9]", "", inscricao)

    async def _make_api_request(
        self, endpoint: str, params: Dict[str, Any], expect_json: bool = True
    ) -> Optional[Any]:
        """
        Faz requisição à API com tratamento de erros e retry de falhas transitórias.

        Usa InterceptedHTTPClient para interceptação automática de erros.

        A fachada do IPTU pode responder HTTP 500 com "6000 - Connect required before
        calling other methods." quando a conexão dela com o backend legado cai. Como o
        erro é transitório, retentamos com backoff exponencial antes de desistir
        (CHATR-121).

        Args:
            endpoint: Nome do endpoint (ex: "ConsultarGuias")
            params: Parâmetros da requisição
            expect_json: Se True, espera resposta JSON. Se False, retorna texto bruto (para PDFs)

        Returns:
            Resposta JSON da API ou texto bruto

        Raises:
            APIUnavailableError: Quando API está indisponível (timeout, 500, 503, etc.)
            AuthenticationError: Quando falha autenticação (401)
            DataNotFoundError: Quando endpoint não existe (404)
        """
        url = f"{self.api_base_url}/{endpoint}"

        for tentativa in range(API_MAX_TENTATIVAS):
            e_ultima_tentativa = tentativa == API_MAX_TENTATIVAS - 1

            try:
                # O token vai no client, e não em params, para que o httpx o inclua na
                # query string sem que ele apareça no body reportado ao interceptor.
                async with InterceptedHTTPClient(
                    source=ERROR_SOURCE,
                    proxy=self.proxy,
                    timeout=30.0,
                    params={"token": self.api_token},
                    free_text_fields=CAMPOS_DO_CONTRIBUINTE,
                ) as client:
                    # Só reporta ao interceptor na última tentativa, para não gerar
                    # um alerta por retry de um erro que ainda pode se resolver
                    response = await client.get(
                        url,
                        params=params,
                        error_status_codes=API_STATUS_ALERTA
                        if e_ultima_tentativa
                        else None,
                    )

                    if _e_erro_transitorio(response) and not e_ultima_tentativa:
                        espera = API_BACKOFF_BASE_SECONDS * (2**tentativa)
                        logger.warning(
                            f"Transient API error for {endpoint} "
                            f"(HTTP {response.status_code}, "
                            f"attempt {tentativa + 1}/{API_MAX_TENTATIVAS}, "
                            f"body {_resumo_corpo(response)}) - "
                            f"retrying in {espera}s"
                        )
                        await asyncio.sleep(espera)
                        continue

                    return _tratar_resposta(endpoint, response, expect_json)

            except httpx.TimeoutException:
                # Não retenta: cada tentativa custa até 30s e estouraria o tempo de
                # resposta do chatbot
                logger.error(f"Timeout calling API endpoint {endpoint}")
                raise APIUnavailableError(
                    "Serviço IPTU não respondeu no tempo esperado. Por favor, tente novamente."
                )
            except (APIUnavailableError, AuthenticationError, DataNotFoundError):
                raise
            except Exception as e:
                # Sanitiza: a mensagem pode embutir a URL completa, com o token
                detalhe = _sanitizar_erro(str(e))
                logger.error(f"Error calling API endpoint {endpoint}: {detalhe}")
                raise APIUnavailableError(
                    f"Erro ao comunicar com serviço IPTU: {detalhe}"
                )

        # Defensivo: a última tentativa nunca faz `continue`, então o loop sempre
        # retorna ou levanta acima
        raise APIUnavailableError(
            f"Serviço IPTU indisponível após {API_MAX_TENTATIVAS} tentativas"
        )

    @staticmethod
    def parse_brazilian_currency(value_str: str) -> float:
        """
        Converte string de valor brasileiro para float.

        Formato brasileiro: "4.123,92" -> 4123.92

        Args:
            value_str: String com valor no formato brasileiro

        Returns:
            Valor convertido para float

        Examples:
            >>> IPTUAPIService.parse_brazilian_currency("1.234,56")
            1234.56
            >>> IPTUAPIService.parse_brazilian_currency("0,00")
            0.0
        """
        if not value_str or value_str == "0,00":
            return 0.0

        try:
            # Remove pontos (separador de milhar) e substitui vírgula por ponto
            clean_value = value_str.replace(".", "").replace(",", ".")
            return float(clean_value)
        except (ValueError, AttributeError):
            logger.warning(f"Failed to parse currency value: {value_str}")
            return 0.0

    # Alias para compatibilidade com código existente
    @staticmethod
    def _parse_brazilian_currency(value_str: str) -> float:
        """
        DEPRECATED: Use parse_brazilian_currency() instead.
        Mantido para compatibilidade com código existente.
        """
        return IPTUAPIService.parse_brazilian_currency(value_str)

    async def consultar_guias(
        self, inscricao_imobiliaria: str, exercicio: int
    ) -> Optional[DadosGuias]:
        """
        Consulta dados e guias disponíveis do IPTU por inscrição imobiliária.

        Args:
            inscricao_imobiliaria: Número da inscrição imobiliária
            exercicio: Ano do exercício fiscal (ex: 2025)

        Returns:
            DadosGuias com informações do IPTU e guias disponíveis ou None se não encontrado
        """
        # Limpa inscrição removendo caracteres não numéricos
        inscricao_clean = self._limpar_inscricao(inscricao_imobiliaria)

        # Consulta guias disponíveis
        guias_response = await self._make_api_request(
            endpoint="ConsultarGuias",
            params={"inscricao": inscricao_clean, "exercicio": str(exercicio)},
        )
        # Só o formato da resposta: o corpo traz inscrição, guias e valores (DEV-514)
        logger.debug(f"Guias response: {_resumo_lista(guias_response)}")
        if not guias_response:
            logger.info(f"No guides found (exercicio {exercicio})")
            return None

        if not isinstance(guias_response, list) or len(guias_response) == 0:
            logger.info("Empty guide list")
            return None

        # Converte response para objetos Guia usando Pydantic
        guias = []
        for guia_data in guias_response:
            try:
                guia = Guia(**guia_data)

                # Processa campos calculados
                guia.valor_numerico = self._parse_brazilian_currency(
                    guia.valor_iptu_original_guia
                )
                guia.valor_desconto_numerico = self._parse_brazilian_currency(
                    guia.valor_iptu_desconto_avista
                )
                guia.valor_parcelas_numerico = self._parse_brazilian_currency(
                    guia.valor_parcelas
                )
                guia.esta_quitada = guia.situacao.get("codigo") == "02"
                guia.esta_em_aberto = guia.situacao.get("codigo") == "01"

                guias.append(guia)
            except Exception as e:
                # Sem o dado nem a mensagem: a do Pydantic repete o valor recebido
                logger.warning(f"Failed to parse guia data: {type(e).__name__}")
                continue

        # Retorna TODAS as guias (pagas e em aberto)
        # O workflow decidirá se há guias pagáveis ou não
        if not guias:
            logger.info("No guides parsed from response")
            return None

        # Cria objeto de dados das guias usando a estrutura simplificada
        dados_guias = DadosGuias(
            inscricao_imobiliaria=inscricao_clean,
            exercicio=str(exercicio),
            guias=guias,  # Retorna todas, não só as em aberto
            total_guias=len(guias),
        )

        logger.info(
            f"IPTU data retrieved for inscricao with {len(guias)} guides (all statuses)"
        )
        return dados_guias

    async def obter_cotas(
        self,
        inscricao_imobiliaria: str,
        exercicio: int,
        numero_guia: str,
        tipo_guia: Optional[str] = None,
    ) -> Optional[DadosCotas]:
        """
        Consulta cotas disponíveis para uma guia específica.

        Args:
            inscricao_imobiliaria: Número da inscrição imobiliária
            exercicio: Ano do exercício fiscal
            numero_guia: Número da guia (ex: "00")
            tipo_guia: Tipo da guia (opcional, para evitar consulta redundante)
                      No workflow, pode ser obtido dos dados das guias já carregadas:
                      guia_selecionada = next((g for g in state.data["dados_guias"].guias if g.numero_guia == numero_guia), None)
                      tipo_guia = guia_selecionada.tipo if guia_selecionada else None

        Returns:
            DadosCotas com informações das cotas disponíveis ou None se não encontrado
        """
        # Limpa inscrição removendo caracteres não numéricos
        inscricao_clean = self._limpar_inscricao(inscricao_imobiliaria)

        # Consulta cotas disponíveis para esta guia
        cotas_response = await self._make_api_request(
            endpoint="ConsultarCotas",
            params={
                "inscricao": inscricao_clean,
                "exercicio": str(exercicio),
                "guia": numero_guia,
            },
        )
        logger.debug(f"Cotas response: {_resumo_lista(cotas_response)}")

        if not cotas_response or "Cotas" not in cotas_response:
            logger.warning("No cotas found for guia")
            return None

        # Converte response para objetos Cota usando Pydantic
        cotas = []
        for cota_data in cotas_response["Cotas"]:
            try:
                cota = Cota(**cota_data)

                # Processa campos calculados
                cota.valor_numerico = self._parse_brazilian_currency(cota.valor_cota)
                cota.valor_pago_numerico = self._parse_brazilian_currency(
                    cota.valor_pago
                )
                cota.dias_atraso_numerico = (
                    int(cota.quantidade_dias_atraso)
                    if cota.quantidade_dias_atraso.isdigit()
                    else 0
                )
                cota.esta_paga = cota.situacao.get("codigo") == "01"
                cota.esta_vencida = cota.situacao.get("codigo") == "03"

                cotas.append(cota)
            except Exception as e:
                logger.warning(f"Failed to parse cota data: {type(e).__name__}")
                continue

        # Calcula valor total
        valor_total = sum(c.valor_numerico for c in cotas)

        # Usa tipo da guia fornecido ou valor padrão se não informado
        if not tipo_guia:
            tipo_guia = "ORDINÁRIA"

        # Cria objeto de dados das cotas
        dados_cotas = DadosCotas(
            inscricao_imobiliaria=inscricao_clean,
            exercicio=str(exercicio),
            numero_guia=numero_guia,
            tipo_guia=tipo_guia,
            cotas=cotas,
            total_cotas=len(cotas),
            valor_total=valor_total,
        )

        logger.info(f"Cotas data retrieved for guia with {len(cotas)} cotas")
        return dados_cotas

    async def consultar_darm(
        self,
        inscricao_imobiliaria: str,
        exercicio: int,
        numero_guia: str,
        cotas_selecionadas: List[str],
    ) -> Optional[DadosDarm]:
        """
        Consulta DARM para cotas específicas de uma guia.

        Args:
            inscricao_imobiliaria: Inscrição imobiliária
            exercicio: Ano do exercício
            numero_guia: Número da guia
            cotas_selecionadas: Lista das cotas selecionadas (ex: ["01", "02"])

        Returns:
            DadosDarm com dados do DARM ou None se não encontrar
        """
        # Limpa inscrição removendo caracteres não numéricos
        inscricao_clean = self._limpar_inscricao(inscricao_imobiliaria)

        # Converte lista de cotas para string separada por vírgula
        cotas_str = ",".join(cotas_selecionadas)

        # Faz requisição para ConsultarDARM
        darm_response = await self._make_api_request(
            endpoint="ConsultarDARM",
            params={
                "inscricao": inscricao_clean,
                "exercicio": str(exercicio),
                "guia": numero_guia,
                "cotas": cotas_str,
            },
        )

        if not darm_response:
            logger.warning(f"No DARM found for guia ({len(cotas_selecionadas)} cotas)")
            return None

        try:
            # Cria objeto Darm usando Pydantic
            darm = Darm(**darm_response)

            # Processa valores numéricos
            darm.valor_numerico = self._parse_brazilian_currency(darm.valor_a_pagar)

            # Gera código de barras a partir da sequencia_numerica (linha digitável)
            if darm.sequencia_numerica:
                # Remove pontos e espaços para criar código de barras
                darm.codigo_barras = darm.sequencia_numerica.replace(".", "").replace(
                    " ", ""
                )

            if darm.qr_code_pix:
                try:
                    pix_page_service = IPTUPixPageService(user_id=self.user_id)
                    darm.pix_page_url = await pix_page_service.create_pix_copy_page_url(
                        qr_code_pix=darm.qr_code_pix,
                        pix_code=darm.chave_pix,
                    )
                except Exception as e:
                    logger.warning(f"Falha ao gerar página do Pix: {str(e)}")

            # Cria DadosDarm
            dados_darm = DadosDarm(
                inscricao_imobiliaria=inscricao_clean,
                exercicio=str(exercicio),
                numero_guia=numero_guia,
                cotas_selecionadas=cotas_selecionadas,
                darm=darm,
            )

            logger.info(
                f"DARM data retrieved for guia ({len(cotas_selecionadas)} cotas)"
            )
            return dados_darm

        except Exception as e:
            # Só o tipo: a mensagem do Pydantic repete os campos do DARM (nome,
            # endereço, inscrição)
            logger.error(f"Error processing DARM data: {type(e).__name__}")
            return None

    async def download_pdf_darm(
        self,
        inscricao_imobiliaria: str,
        exercicio: int,
        numero_guia: str,
        cotas_selecionadas: List[str],
    ) -> Optional[str]:
        """
        Faz download do PDF da DARM em formato base64.

        Args:
            inscricao_imobiliaria: Inscrição imobiliária
            exercicio: Ano do exercício
            numero_guia: Número da guia
            cotas_selecionadas: Lista das cotas selecionadas (ex: ["01", "02"])

        Returns:
            String base64 do PDF ou None se falhar
        """
        # Limpa inscrição removendo caracteres não numéricos
        inscricao_clean = self._limpar_inscricao(inscricao_imobiliaria)

        # Converte lista de cotas para string separada por vírgula
        cotas_str = ",".join(cotas_selecionadas)

        # Faz requisição esperando resposta de texto (base64)
        pdf_base64 = await self._make_api_request(
            endpoint="DownloadPdfDARM",
            params={
                "inscricao": inscricao_clean,
                "exercicio": str(exercicio),
                "guia": numero_guia,
                "cotas": cotas_str,
            },
            expect_json=False,  # Espera texto/base64, não JSON
        )

        if pdf_base64 and not pdf_base64.startswith("<!DOCTYPE"):
            # Retorna apenas se não for uma página de erro HTML
            logger.info("DARM PDF downloaded successfully")
            signed_url = await upload_to_gcs(
                conteudo=base64.b64decode(pdf_base64),
                blob_path=f"iptu/{uuid.uuid4()}.pdf",
                content_type="application/pdf",
                ttl=PDF_DARM_TTL,
            )
            expires_at = dt.datetime.now(dt.timezone.utc) + PDF_DARM_TTL
            shorted_url = await get_short_url(
                url=signed_url,
                title="PDF para pagamento de cotas do IPTU",
                description="Documento para pagamento das cotas selecionadas do IPTU.",
                source=ERROR_SOURCE,
                expires_at=format_expires_at(expires_at),
            )
            # Encurtador fora do ar não pode impedir o pagamento: a signed URL é
            # longa, mas funciona. Mesmo fallback da página Pix.
            return shorted_url or signed_url
        else:
            logger.warning("PDF download failed or returned HTML error page")
            return None

    async def get_imovel_info(self, inscricao: str) -> Optional[Dict]:
        """
        Faz uma requisição GET na API REST de IPTU utilizando a VPN interna.

        Usa InterceptedHTTPClient para interceptação automática de erros.

        Args:
            inscricao (str): Número da inscrição do imóvel.

        Returns:
            dict: Resposta JSON da API com endereco e proprietario, ou None se erro

        Raises:
            APIUnavailableError: Quando API está indisponível (timeout, 500, 503, etc.)
            AuthenticationError: Quando falha autenticação (401)
        """
        inscricao_clean = self._limpar_inscricao(inscricao=inscricao)

        logger.info("Iniciando consulta de imóvel via VPN")
        url = f"{env.WA_IPTU_URL}/{inscricao_clean}"
        try:
            encrypted_token = encrypt_token_rsa(
                chave_publica_pem=env.WA_IPTU_PUBLIC_KEY, token=env.WA_IPTU_TOKEN
            )
            auth_header = f"Basic {encrypted_token}"
            headers = {"Authorization": auth_header}

            # A inscrição vai no caminho da URL: o log (DEV-514) e o report ao
            # interceptor (DEV-510) levam só a base, sem ela
            logger.info(f"Imovel info URL: {env.WA_IPTU_URL}/<inscricao>")
            async with InterceptedHTTPClient(
                source=ERROR_SOURCE,
                timeout=30.0,
                report_endpoint=f"{env.WA_IPTU_URL}/<inscricao>",
            ) as client:
                # Erros de status code são automaticamente interceptados
                response = await client.get(url, headers=headers)

            if response.status_code == 200:
                response_data = response.json()
                endereco_completo = f"{response_data['tipoLogradouro']} {response_data['nomeLogradouro']}, {response_data['numPorta']}, {response_data.get('complEndereco', '')}, {response_data['bairro']}, {response_data['cep']}"
                return {
                    "endereco": endereco_completo.strip(", "),
                    "proprietario": response_data["proprietarioPrincipal"],
                }
            elif response.status_code == 401:
                logger.error(
                    f"Erro de autenticação ao consultar imóvel. Status: {response.status_code}"
                )
                raise AuthenticationError(
                    "Falha na autenticação do serviço de dados do imóvel"
                )
            elif response.status_code in [500, 503]:
                logger.error(
                    f"Erro de servidor ao consultar imóvel. Status: {response.status_code}"
                )
                raise APIUnavailableError(
                    f"Serviço de dados do imóvel temporariamente indisponível (HTTP {response.status_code})"
                )
            elif response.status_code == 404:
                logger.warning("Imóvel não encontrado para a inscrição informada")
                return None
            elif response.status_code == 400:
                logger.error(
                    f"Erro ao consultar imóvel. Status: {response.status_code}"
                )
                error_data = response.json()
                if error_data.get("codigo") == "033":
                    logger.warning("Inscrição inválida - Código 033")
                    raise InvalidInscricaoError(
                        inscricao=inscricao_clean,
                        message=f"Inscrição imobiliária {inscricao_clean} não encontrada no sistema",
                    )
            else:
                logger.error("Erro ao consultar dados do imóvel")
                raise APIUnavailableError(
                    f"Erro ao comunicar com serviço de dados do imóvel (HTTP {response.status_code})"
                )

        except httpx.TimeoutException:
            logger.error("Timeout ao consultar dados do imóvel")
            raise APIUnavailableError(
                "Serviço de dados do imóvel não respondeu no tempo esperado"
            )
        except (APIUnavailableError, AuthenticationError, InvalidInscricaoError):
            raise
        except Exception as e:
            detalhe = _detalhe_erro(e, inscricao_clean)
            logger.error(f"Erro ao consultar dados do imóvel: {detalhe}")
            raise APIUnavailableError(
                f"Erro ao comunicar com serviço de dados do imóvel: {detalhe}"
            )

    async def get_divida_ativa_info(self, inscricao: str) -> Optional[DadosDividaAtiva]:
        """
        Consulta a API de Dívida Ativa para obter informações sobre débitos.

        Usa InterceptedHTTPClient para interceptação automática de erros.

        Args:
            inscricao (str): Número da inscrição do imóvel.

        Returns:
            DadosDividaAtiva com informações processadas de dívida ativa, ou None se não houver débitos.

        Raises:
            APIUnavailableError: Quando API está indisponível (timeout, 500, 503, etc.)
            AuthenticationError: Quando falha autenticação (401)
        """
        inscricao_clean = self._limpar_inscricao(inscricao=inscricao)

        logger.info("Iniciando consulta de dívida ativa")

        try:
            async with InterceptedHTTPClient(
                source=ERROR_SOURCE,
                timeout=30.0,
                proxy=self.proxy,
                free_text_fields=CAMPOS_DO_CONTRIBUINTE,
            ) as client:
                # Autenticação - erros são automaticamente interceptados
                auth_response = await client.post(
                    f"{env.DIVIDA_ATIVA_API_URL}/security/token",
                    data={
                        "verify": False,
                        "grant_type": "password",
                        "Consumidor": "consultar-dividas-contribuinte",
                        "ChaveAcesso": env.DIVIDA_ATIVA_ACCESS_KEY,
                    },
                )

                if auth_response.status_code == 401:
                    logger.error("Falha na autenticação da Dívida Ativa")
                    raise AuthenticationError(
                        "Falha na autenticação do serviço de Dívida Ativa"
                    )
                elif auth_response.status_code in [500, 503]:
                    logger.error(
                        f"Erro de servidor na autenticação da Dívida Ativa: {auth_response.status_code}"
                    )
                    raise APIUnavailableError(
                        f"Serviço de Dívida Ativa temporariamente indisponível (HTTP {auth_response.status_code})"
                    )

                auth_response_json = auth_response.json()
                if "access_token" not in auth_response_json:
                    logger.error("Token não encontrado na resposta de autenticação")
                    raise AuthenticationError(
                        "Falha ao obter token de autenticação da Dívida Ativa"
                    )

                token = f"Bearer {auth_response_json['access_token']}"
                logger.info("Token de autenticação obtido com sucesso")

                # Consulta de dívidas - erros são automaticamente interceptados
                response = await client.post(
                    f"{env.DIVIDA_ATIVA_API_URL}/v2/cdas/dividas-contribuinte",
                    headers={"Authorization": token},
                    data={
                        "origem_solicitação": 0,
                        "inscricaoImobiliaria": inscricao_clean,
                    },
                )

                if response.status_code == 200:
                    response_data = response.json()
                    logger.info("Consulta de dívida ativa realizada com sucesso")
                    return DadosDividaAtiva.from_api_response(response_data)
                elif response.status_code == 404:
                    logger.info("Nenhuma dívida ativa encontrada")
                    return None
                elif response.status_code == 401:
                    logger.error("Erro de autenticação ao consultar dívidas")
                    raise AuthenticationError(
                        "Falha na autenticação ao consultar dívidas"
                    )
                elif response.status_code in [500, 503]:
                    logger.error(
                        f"Erro de servidor ao consultar dívidas. Status: {response.status_code}"
                    )
                    raise APIUnavailableError(
                        f"Serviço de Dívida Ativa temporariamente indisponível (HTTP {response.status_code})"
                    )
                else:
                    logger.error(
                        f"Erro ao consultar dívida ativa. Status: {response.status_code}"
                    )
                    raise APIUnavailableError(
                        f"Erro ao comunicar com serviço de Dívida Ativa (HTTP {response.status_code})"
                    )

        except httpx.TimeoutException:
            logger.error("Timeout ao consultar dívida ativa")
            raise APIUnavailableError(
                "Serviço de Dívida Ativa não respondeu no tempo esperado"
            )
        except (APIUnavailableError, AuthenticationError):
            raise
        except Exception as e:
            detalhe = _detalhe_erro(e, inscricao_clean)
            logger.error(f"Erro ao consultar dívida ativa: {detalhe}")
            raise APIUnavailableError(
                f"Erro ao comunicar com serviço de Dívida Ativa: {detalhe}"
            )


def encrypt_token_rsa(chave_publica_pem: str, token: str) -> str:
    utc_now = dt.datetime.now(dt.timezone.utc)
    datahora_str = utc_now.strftime("%d/%m/%Y %H:%M:%S")

    dataHoraToken = datahora_str + token

    dataHoraToken_bytes = dataHoraToken.encode("utf-16-le")

    pem_formatado = convert_base64_to_pem(chave_publica_pem)
    public_key = serialization.load_pem_public_key(pem_formatado.encode())

    encrypted = public_key.encrypt(dataHoraToken_bytes, padding.PKCS1v15())

    return base64.b64encode(encrypted).decode("ascii")


def convert_base64_to_pem(base64_key: str) -> str:
    if "BEGIN PUBLIC KEY" in base64_key:
        return base64_key.strip()
    wrapped = textwrap.fill(base64_key, 64)
    return f"-----BEGIN PUBLIC KEY-----\n{wrapped}\n-----END PUBLIC KEY-----"
