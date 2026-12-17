"""Veredito do último ciclo de busca do line-up, para quem observa de fora.

Existe por causa de um ponto cego concreto: em 01/09/2026 o site mudou de
estrutura, a tool ficou fora do ar e **nada** acusou — a suíte de testes roda
sobre fixtures salvas e ficou verde, o `/health/detail` não tinha check de
line-up, e o SigNoz não viu erro nenhum porque `get_rock_in_rio_lineup`
captura a exceção e devolve um dicionário (um `return` normal, para o
middleware de tracing, é sucesso). Quem achou a quebra foi uma pessoa olhando
a URL na mão.

Este módulo é o registro que faltava. Ele não sonda nada: quem escreve é o
laço de atualização que já existe em `cache.py`, e quem lê é o health check em
`src/health/checks.py`.

Mora num módulo próprio, e não dentro de `cache.py`, justamente por causa do
leitor: importar `cache.py` arrastaria o scraper e o `InterceptedHTTPClient`
para dentro do módulo de health, contra o isolamento que `src/health/checks.py`
documenta manter no próprio docstring.

Onde o estado mora (CHATR-498, 147c)
------------------------------------
Nada aqui é variável de módulo. O veredito, o cache de processo do line-up, a
configuração já resolvida e a trava da carga fria formam um `RockInRioState`,
pendurado no `AppContext` (`AppContext.get_rock_in_rio()`, decisão D1 de
`docs/decisions/CHATR-146-estado-global.md`). As funções públicas abaixo
resolvem o contexto **a cada chamada** (mesmo critério de D4/D5): `create_app()`
roda no import, antes de o lifespan trocar o holder, e um contexto capturado ali
deixaria o estado num objeto que o lifespan nunca usa.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from src.context import get_app_context

# Os dois modos de falha, separados porque a ação é oposta. Um alerta que não
# diz qual dos dois aconteceu não diz o que fazer.
FALHA_FORMATO = "formato"  # o HTML mudou: exige correção de código
FALHA_FONTE = "fonte"  # rede/HTTP: transitório, tende a passar sozinho


@dataclass(frozen=True)
class ResultadoDoCiclo:
    """O que aconteceu na última ida à fonte."""

    sucesso: bool
    em: float
    atracoes: int = 0
    palcos: int = 0
    falha: Optional[str] = None
    detalhe: Optional[str] = None

    @property
    def idade_s(self) -> float:
        return max(0.0, time.time() - self.em)


@dataclass
class RockInRioState:
    """Estado de processo do line-up do Rock in Rio, um por `AppContext`.

    Um contexto novo (o do lifespan, o de um teste) começa vazio: sem cache
    quente, sem veredito, sem configuração memorizada.
    """

    #: Configuração numérica já resolvida (`cache._config_float`).
    #: `getenv_or_action` cai no `.env` da raiz quando a variável não está no
    #: ambiente, e esse caminho refaz um `Path(".env").exists()` a cada chamada
    #: — que aconteceria várias vezes por requisição, porque `_dentro_do_teto`
    #: consulta o teto toda vez que roda. Os valores não mudam em runtime.
    config_cache: Dict[str, float] = field(default_factory=dict)

    #: Cache de processo do line-up. Fica na frente do Redis: é o que mantém a
    #: tool de pé quando o Redis está indisponível.
    memoria: Optional[Dict[str, Any]] = None

    #: Veredito do último ciclo de busca; `None` até um ciclo completar.
    ultimo: Optional[ResultadoDoCiclo] = None

    # Travas por event loop. `asyncio.Lock` se prende ao loop em que é usada
    # pela primeira vez, e um único objeto de processo sobreviveria entre os
    # loops distintos que a suíte de testes cria (e, com ele, o
    # `RuntimeError: ... is bound to a different event loop`). Um `dict` e não
    # um `WeakKeyDictionary`: o `Lock` guarda o loop em que disputou a vez, e
    # um valor que referencia a própria chave nunca deixaria a entrada morrer.
    # A limpeza é explícita, dos loops já fechados.
    _locks: Dict[asyncio.AbstractEventLoop, asyncio.Lock] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _locks_mutex: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    def lock_do_loop(self) -> asyncio.Lock:
        """Trava da carga fria do loop corrente, criada na primeira chamada.

        Evita sete downloads por chamada concorrente quando o cache está frio.
        Cada loop tem a sua: corrotinas do mesmo loop se serializam; loops
        diferentes não compartilham trava, porque nenhuma `asyncio.Lock`
        serializaria entre eles de qualquer forma.

        O `threading.Lock` só protege o `dict` (loops em threads distintas); a
        trava devolvida é a assíncrona.
        """
        loop = asyncio.get_running_loop()
        with self._locks_mutex:
            for antigo in [lp for lp in self._locks if lp.is_closed()]:
                del self._locks[antigo]
            lock = self._locks.get(loop)
            if lock is None:
                lock = self._locks[loop] = asyncio.Lock()
            return lock


def _estado() -> RockInRioState:
    return get_app_context().get_rock_in_rio()


def registrar_sucesso(*, atracoes: int, palcos: int) -> ResultadoDoCiclo:
    resultado = ResultadoDoCiclo(
        sucesso=True, em=time.time(), atracoes=atracoes, palcos=palcos
    )
    _estado().ultimo = resultado
    return resultado


def registrar_falha(*, falha: str, detalhe: str) -> ResultadoDoCiclo:
    resultado = ResultadoDoCiclo(
        sucesso=False, em=time.time(), falha=falha, detalhe=detalhe
    )
    _estado().ultimo = resultado
    return resultado


def ultimo_resultado() -> Optional[ResultadoDoCiclo]:
    """O último ciclo, ou `None` se nenhum completou ainda.

    `None` é diferente de falha: significa "ainda não sei", e o health check
    precisa dessa distinção para devolver `SKIPPED` em vez de `DOWN` num pod
    que acabou de subir.
    """
    return _estado().ultimo


def resetar() -> None:
    """Descarta o veredito do contexto corrente (`resetar_cache` o chama junto)."""
    _estado().ultimo = None
