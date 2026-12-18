"""CHATR-495 PR3: o envio ao interceptor não bloqueia a resposta.

Antes, `send_error_to_interceptor` esperava o POST, até 10 s, e a tool só
respondia ao cidadão depois. Agora o payload é montado no contexto da chamada e
só o POST vai para uma task em background, rastreada em
`_pending_interceptor_tasks`.

Invariantes:
- quem reporta volta antes de o POST terminar;
- o payload é montado antes de voltar, ainda no contexto da chamada;
- a falha do POST em background só vai ao log, nunca levanta;
- acima de `MAX_ENVIOS_EM_VOO` o report é descartado, com log;
- o chamador síncrono que roda o report num `asyncio.run` espera o POST (sem
  isso o `asyncio.run` o cancelaria).

O `conftest` dos testes unitários desliga o envio em background; aqui ele é
religado. Dados sintéticos.
"""

import asyncio

import httpx
import pytest
from loguru import logger

from src.utils import error_interceptor

# Capturado no import, antes do fixture autouse `block_real_error_interceptor`
# trocar o atributo do módulo por um mock.
_real_send = error_interceptor.send_error_to_interceptor


class _TransporteComPortao(httpx.AsyncBaseTransport):
    """Segura cada POST até `liberar()`, para o teste ver o que acontece antes."""

    def __init__(self, status: int = 200):
        self.status = status
        # Atraso depois do portão: um POST instantâneo termina antes de o
        # `asyncio.run` cancelar as tasks, e o teste não veria a falta da espera.
        self.atraso = 0.0
        self.recebidos: list[httpx.Request] = []
        self._portao = asyncio.Event()

    def liberar(self) -> None:
        self._portao.set()

    async def handle_async_request(self, request):
        await self._portao.wait()
        await asyncio.sleep(self.atraso)
        self.recebidos.append(request)
        return httpx.Response(self.status, json={"status": "ok"})


@pytest.fixture
def transporte(monkeypatch):
    monkeypatch.setattr(error_interceptor, "ENVIO_EM_BACKGROUND", True)
    monkeypatch.setattr(error_interceptor, "send_error_to_interceptor", _real_send)
    monkeypatch.setattr(
        error_interceptor.env, "ERROR_INTERCEPTOR_URL", "https://interceptor.test/api"
    )
    monkeypatch.setattr(error_interceptor.env, "ERROR_INTERCEPTOR_TOKEN", "t")

    transporte = _TransporteComPortao()
    cliente_real = httpx.AsyncClient

    def cliente(*args, **kwargs):
        kwargs["transport"] = transporte
        return cliente_real(*args, **kwargs)

    monkeypatch.setattr(error_interceptor.httpx, "AsyncClient", cliente)
    yield transporte
    transporte.liberar()


@pytest.fixture
def registros():
    capturados = []
    sink_id = logger.add(
        lambda m: capturados.append((m.record["level"].name, m.record["message"])),
        level="INFO",
    )
    try:
        yield capturados
    finally:
        logger.remove(sink_id)


async def _reportar(flow: str = "flow-sintetico") -> bool:
    return await error_interceptor.send_error_to_interceptor(
        customer_whatsapp_number="usuario-sintetico",
        flowname=flow,
        api_endpoint="https://api.test/x",
        input_body={"campo": "valor"},
        http_status_code=503,
        error_message="Service Unavailable",
    )


@pytest.mark.asyncio
async def test_reporte_volta_antes_do_post_terminar(transporte, registros):
    assert await asyncio.wait_for(_reportar(), timeout=1) is True

    # Voltou com o POST ainda preso no portão.
    assert transporte.recebidos == []
    assert len(error_interceptor._pending_interceptor_tasks) == 1

    transporte.liberar()
    assert await error_interceptor.aguardar_envios_pendentes(timeout=1) == 0

    [pedido] = transporte.recebidos
    assert b"flow-sintetico" in pedido.content
    assert error_interceptor._pending_interceptor_tasks == set()
    assert (
        "INFO",
        "✅ Erro reportado ao interceptor: flow-sintetico | "
        "Endpoint: https://api.test/x | Status: 503",
    ) in registros


@pytest.mark.asyncio
async def test_payload_e_montado_antes_de_voltar(transporte, monkeypatch):
    montados = []
    montar_real = error_interceptor._build_interceptor_payload

    def montar(**kwargs):
        montados.append(kwargs["flowname"])
        return montar_real(**kwargs)

    monkeypatch.setattr(error_interceptor, "_build_interceptor_payload", montar)

    await _reportar()

    # Ainda no contexto da chamada (trace, `user_id`), antes do POST.
    assert montados == ["flow-sintetico"]
    assert transporte.recebidos == []


@pytest.mark.asyncio
async def test_tool_com_interceptor_levanta_sem_esperar_o_post(transporte):
    @error_interceptor.interceptor(source={"source": "mcp", "tool": "sintetica"})
    async def tool():
        raise RuntimeError("falha sintética")

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(tool(), timeout=1)

    assert transporte.recebidos == []
    transporte.liberar()
    await error_interceptor.aguardar_envios_pendentes(timeout=1)
    assert len(transporte.recebidos) == 1


@pytest.mark.asyncio
async def test_falha_do_post_em_background_so_vai_ao_log(transporte, registros):
    transporte.status = 500
    transporte.liberar()

    assert await _reportar() is True
    await error_interceptor.aguardar_envios_pendentes(timeout=1)

    assert any(
        nivel == "WARNING" and "Falha ao reportar erro ao interceptor" in texto
        for nivel, texto in registros
    )
    assert not any("Task de report" in texto for _, texto in registros)


@pytest.mark.asyncio
async def test_acima_do_teto_o_report_e_descartado_com_log(
    transporte, registros, monkeypatch
):
    monkeypatch.setattr(error_interceptor, "MAX_ENVIOS_EM_VOO", 2)

    assert await _reportar("a") is True
    assert await _reportar("b") is True
    assert await _reportar("c") is False

    assert any(
        "Report ao interceptor descartado" in texto and "Flow: c" in texto
        for _, texto in registros
    )
    transporte.liberar()
    await error_interceptor.aguardar_envios_pendentes(timeout=1)
    assert len(transporte.recebidos) == 2


@pytest.mark.asyncio
async def test_sem_configuracao_nao_agenda_nada(transporte, monkeypatch):
    monkeypatch.setattr(error_interceptor.env, "ERROR_INTERCEPTOR_URL", "")

    assert await _reportar() is False
    assert error_interceptor._pending_interceptor_tasks == set()


@pytest.mark.asyncio
async def test_aguardar_devolve_quantos_ficaram_pendentes(transporte):
    await _reportar()

    assert await error_interceptor.aguardar_envios_pendentes(timeout=0.05) == 1

    transporte.liberar()
    assert await error_interceptor.aguardar_envios_pendentes(timeout=1) == 0


def test_chamador_sincrono_sem_loop_espera_o_post(transporte):
    """Fora de uma loop, o decorator roda o report num `asyncio.run`, que
    cancelaria o POST em background ao sair: `reportar_e_aguardar` espera."""
    transporte.liberar()
    transporte.atraso = 0.05

    @error_interceptor.interceptor(source={"source": "mcp", "tool": "sincrona"})
    def funcao_sincrona():
        raise ValueError("falha sintética")

    with pytest.raises(ValueError):
        funcao_sincrona()

    assert len(transporte.recebidos) == 1


def test_cliente_http_sync_sem_loop_espera_o_post(transporte):
    """Mesmo caminho `asyncio.run` no `InterceptedHTTPClient(sync=True)`."""
    from src.utils.http_client import DEFAULT_ERROR_STATUS_CODES, InterceptedHTTPClient

    transporte.liberar()
    transporte.atraso = 0.05
    cliente = InterceptedHTTPClient(
        source={"source": "mcp", "tool": "sincrona"},
        sync=True,
        transport=httpx.MockTransport(lambda r: httpx.Response(503, text="falha")),
    )

    with cliente as c:
        c.get_sync("https://api.test/x", error_status_codes=DEFAULT_ERROR_STATUS_CODES)

    assert len(transporte.recebidos) == 1


@pytest.mark.asyncio
async def test_post_que_passa_do_prazo_e_cortado_com_log(
    transporte, registros, monkeypatch
):
    """O `timeout` do httpx é por operação; o POST inteiro tem `PRAZO_DO_POST`."""
    monkeypatch.setattr(error_interceptor, "PRAZO_DO_POST", 0.05)

    await _reportar()
    assert await error_interceptor.aguardar_envios_pendentes(timeout=1) == 0

    assert transporte.recebidos == []
    assert (
        "WARNING",
        "⚠️ Timeout ao enviar erro para o interceptor. Continuando execução normal.",
    ) in registros


@pytest.mark.asyncio
async def test_post_cancelado_vai_ao_log(transporte, registros):
    await _reportar()
    [task] = error_interceptor._pending_interceptor_tasks

    task.cancel()
    await asyncio.wait([task])

    assert (
        "WARNING",
        "⚠️ Report ao interceptor cancelado antes de terminar o envio.",
    ) in registros
    assert error_interceptor._pending_interceptor_tasks == set()


@pytest.mark.asyncio
async def test_reportar_e_aguardar_loga_o_que_sobrou(
    transporte, registros, monkeypatch
):
    aguardar_real = error_interceptor.aguardar_envios_pendentes
    monkeypatch.setattr(
        error_interceptor,
        "aguardar_envios_pendentes",
        lambda timeout=0.05: aguardar_real(timeout=timeout),
    )

    assert await error_interceptor.reportar_e_aguardar(_reportar()) is True

    assert any(
        nivel == "WARNING" and "1 envio(s) ao interceptor ainda em andamento" in texto
        for nivel, texto in registros
    )


@pytest.mark.asyncio
async def test_aguardar_nunca_levanta(monkeypatch, registros):
    """Ex.: o set alterado por outra thread no meio da leitura."""

    class _SetQueQuebra(set):
        def __iter__(self):
            raise RuntimeError("Set changed size during iteration")

    monkeypatch.setattr(
        error_interceptor, "_pending_interceptor_tasks", _SetQueQuebra()
    )

    assert await error_interceptor.aguardar_envios_pendentes(timeout=1) == 0
    assert any("Falha ao aguardar" in texto for _, texto in registros)


@pytest.mark.asyncio
async def test_encerramento_espera_os_envios_em_andamento(transporte, registros):
    await _reportar()
    asyncio.get_running_loop().call_later(0.05, transporte.liberar)

    assert await error_interceptor.aguardar_no_encerramento(prazo=1) == 0

    assert len(transporte.recebidos) == 1
    assert any("Encerramento: aguardando 1 envio(s)" in t for _, t in registros)


@pytest.mark.asyncio
async def test_encerramento_loga_o_que_nao_terminou(transporte, registros):
    await _reportar()

    assert await error_interceptor.aguardar_no_encerramento(prazo=0.05) == 1
    assert any(
        nivel == "WARNING" and "1 envio(s) ao interceptor não terminaram" in texto
        for nivel, texto in registros
    )


@pytest.mark.asyncio
async def test_encerramento_sem_envios_nao_loga(registros):
    assert await error_interceptor.aguardar_no_encerramento(prazo=1) == 0
    assert not any("Encerramento" in texto for _, texto in registros)


@pytest.mark.asyncio
async def test_middleware_espera_os_envios_antes_do_lifespan_shutdown(monkeypatch):
    from src.middleware import encerramento

    eventos: list[str] = []

    async def aguardar():
        eventos.append("aguardou")
        return 0

    monkeypatch.setattr(encerramento, "aguardar_no_encerramento", aguardar)

    async def app(scope, receive, send):
        while True:
            message = await receive()
            eventos.append(message["type"])
            if message["type"] == "lifespan.shutdown":
                return

    mensagens = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive():
        return next(mensagens)

    async def send(message):
        pass

    middleware = encerramento.AguardarReportsNoEncerramento(app)
    await middleware({"type": "lifespan"}, receive, send)

    assert eventos == ["lifespan.startup", "aguardou", "lifespan.shutdown"]


@pytest.mark.asyncio
async def test_middleware_repassa_requisicao_http_sem_esperar(monkeypatch):
    from src.middleware import encerramento

    async def aguardar():
        raise AssertionError("não deveria esperar numa requisição")

    monkeypatch.setattr(encerramento, "aguardar_no_encerramento", aguardar)
    chamadas = []

    async def app(scope, receive, send):
        chamadas.append(scope["type"])

    middleware = encerramento.AguardarReportsNoEncerramento(app)
    await middleware({"type": "http"}, None, None)

    assert chamadas == ["http"]
