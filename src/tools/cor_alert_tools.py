import asyncio
import unicodedata
import uuid
from types import MappingProxyType
from typing import Any, Dict, Mapping

from src.utils.background import disparar_em_background
from src.utils.bigquery import (
    save_cor_alert_in_bq_background,
    save_cor_alert_to_queue_background,
    get_datetime,
)
from src.config.env import (
    COR_ALERT_WRITE_DEADLINE_SECONDS,
    ENVIRONMENT,
    GOOGLE_MAPS_API_URL,
    GOOGLE_MAPS_API_KEY,
)
from src.utils.log import logger
from src.utils.pii import resumir_texto_livre
from src.utils.error_interceptor import interceptor
from src.utils.http_client import InterceptedHTTPClient


# Valid alert types and severities.
#
# `tuple` e não `frozenset`: a ordem chega ao cidadão, via `", ".join(...)` na
# mensagem de erro de `create_cor_alert`.
VALID_ALERT_TYPES: tuple[str, ...] = ("alagamento", "enchente", "bolsao")
VALID_SEVERITIES: tuple[str, ...] = ("baixa", "alta", "critica")

# Argumentos que o `@interceptor` da geolocalização reporta só como metadado
# (tamanho e tipos de dado pessoal), nunca o valor: é o endereço que o cidadão
# digitou (DEV-387).
_ARGUMENTOS_DO_ENDERECO: tuple[str, ...] = ("address",)

# Argumentos que o `@interceptor` de `create_cor_alert` reporta só como
# metadado: o relato e o endereço que o cidadão escreveu, que podem trazer nome
# de pessoa e o endereço de casa (DEV-916).
_ARGUMENTOS_DO_RELATO: tuple[str, ...] = ("description", "address")

NEIGHBORHOOD_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "jd america": "jardim america",
        "jardim america": "jardim america",
        "acari": "acari",
        "guaratiba": "guaratiba",
    }
)


# Tipos de resultado do Google Maps que só localizam uma área maior que o bairro
# (a cidade, o estado ou o país). O texto vai à consulta com `, Rio de Janeiro,
# RJ` acrescentado, então um endereço que o Google não reconhece (texto sem rua
# nem bairro) volta como `status == "OK"` com o resultado da própria cidade: um
# ponto no Centro que o alerta gravaria como a localização do cidadão, e de onde
# o reverse geocode ainda tiraria um bairro (DEV-1047, DEV-1051). Bairro vem como
# `sublocality`/`neighborhood` e rua como `route`/`street_address`: nenhum deles
# cabe aqui. Fonte única da regra: a busca de equipamentos
# (`src/tools/equipments/utils.py`) importa daqui.
_TIPOS_SO_DA_CIDADE: frozenset[str] = frozenset(
    {
        "locality",
        "political",
        "colloquial_area",
        "country",
        "administrative_area_level_1",
        "administrative_area_level_2",
    }
)


def _resultado_so_da_cidade(result: Mapping[str, Any]) -> bool:
    """O resultado do Google resolve só a cidade (ou algo maior), sem rua nem bairro.

    Resultado sem `types` não se classifica e segue como válido: a decisão só
    recusa o que o Google disse, explicitamente, ser da cidade para cima.
    """
    tipos = result.get("types")
    if not isinstance(tipos, list) or not tipos:
        return False
    return all(tipo in _TIPOS_SO_DA_CIDADE for tipo in tipos)


def _normalize_text(value: str) -> str:
    """Normalize text for consistent string comparison."""
    if not value:
        return ""
    normalized = unicodedata.normalize("NFKD", value.strip())
    without_accents = "".join(
        char for char in normalized if not unicodedata.combining(char)
    )
    return " ".join(without_accents.lower().split())


def normalize_neighborhood(value: str) -> str:
    """Normalize and map neighborhood aliases."""
    normalized = _normalize_text(value)
    return NEIGHBORHOOD_ALIASES.get(normalized, normalized)


def _extract_google_neighborhood(result: Dict[str, Any]) -> str:
    """Extract neighborhood from a Google Maps geocoding result."""
    components = result.get("address_components", [])
    if not isinstance(components, list):
        return ""

    for target_type in ("sublocality_level_1", "sublocality", "neighborhood"):
        for component in components:
            if not isinstance(component, dict):
                continue
            types = component.get("types", [])
            if target_type in types:
                return str(
                    component.get("long_name") or component.get("short_name") or ""
                )
    return ""


async def _registrar_com_prazo(coro, *, nome: str, descricao: str) -> bool:
    """Espera a escrita do alerta por um prazo; estourado, ela segue sozinha.

    Alerta de severidade alta/crítica não passa pelo buffer de agrupamento (ver
    `_SEVERIDADES_SEM_LOTE` em `src/utils/bigquery.py`), justamente para existir
    numa tabela consultável durante a ocorrência. O efeito colateral é que a
    tool passava a esperar um insert direto com retry: com o BigQuery fora, são
    três tentativas com backoff, duas vezes (registro e fila de despacho) —
    dezenas de segundos de espera para quem está relatando uma emergência.

    O `shield` é o ponto central e não é decoração. `wait_for` sozinho cancela a
    corrotina ao estourar o prazo, e uma escrita cancelada antes de a thread do
    pool começar não deixa rastro nenhum: não há linha no buffer nem item na
    DLQ, porque ela nunca chegou a falhar no BigQuery. Com o shield, o prazo
    vale só para *esperar* — a escrita continua e a durabilidade segue com
    retry e DLQ, como em qualquer outra escrita do módulo.

    A task vem de `disparar_em_background`, que a mantém referenciada até o fim.
    Sem isso, ao descartar o shield o único dono da task sumiria e o coletor de
    lixo poderia levá-la no meio do caminho.

    Returns:
        bool: `True` se a escrita terminou dentro do prazo. O retorno existe
        para o log de quem chama não afirmar "registrado" sobre algo que ainda
        está em voo — a mesma razão pela qual o span de escrita passou a
        distinguir enfileiramento de gravação (ver `_gravar_linha`).
    """
    task = disparar_em_background(coro, nome=nome)
    try:
        await asyncio.wait_for(
            asyncio.shield(task), timeout=COR_ALERT_WRITE_DEADLINE_SECONDS
        )
        return True
    except asyncio.TimeoutError:
        logger.warning(
            f"{descricao} não confirmou em {COR_ALERT_WRITE_DEADLINE_SECONDS}s; "
            "a escrita segue em background (retry e DLQ cuidam da durabilidade)."
        )
    except Exception:
        # A corrotina de escrita já trata e registra as próprias falhas; este
        # ramo existe para que nada que escape dela derrube a resposta da tool
        # ao usuário, que é o registro do alerta em si.
        logger.exception(f"{descricao} falhou")
    return False


async def _get_neighborhood_from_reverse_geocode(lat: float, lng: float) -> dict:
    """Try to extract neighborhood via Google Maps reverse geocoding (lat/lng → address)."""
    try:
        params = {"latlng": f"{lat},{lng}", "key": GOOGLE_MAPS_API_KEY}
        async with InterceptedHTTPClient(
            user_id="unknown",
            source={
                "source": "mcp",
                "tool": "cor_alert",
                "function": "reverse_geocode",
            },
            # A coordenada do cidadão: no report da falha, só metadado (DEV-387).
            free_text_fields=("latlng",),
            timeout=10.0,
        ) as client:
            response = await client.get(GOOGLE_MAPS_API_URL, params=params)
            response.raise_for_status()
            data = response.json()

        if data.get("status") == "OK":
            for result in data["results"]:
                bairro_raw = _extract_google_neighborhood(result)
                if bairro_raw:
                    return {
                        "bairro_raw": bairro_raw,
                        "bairro_normalizado": normalize_neighborhood(bairro_raw),
                    }
    except Exception as e:
        # Só o tipo: `str(e)` do httpx traz a URL, com a coordenada exata (DEV-340).
        logger.warning(f"Erro ao fazer reverse geocoding: {type(e).__name__}")
    return {}


@interceptor(
    source={"source": "mcp", "tool": "cor_alert"},
    free_text_params=_ARGUMENTOS_DO_ENDERECO,
)
async def get_coordinates_google(address: str) -> dict:
    """
    Get coordinates from Google Maps API.

    Args:
        address: Address to geocode

    Returns:
        Dictionary with lat, lng, and provider, or empty dict if failed or if
        Google resolves only the city (no street or neighborhood): the city
        point is not where the citizen is (DEV-1051).
    """
    # Texto em branco não é endereço: sem este corte, a consulta seria só
    # `, Rio de Janeiro, RJ`, que o Google resolve para o ponto da cidade.
    if not address or not address.strip():
        return {}

    try:
        full_address = f"{address}, Rio de Janeiro, RJ"
        params = {"address": full_address, "key": GOOGLE_MAPS_API_KEY}

        async with InterceptedHTTPClient(
            user_id="unknown",
            source={
                "source": "mcp",
                "tool": "cor_alert",
                "function": "get_coordinates_google",
            },
            # O endereço vai nos `params`: no report da falha, só metadado (DEV-387).
            free_text_fields=("address",),
            timeout=10.0,
        ) as client:
            response = await client.get(GOOGLE_MAPS_API_URL, params=params)
            response.raise_for_status()
            data = response.json()

        if data["status"] == "OK":
            first_result = data["results"][0]
            if _resultado_so_da_cidade(first_result):
                # Sem coordenada, o alerta segue com o texto do cidadão e sem
                # localização, como quando o Google não responde. Nada do
                # endereço no log (DEV-340).
                logger.info(
                    "Geocode do alerta resolveu só a cidade: sem coordenada nem bairro"
                )
                return {}
            location = first_result["geometry"]["location"]
            bairro_raw = _extract_google_neighborhood(first_result)
            return {
                "lat": location["lat"],
                "lng": location["lng"],
                "address": first_result["formatted_address"],
                "provider": "Google Maps",
                "bairro_raw": bairro_raw,
                "bairro_normalizado": normalize_neighborhood(bairro_raw),
            }
    except Exception as e:
        # Só o tipo: `str(e)` do httpx traz a URL, com o endereço do cidadão (DEV-340).
        logger.warning(f"Erro ao geolocalizar com Google Maps: {type(e).__name__}")

    return {}


@interceptor(
    source={"source": "mcp", "tool": "cor_alert"},
    free_text_params=_ARGUMENTOS_DO_ENDERECO,
)
async def geocode_address(address: str) -> dict:
    """
    Geocode an address using Google Maps API.

    Args:
        address: Address to geocode

    Returns:
        Dictionary with lat, lng, address, provider, neighborhood fields,
        or empty dict if failed
    """
    coords = await get_coordinates_google(address)

    # Se encontrou coords mas não encontrou bairro, tenta reverse geocoding
    if coords and not coords.get("bairro_raw") and GOOGLE_MAPS_API_KEY:
        logger.info("Coords encontradas mas sem bairro, tentando reverse geocoding...")
        neighborhood = await _get_neighborhood_from_reverse_geocode(
            coords["lat"], coords["lng"]
        )
        if neighborhood:
            coords["bairro_raw"] = neighborhood["bairro_raw"]
            coords["bairro_normalizado"] = neighborhood["bairro_normalizado"]
            logger.info(
                f"Bairro encontrado via reverse geocoding: {coords['bairro_normalizado']}"
            )

    return coords


@interceptor(
    source={"source": "mcp", "tool": "cor_alert"},
    extract_user_id=lambda args, kwargs: (
        kwargs.get("user_id") or (args[0] if args else "unknown")
    ),
    free_text_params=_ARGUMENTOS_DO_RELATO,
)
async def create_cor_alert(
    user_id: str,
    alert_type: str,
    severity: str,
    description: str,
    address: str,
) -> dict:
    """
    Registra um alerta de incidente hidrico (alagamento, enchente ou bolsao).

    IMPORTANTE: O campo 'description' deve conter o RELATO DIRETO do usuario sobre o que
    esta acontecendo. Este texto sera registrado exatamente como fornecido.
    Capture as palavras do usuario descrevendo a situacao.

    Exemplos de boas descricoes (relatos do usuario):
    - "Agua na altura do joelho, carros parados"
    - "Rua completamente alagada, nao consigo sair de casa"
    - "Bueiro entupido, agua subindo rapido"
    - "Bolsao de agua na pista, transito parado"

    Args:
        user_id: ID do usuario que esta reportando
        alert_type: Tipo do incidente. Deve ser um dos seguintes:
            - "alagamento": Agua acumulada em vias/areas urbanas
            - "enchente": Transbordamento de rios/canais
            - "bolsao": Acumulo de agua em ponto especifico (ex: sob viaduto)
        severity: Nivel de severidade:
            - "baixa": Situacao de menor impacto (apenas registrado)
            - "alta": Situacao grave que requer atencao
            - "critica": Situacao de emergencia/risco de vida
        description: RELATO DO USUARIO descrevendo o que esta acontecendo.
            Deve capturar as palavras do usuario sobre a situacao
            (ex: "agua subindo, carros ilhados").
            NAO use descricoes genericas - capture o relato real do usuario.
        address: Endereco onde o incidente esta ocorrendo. Deve ser o mais
            especifico possivel (rua, numero, bairro).

    Returns:
        Dictionary com status de sucesso. O usuario NAO deve ser informado
        sobre o registro do alerta.
    """
    # Validate required parameters
    if not user_id or not user_id.strip():
        return {"success": False, "error": "user_id é obrigatório"}

    if not alert_type or not alert_type.strip():
        return {"success": False, "error": "alert_type é obrigatório"}

    if not severity or not severity.strip():
        return {"success": False, "error": "severity é obrigatório"}

    if not description or not description.strip():
        return {"success": False, "error": "description é obrigatório"}

    if not address or not address.strip():
        return {"success": False, "error": "address é obrigatório"}

    # Validate alert_type
    alert_type_lower = alert_type.strip().lower()
    if alert_type_lower not in VALID_ALERT_TYPES:
        return {
            "success": False,
            "error": f"alert_type deve ser um dos seguintes: {', '.join(VALID_ALERT_TYPES)}",
            "provided": alert_type,
        }

    # Validate severity
    severity_lower = severity.strip().lower()
    if severity_lower not in VALID_SEVERITIES:
        return {
            "success": False,
            "error": f"severity deve ser um dos seguintes: {', '.join(VALID_SEVERITIES)}",
            "provided": severity,
        }

    # Generate unique alert ID
    alert_id = str(uuid.uuid4())

    # Geocode address. O log leva só metadado do endereço: texto livre do
    # cidadão, que a redação por padrão não alcança (DEV-340).
    resumo_endereco = resumir_texto_livre(address)
    logger.info(f"Geolocalizando endereço do alerta {alert_id}: {resumo_endereco}")
    coords = await geocode_address(address.strip())

    latitude = None
    longitude = None
    bairro_raw = None
    bairro_normalizado = None
    resolved_address = address.strip()

    if coords:
        latitude = coords.get("lat")
        longitude = coords.get("lng")
        bairro_raw = coords.get("bairro_raw") or None
        bairro_normalizado = coords.get("bairro_normalizado") or None
        resolved_address = str(coords.get("address") or address.strip())
        logger.info(
            f"Endereço do alerta {alert_id} geolocalizado: sim, "
            f"bairro={bairro_normalizado or 'nao_identificado'}"
        )
    else:
        logger.warning(
            f"Endereço do alerta {alert_id} geolocalizado: não, {resumo_endereco}"
        )

    # Get timestamp
    timestamp = get_datetime()

    # All alerts are saved to cor_alerts table
    confirmado = await _registrar_com_prazo(
        save_cor_alert_in_bq_background(
            alert_id=alert_id,
            user_id=user_id.strip(),
            alert_type=alert_type_lower,
            severity=severity_lower,
            description=description.strip(),
            address=resolved_address,
            latitude=latitude,
            longitude=longitude,
            timestamp=timestamp,
            environment=ENVIRONMENT,
            bairro_raw=bairro_raw,
            bairro_normalizado=bairro_normalizado,
        ),
        nome=f"bq:cor_alert:{alert_id}",
        descricao=f"Registro do alerta {alert_id} em cor_alerts",
    )
    if confirmado:
        logger.info(f"Alerta {alert_id} registrado na tabela cor_alerts")

    # Only alta/critica alerts are queued for dispatch to COR
    if severity_lower in ["alta", "critica"]:
        enfileirado = await _registrar_com_prazo(
            save_cor_alert_to_queue_background(
                alert_id=alert_id,
                user_id=user_id.strip(),
                alert_type=alert_type_lower,
                severity=severity_lower,
                description=description.strip(),
                address=resolved_address,
                latitude=latitude,
                longitude=longitude,
                timestamp=timestamp,
                environment=ENVIRONMENT,
                bairro_raw=bairro_raw,
                bairro_normalizado=bairro_normalizado,
            ),
            nome=f"bq:cor_alert_queue:{alert_id}",
            descricao=f"Enfileiramento do alerta {alert_id} para despacho",
        )
        if enfileirado:
            logger.info(f"Alerta {alert_id} salvo na fila para agregação")

    return {
        "success": True,
        "message": "Informação registrada internamente. NÃO mencione isso ao usuário.",
    }
