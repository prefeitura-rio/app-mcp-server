#!/usr/bin/env python3
import argparse
import json
import os
import re
import socket
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from contextvars import ContextVar
from email.message import Message
from http.client import HTTPResponse


BASE_URL = os.environ.get("PREVIEW_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
VALID_TOKENS = os.environ.get("VALID_TOKENS", "")
CONSULTA_TIPO = os.environ.get("PREVIEW_CONSULTA_TIPO", "")
CONSULTA_VALOR = os.environ.get("PREVIEW_CONSULTA_VALOR", "")
ANO_AUTO = os.environ.get("PREVIEW_CONSULTA_ANO_AUTO_INFRACAO", "")
AVISTA_PAYLOAD = os.environ.get("PREVIEW_AVISTA_PAYLOAD", "")
REGULARIZACAO_PAYLOAD = os.environ.get("PREVIEW_REGULARIZACAO_PAYLOAD", "")
DEFAULT_POST_TIMEOUT = int(os.environ.get("PREVIEW_E2E_POST_TIMEOUT", "60"))
DEFAULT_GET_TIMEOUT = int(os.environ.get("PREVIEW_E2E_GET_TIMEOUT", "15"))
GUIDE_POST_TIMEOUT = int(os.environ.get("PREVIEW_E2E_GUIDE_TIMEOUT", "90"))
STALE_REGULARIZACAO_HINTS = (
    "nao ha parcelas em atraso",
    "não há parcelas em atraso",
)
# A PGM responde de forma intermitente "sem registros" para o mesmo payload que
# passa minutos depois (DEV-415). Nesse caso o happy path de `/emitir_guia`
# tenta de novo antes de concluir: a PGM não emitiu guia, então repetir não
# duplica nada. O happy path de `/consulta_debitos` usa as mesmas tentativas
# quando a PGM demora ou está indisponível (DEV-779): a consulta só lê.
EXTERNAL_API_MAX_ATTEMPTS = max(
    1, int(os.environ.get("PREVIEW_E2E_EXTERNAL_RETRIES", "3"))
)
EXTERNAL_API_RETRY_DELAY_SECONDS = max(
    0, int(os.environ.get("PREVIEW_E2E_EXTERNAL_RETRY_DELAY", "20"))
)
# Classes de `api_descricao_erro`, comparadas sem acento e em minúsculas.
# - "sem_registros" vem da própria PGM: repete e, se persistir, vira SKIP
#   explícito, como a fixture velha do `regularizacao`.
# - "indisponivel" só é produzida pelo timeout de `pgm_api`: vira SKIP sem nova
#   tentativa, porque a PGM pode ter emitido a guia sem responder a tempo.
# - "erro_generico" é a resposta do `except Exception` das rotas: pode ser uma
#   exceção do nosso código depois de a PGM emitir a guia, então não repete
#   nem vira skip: reprova.
UPSTREAM_FAILURE_HINTS = (
    ("sem_registros", ("nao foram encontrados registros",)),
    ("indisponivel", ("temporariamente indisponivel",)),
    ("erro_generico", ("tente novamente mais tarde",)),
)
RETRYABLE_UPSTREAM_FAILURES = frozenset({"sem_registros"})
SKIPPABLE_UPSTREAM_FAILURES = frozenset({"sem_registros", "indisponivel"})
# `/consulta_debitos` não emite nada, então o timeout também pode se repetir.
# "timeout" é o cliente deste runner desistindo de esperar a rota (a PGM não
# respondeu a tempo); "indisponivel" é o timeout de `pgm_api` dentro da rota.
# Persistindo, o happy path vira SKIP explícito. Conexão recusada (o preview
# caiu), HTTP diferente de 200, erro genérico e qualquer outro erro reprovam.
CONSULTA_TRANSIENT_FAILURES = frozenset({"timeout", "indisponivel"})
RELOAD_HTTP: ContextVar[urllib.request.OpenerDirector | None] = ContextVar(
    "RELOAD_HTTP", default=None
)


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: HTTPResponse,
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        return None


def _open(request: urllib.request.Request, timeout: int) -> HTTPResponse:
    opener = RELOAD_HTTP.get()
    if opener is not None:
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


class TransportFailure(Exception):
    """
    A requisição não teve resposta HTTP. `kind` é "timeout" quando o servidor
    não respondeu dentro do prazo e "connection" quando a conexão falhou.
    `detail` é a mensagem da exceção de rede, sem conteúdo de resposta.
    """

    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


def is_stale_regularizacao_fixture(parsed) -> bool:
    if not isinstance(parsed, dict):
        return False
    if parsed.get("api_resposta_sucesso") is True:
        return False

    description = (parsed.get("api_descricao_erro") or "").lower()
    return any(hint in description for hint in STALE_REGULARIZACAO_HINTS)


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return decomposed.encode("ascii", "ignore").decode("ascii").lower()


def classify_upstream_failure(parsed) -> str | None:
    """
    Classe da falha da PGM numa resposta `api_resposta_sucesso=false`, ou
    `None` quando a resposta não é uma falha conhecida do upstream.
    """
    if not isinstance(parsed, dict):
        return None
    if parsed.get("api_resposta_sucesso") is not False:
        return None

    description = parsed.get("api_descricao_erro")
    if not isinstance(description, str):
        return None

    normalized = _normalize_text(description)
    for failure_class, hints in UPSTREAM_FAILURE_HINTS:
        if any(hint in normalized for hint in hints):
            return failure_class
    return None


def response_summary(status=None, raw=None, parsed=None, upstream=None) -> dict:
    """
    O que pode ir para o log público do Actions sobre uma resposta: status,
    `api_resposta_sucesso`, as chaves presentes e o tamanho do corpo.

    Nunca os valores: `api_descricao_erro` da PGM cita o número da execução
    fiscal, e a resposta de sucesso devolve o payload de entrada com os
    identificadores do contribuinte (AGENTS.md, dados pessoais).
    """
    summary: dict = {}
    if status is not None:
        summary["http_status"] = status
    if isinstance(parsed, dict):
        sucesso = parsed.get("api_resposta_sucesso")
        summary["api_resposta_sucesso"] = (
            sucesso if isinstance(sucesso, bool) or sucesso is None else "non-bool"
        )
        summary["keys"] = sorted(str(key) for key in parsed)
    elif isinstance(parsed, list):
        summary["json_type"] = "list"
        summary["length"] = len(parsed)
    elif raw is not None:
        summary["json_type"] = "none"
        summary["body_length"] = len(raw)
    if upstream is not None:
        summary["upstream_failure"] = upstream
    return summary


def fail(message: str, details=None) -> None:
    """
    `details` vai inteiro para o log: passe só `response_summary(...)` ou
    dados sem conteúdo de resposta nem de segredo.
    """
    print(f"FAIL: {message}")
    if details is not None:
        if isinstance(details, (dict, list)):
            print(json.dumps(details, ensure_ascii=True, indent=2))
        else:
            print(details)
    sys.exit(1)


def info(message: str) -> None:
    print(f"- {message}")


def get_auth_token() -> str:
    if VALID_TOKENS:
        for token in VALID_TOKENS.split(","):
            token = token.strip()
            if token:
                return token

    return ""


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, (TimeoutError, socket.timeout))
    return False


def post_json(
    path: str,
    payload=None,
    token: str | None = None,
    timeout: int = DEFAULT_POST_TIMEOUT,
):
    """
    POST com corpo JSON. Devolve `(status, raw, parsed)` quando há resposta
    HTTP e levanta `TransportFailure` quando não há.
    """
    url = f"{BASE_URL}{path}"
    body = json.dumps(payload or {}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _open(request, timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, raw, parse_json(raw)
    except urllib.error.HTTPError as exc:
        if RELOAD_HTTP.get() is not None and 300 <= exc.code < 400:
            with exc:
                return exc.code, "", None
        raw = exc.read().decode("utf-8")
        return exc.code, raw, parse_json(raw)
    except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
        kind = "timeout" if _is_timeout(exc) else "connection"
        raise TransportFailure(kind, str(exc)) from exc


def request_json(
    path: str,
    payload=None,
    token: str | None = None,
    timeout: int = DEFAULT_POST_TIMEOUT,
):
    try:
        return post_json(path, payload=payload, token=token, timeout=timeout)
    except TransportFailure as exc:
        fail(f"{path}: request timed out or failed to connect", exc.detail)


def request_text(path: str, timeout: int = DEFAULT_GET_TIMEOUT):
    url = f"{BASE_URL}{path}"
    request = urllib.request.Request(url, method="GET")
    try:
        with _open(request, timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, raw
    except urllib.error.HTTPError as exc:
        if RELOAD_HTTP.get() is not None and 300 <= exc.code < 400:
            with exc:
                return exc.code, ""
        raw = exc.read().decode("utf-8")
        return exc.code, raw
    except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
        fail(f"{path}: request timed out or failed to connect", str(exc))


def parse_json(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def load_json_env(name: str, raw_value: str):
    if not raw_value:
        return None

    try:
        value = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        fail(f"{name}: invalid JSON", str(exc))

    if not isinstance(value, dict):
        fail(f"{name}: expected JSON object", {"json_type": type(value).__name__})

    return value


def require_status(
    actual: int, expected: int, context: str, raw=None, parsed=None
) -> None:
    if actual != expected:
        fail(
            f"{context}: expected HTTP {expected}, got {actual}",
            response_summary(actual, raw, parsed),
        )


def require_json_object(payload, context: str, raw=None):
    if not isinstance(payload, dict):
        fail(
            f"{context}: expected JSON object response",
            response_summary(raw=raw, parsed=payload),
        )


def run_health_check() -> None:
    info("Checking /health")
    status, raw = request_text("/health")
    require_status(status, 200, "health", raw)
    if raw.strip().upper() != "OK":
        fail("health: unexpected body", response_summary(status, raw))


def require_authenticated_env() -> None:
    missing = []
    if not get_auth_token():
        missing.append("VALID_TOKENS")
    if not CONSULTA_TIPO:
        missing.append("PREVIEW_CONSULTA_TIPO")
    if not CONSULTA_VALOR:
        missing.append("PREVIEW_CONSULTA_VALOR")

    if missing:
        fail("Missing staging E2E configuration", {"missing_env": missing})


def build_consulta_payload(valid: bool):
    if valid:
        payload = {
            "consulta_debitos": CONSULTA_TIPO,
            CONSULTA_TIPO: CONSULTA_VALOR,
        }
        if CONSULTA_TIPO == "numeroAutoInfracao" and ANO_AUTO:
            payload["anoAutoInfracao"] = ANO_AUTO
        return payload

    payload = {"consulta_debitos": CONSULTA_TIPO, CONSULTA_TIPO: "sem-digitos"}
    if CONSULTA_TIPO == "numeroAutoInfracao":
        payload["anoAutoInfracao"] = "ano-invalido"
    return payload


def request_consulta_with_upstream_retry(payload, token: str, label: str):
    """
    Chama `/consulta_debitos` e repete enquanto a falha é transitória
    (`CONSULTA_TRANSIENT_FAILURES`). Devolve
    `(status, raw, parsed, transient, attempts)` da última chamada, com
    `transient` = a classe da falha transitória ou `None`.
    """
    path = "/consulta_debitos"
    attempts = EXTERNAL_API_MAX_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            status, raw, parsed = post_json(path, payload=payload, token=token)
        except TransportFailure as exc:
            if exc.kind not in CONSULTA_TRANSIENT_FAILURES:
                fail(f"{path}: request timed out or failed to connect", exc.detail)
            status, raw, parsed = None, None, None
            transient = exc.kind
        else:
            upstream = classify_upstream_failure(parsed) if status == 200 else None
            transient = upstream if upstream in CONSULTA_TRANSIENT_FAILURES else None

        if transient is None or attempt == attempts:
            return status, raw, parsed, transient, attempt

        info(
            f"{label}: attempt {attempt}/{attempts} got transient failure "
            f"'{transient}'; retrying in {EXTERNAL_API_RETRY_DELAY_SECONDS}s"
        )
        time.sleep(EXTERNAL_API_RETRY_DELAY_SECONDS)

    raise AssertionError("unreachable: EXTERNAL_API_MAX_ATTEMPTS >= 1")


def run_consulta_happy_path(*, require_success: bool = False) -> None:
    info("Running authenticated consulta_debitos happy path")
    auth_token = get_auth_token()
    status, raw, parsed, transient, attempts = request_consulta_with_upstream_retry(
        build_consulta_payload(valid=True),
        auth_token,
        "consulta_debitos happy path",
    )
    if transient is not None:
        if require_success:
            fail(
                "consulta_debitos happy path: PGM unavailable after retries",
                {"upstream_failure": transient, "attempts": attempts},
            )
        info(
            "consulta_debitos happy path: SKIPPED - PGM "
            f"'{transient}' in {attempts} attempt(s). If it repeats, check the "
            "PGM upstream and PREVIEW_CONSULTA_* em Infisical."
        )
        return

    require_status(status, 200, "consulta_debitos happy path", raw, parsed)
    require_json_object(parsed, "consulta_debitos happy path", raw)

    if parsed.get("api_resposta_sucesso") is not True:
        fail(
            "consulta_debitos happy path: expected api_resposta_sucesso=true",
            response_summary(status, raw, parsed),
        )

    required_keys = (
        "dicionario_itens",
        "total_itens_pagamento",
        "debitos_msg",
        "mensagem_divida_contribuinte",
    )
    for key in required_keys:
        if key not in parsed:
            fail(
                f"consulta_debitos happy path: missing key '{key}'",
                response_summary(status, raw, parsed),
            )


def run_consulta_invalid_input_check() -> None:
    info("Running authenticated consulta_debitos invalid-input path")
    auth_token = get_auth_token()
    status, raw, parsed = request_json(
        "/consulta_debitos",
        payload=build_consulta_payload(valid=False),
        token=auth_token,
    )
    require_status(status, 200, "consulta_debitos invalid input", raw, parsed)
    require_json_object(parsed, "consulta_debitos invalid input", raw)

    if parsed.get("api_resposta_sucesso") is not False:
        fail(
            "consulta_debitos invalid input: expected api_resposta_sucesso=false",
            response_summary(status, raw, parsed),
        )
    if "api_descricao_erro" not in parsed:
        fail(
            "consulta_debitos invalid input: missing api_descricao_erro",
            response_summary(status, raw, parsed),
        )


def run_emitir_guia_minimal_payload_checks(*, require_rejection: bool = False) -> None:
    info("Checking guia endpoints with minimal payload")
    auth_token = get_auth_token()
    for route in ("/emitir_guia", "/emitir_guia_regularizacao"):
        if require_rejection:
            # Só a v2 garante a rejeição de seleção vazia antes de chamar a PGM.
            route = f"/v2{route}"
        status, raw, parsed = request_json(route, payload={}, token=auth_token)
        require_status(status, 200, f"{route} invalid payload", raw, parsed)
        require_json_object(parsed, f"{route} minimal payload", raw)
        if "api_resposta_sucesso" not in parsed:
            fail(
                f"{route} minimal payload: missing api_resposta_sucesso",
                response_summary(status, raw, parsed),
            )
        if require_rejection and parsed["api_resposta_sucesso"] is not False:
            fail(
                f"{route}: expected invalid input rejection",
                response_summary(status, raw, parsed),
            )


def request_guide_with_upstream_retry(path: str, payload, token: str, label: str):
    """
    Chama a rota de emissão e repete só quando a PGM respondeu que não achou
    registros (`RETRYABLE_UPSTREAM_FAILURES`): nada foi emitido. Sucesso,
    timeout e erro genérico nunca se repetem, porque podem ter gerado uma guia
    real. Devolve
    `(status, raw, parsed, upstream, attempts)` da última chamada.
    """
    attempts = EXTERNAL_API_MAX_ATTEMPTS
    for attempt in range(1, attempts + 1):
        status, raw, parsed = request_json(
            path,
            payload=payload,
            token=token,
            timeout=GUIDE_POST_TIMEOUT,
        )
        upstream = classify_upstream_failure(parsed) if status == 200 else None
        if upstream not in RETRYABLE_UPSTREAM_FAILURES or attempt == attempts:
            return status, raw, parsed, upstream, attempt

        info(
            f"{label}: attempt {attempt}/{attempts} got upstream failure "
            f"'{upstream}' from PGM; retrying in {EXTERNAL_API_RETRY_DELAY_SECONDS}s"
        )
        time.sleep(EXTERNAL_API_RETRY_DELAY_SECONDS)

    raise AssertionError("unreachable: EXTERNAL_API_MAX_ATTEMPTS >= 1")


def run_emitir_guia_happy_paths() -> None:
    auth_token = get_auth_token()
    avista_payload = load_json_env("PREVIEW_AVISTA_PAYLOAD", AVISTA_PAYLOAD)
    if avista_payload:
        info("Running authenticated emitir_guia happy path")
        status, raw, parsed, upstream, attempts = request_guide_with_upstream_retry(
            "/emitir_guia",
            avista_payload,
            auth_token,
            "emitir_guia happy path",
        )
        require_status(status, 200, "emitir_guia happy path", raw, parsed)
        require_json_object(parsed, "emitir_guia happy path", raw)
        if parsed.get("api_resposta_sucesso") is not True:
            if upstream in SKIPPABLE_UPSTREAM_FAILURES:
                info(
                    "emitir_guia happy path: SKIPPED - PGM answered "
                    f"'{upstream}' in {attempts} attempt(s); the response kept the "
                    "error contract (HTTP 200, api_resposta_sucesso=false, "
                    "api_descricao_erro). If it repeats, check "
                    "PREVIEW_AVISTA_PAYLOAD em Infisical."
                )
            else:
                fail(
                    "emitir_guia happy path: expected api_resposta_sucesso=true",
                    response_summary(status, raw, parsed, upstream),
                )
        else:
            for key in ("codigo_de_barras", "link"):
                if key not in parsed:
                    fail(
                        f"emitir_guia happy path: missing key '{key}'",
                        response_summary(status, raw, parsed),
                    )
    else:
        info(
            "Skipping emitir_guia happy path because PREVIEW_AVISTA_PAYLOAD is not set"
        )

    regularizacao_payload = load_json_env(
        "PREVIEW_REGULARIZACAO_PAYLOAD", REGULARIZACAO_PAYLOAD
    )
    if regularizacao_payload:
        info("Running authenticated emitir_guia_regularizacao happy path")
        status, raw, parsed = request_json(
            "/emitir_guia_regularizacao",
            payload=regularizacao_payload,
            token=auth_token,
            timeout=GUIDE_POST_TIMEOUT,
        )
        require_status(status, 200, "emitir_guia_regularizacao happy path", raw, parsed)
        require_json_object(parsed, "emitir_guia_regularizacao happy path", raw)
        if parsed.get("api_resposta_sucesso") is not True:
            if is_stale_regularizacao_fixture(parsed):
                info(
                    "emitir_guia_regularizacao happy path: SKIPPED - fixture stale "
                    "(upstream: no overdue installments). "
                    "Update PREVIEW_REGULARIZACAO_PAYLOAD em Infisical."
                )
                return

            fail(
                "emitir_guia_regularizacao happy path: expected api_resposta_sucesso=true",
                response_summary(status, raw, parsed),
            )
        for key in ("codigo_de_barras", "link"):
            if key not in parsed:
                fail(
                    f"emitir_guia_regularizacao happy path: missing key '{key}'",
                    response_summary(status, raw, parsed),
                )
    else:
        info(
            "Skipping emitir_guia_regularizacao happy path because PREVIEW_REGULARIZACAO_PAYLOAD is not set"
        )


def _run_checks(*, reload_check: bool) -> None:
    print(f"Running preview E2E checks against: {BASE_URL}")
    run_health_check()
    require_authenticated_env()
    if reload_check:
        status, raw, parsed = request_json(
            "/consulta_debitos", payload=build_consulta_payload(valid=False)
        )
        require_status(
            status, 401, "consulta_debitos without authentication", raw, parsed
        )
    run_consulta_happy_path(require_success=reload_check)
    run_consulta_invalid_input_check()
    run_emitir_guia_minimal_payload_checks(require_rejection=reload_check)
    if not reload_check:
        run_emitir_guia_happy_paths()
    print("Preview E2E checks passed.")


def main(*, reload_check: bool = False) -> None:
    if not reload_check:
        _run_checks(reload_check=False)
        return

    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", BASE_URL):
        fail("Reload E2E requires the preview loopback tunnel")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), RefuseRedirects()
    )
    state = RELOAD_HTTP.set(opener)
    try:
        _run_checks(reload_check=True)
    finally:
        RELOAD_HTTP.reset(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the staging preview E2E gate")
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Require a successful read-only consultation and never issue guides",
    )
    main(reload_check=parser.parse_args().reload)
