"""El despliegue que cambia su propio Compose — HIG-330.

En Yggdrasil, una tarea de un solo uso pone en disco el commit nuevo DURANTE el
`up -d`, Compose incluido. Ese `up -d` ya habia leido el Compose viejo, asi que
un servicio nuevo no aparecia hasta el despliegue siguiente.

Pruebas de aceptacion, escritas antes que el codigo. Solo se sustituye
`Deployer._run`, el unico punto por el que pasan los comandos: detras hay un
`Mundo` que lee el Compose del disco como lo haria Docker, y cuya tarea de un
solo uso lo reescribe a mitad del `up`. Lo demas es real: el healthcheck y los
avisos van por HTTP, y el historico, por disco.

Las seis reglas, con la numeracion que usan las pruebas:

1. Si la configuracion no cambia, todo sigue igual que antes.
2. Si cambia, se aplica una segunda vez, y nunca una tercera.
3. Si la segunda pasada no puede descargar, sigue lo que funciona y se repite.
4. Si la segunda pasada arranca mal, se vuelve a la version anterior.
5. La vuelta atras tambien termina con el Compose de la version anterior.
6. La configuracion lleva secretos y no sale por ningun sitio.
"""

from __future__ import annotations

import asyncio
import json
import ssl
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import AppConfig, Settings
from app.deployer import ESPERAS_PULL, MAX_DESCARGAS, CommandError, Deployer, DeployResult
from app.notify import Notificador
from app.queue import DeployQueue
from app.reconcile import DESPLEGAR, OMITIR, Reconciliador
from app.security import compute_signature

SHA_VIEJO, TAG_VIEJO = "1111111aaa", "sha-1111111"
SHA_NUEVO, TAG_NUEVO = "2222222bbb", "sha-2222222"
SHA_TERCERO, TAG_TERCERO = "3333333ccc", "sha-3333333"

# Va en TODAS las lineas de lo que devuelve `config`: cualquier fragmento que se
# escape, sea la cabeza, la cola o un diff, lo arrastra consigo.
CANARIO = "CANARIO-s3cr3t0-7f3a9c"

VIEJO = """\
services:
  api:
    image: ghcr.io/higerotech/mi-api:${IMAGE_TAG}
    ports: ["8080:80"]
"""
CON_SERVICIO = VIEJO + """\
  sigrun:
    image: ghcr.io/higerotech/sigrun:${IMAGE_TAG}
"""
CON_PUERTO = VIEJO.replace("8080", "9090")
CON_COMENTARIO = "# solo cambia este comentario\n" + VIEJO
INVALIDO = "services: esto no es un mapa\n"

BARRA = chr(92)
TIMEOUT = -1  # el codigo con el que `_run` marca un comando que agoto su limite


# ---------------------------------------------------------------- el doble


class Mundo:
    """Docker visto desde `_run`: lee el Compose del disco y lo que corre cambia.

    `escribe` es la tarea de un solo uso: por cada tag, el Compose que deja en
    disco durante su `up`. Como el de verdad, ese `up` ya habia leido el fichero.
    """

    def __init__(self, raiz: Path) -> None:
        self.compose = raiz / "docker-compose.yml"
        self.entorno = raiz / ".env"
        self.compose.write_text(VIEJO, encoding="utf-8")
        self.escribe: dict[str, object] = {}
        self.escribe_env: dict[str, str] = {}
        # Lo que hay en marcha: (tag, Compose con el que se arranco).
        self.corre: tuple[str, str] | None = None
        self.operaciones: list[tuple[str, str]] = []
        self.configs: list[list[str]] = []
        self.salidas_config: list[str] = []
        # Variables sin definir: cada lectura avisa de ellas (ver `_avisos`).
        self.sin_definir: list[str] = []
        self.fallo = lambda op, tag, compose: None
        self.sano = lambda tag, compose: True

    def olvidar(self) -> None:
        self.operaciones.clear()
        self.configs.clear()
        self.salidas_config.clear()

    def ups(self, tag: str) -> int:
        return self.operaciones.count(("up", tag))

    def ordenes(self, tag: str | None = None) -> list[str]:
        """Los comandos que tocan algo, y el healthcheck, en su orden.

        Un healthcheck pregunta muchas veces: cuenta como una sola orden.
        """
        limpio: list[tuple[str, str]] = []
        for paso in self.operaciones:
            if paso[0] != "salud" or not limpio or limpio[-1][0] != "salud":
                limpio.append(paso)
        return [op for op, suyo in limpio if tag is None or suyo == tag]

    def _leer(self) -> str:
        return self.compose.read_text(encoding="utf-8")

    def _avisos(self) -> list[str]:
        """Lo que Compose escribe en stderr, que `_run` junta con la salida.

        Copiado de Docker Compose 5.8.1 y 2.33.0. Entre dos lecturas de la misma
        configuracion cambia la hora, y tambien el ORDEN de los avisos.
        """
        lectura = len(self.configs)
        hora = datetime(2026, 12, 27, 15, 13, 21, tzinfo=timezone.utc) + timedelta(seconds=lectura)
        giro = lectura % len(self.sin_definir) if self.sin_definir else 0
        return [
            f'time="{hora:%Y-%m-%dT%H:%M:%SZ}" level=warning msg="The '
            f'{BARRA}"{nombre}{BARRA}" variable is not set. Defaulting to a blank string."'
            for nombre in self.sin_definir[giro:] + self.sin_definir[:giro]
        ]

    def _config(self, args: list[str], tag: str) -> str:
        """Como `docker compose config`: sin comentarios y con todo resuelto."""
        texto = self._leer()
        lineas = [x for x in texto.splitlines() if x.strip() and not x.startswith("#")]
        if "-q" in args or "--quiet" in args:
            return ""
        if "--services" in args:
            return "\n".join(x.strip(" :") for x in lineas if x.startswith("  ") and x[2] != " ")
        if "--no-interpolate" not in args:
            lineas = [x.replace("${IMAGE_TAG}", tag) for x in lineas]
            if self.entorno.exists():
                lineas += self.entorno.read_text(encoding="utf-8").splitlines()
        salida = "\n".join(self._avisos() + [f"{x}  {CANARIO}" for x in lineas])
        self.salidas_config.append(salida)
        return salida

    async def ejecutar(self, app: AppConfig, args: list[str], tag: str) -> str:
        await asyncio.sleep(0)
        op = next((a for a in args if a in ("pull", "up", "config")), " ".join(args))
        compose = self._leer()
        if op == "config":
            self.configs.append(list(args))
        error = self.fallo(op, tag, compose)
        if op != "config":
            self.operaciones.append((op, tag))
        if error is not None:
            if op == "config":
                self.salidas_config.append(getattr(error, "output", ""))
            raise error
        if op == "config":
            return self._config(args, tag)
        if op == "up":
            self.corre = (tag, compose)
            nuevo = self.escribe.get(tag)
            if nuevo is not None:
                texto = nuevo() if callable(nuevo) else nuevo
                self.compose.write_text(texto, encoding="utf-8")
            if tag in self.escribe_env:
                self.entorno.write_text(self.escribe_env[tag], encoding="utf-8")
        return "ok"


def config_roto(detalle: str = "yaml invalido", codigo: int = 15) -> CommandError:
    """Un `config` que falla repite en su salida la linea que no entiende."""
    return CommandError(
        "docker compose config", codigo, f"{detalle}\n{CANARIO}\nfin {CANARIO}"
    )


def no_descarga(codigo: int = 1) -> CommandError:
    return CommandError("docker compose pull", codigo, "failed to fetch anonymous token")


def no_arranca() -> CommandError:
    return CommandError("docker compose up", 1, "el contenedor no arranca")


def siempre_distinto():
    """Una tarea que cada vez deja un Compose distinto del anterior."""
    vueltas = iter(range(1000))
    return lambda: VIEJO + f"  extra{next(vueltas)}:\n    image: x\n"


class DeployerSimulado(Deployer):
    def __init__(self, settings: Settings, mundo: Mundo) -> None:
        super().__init__(settings)
        self.mundo = mundo
        self.esperas: list[float] = []
        self.resultados: list[DeployResult] = []

    async def _run(self, app, args, tag):
        return await self.mundo.ejecutar(app, args, tag)

    async def _esperar(self, segundos):
        self.esperas.append(segundos)

    async def deploy(self, app, sha):
        resultado = await super().deploy(app, sha)
        self.resultados.append(resultado)
        return resultado


# ------------------------------------------------------------------ el banco


@pytest.fixture(scope="session")
def contexto_tls() -> ssl.SSLContext:
    return ssl.create_default_context()


@pytest.fixture(autouse=True)
def tls_compartido(monkeypatch, contexto_tls):
    """httpx carga los certificados en cada cliente: 0,2 s en Windows, y aqui
    todo va por HTTP sin cifrar. Compartirlos deja el fichero en segundos."""
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: contexto_tls)


@pytest.fixture
def mundo(tmp_path: Path) -> Mundo:
    raiz = tmp_path / "app"
    raiz.mkdir()
    return Mundo(raiz)


@pytest.fixture
def servidor(mundo: Mundo):
    """El healthcheck de la app (GET) y el canal de avisos (POST), por HTTP real."""

    class Manejador(BaseHTTPRequestHandler):
        def do_GET(self):
            corre = mundo.corre
            sano = corre is not None and mundo.sano(*corre)
            mundo.operaciones.append(("salud", corre[0] if corre else ""))
            self._responder(200 if sano else 503)

        def do_POST(self):
            cuerpo = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            servidor.avisos.append(json.loads(cuerpo))
            self._responder(204)

        def _responder(self, codigo):
            self.send_response(codigo)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
    servidor.avisos = []
    servidor.url = f"http://127.0.0.1:{servidor.server_port}"
    hilo = threading.Thread(target=servidor.serve_forever, args=(0.01,), daemon=True)
    hilo.start()
    yield servidor
    servidor.shutdown()
    servidor.server_close()


class Banco:
    """El receptor entero menos el webhook: cola, deployer, historico y avisos."""

    def __init__(self, tmp_path: Path, mundo: Mundo, servidor, caplog) -> None:
        self.tmp_path, self.mundo, self.servidor, self.caplog = tmp_path, mundo, servidor, caplog
        self.settings = Settings(
            webhook_secret="x" * 40,
            apps_file=tmp_path / "apps.yml",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "logs",
            reconcile_interval=300,
        )
        self.app = AppConfig(
            name="mi-api",
            repo="higerotech/mi-api",
            project_dir=mundo.compose.parent,
            image="ghcr.io/higerotech/mi-api",
            workflow="build",
            health_url=f"{servidor.url}/salud",
            health_timeout=10,
            health_interval=0.01,
        )
        self.montar()

    def montar(self, **ajustes) -> None:
        self.settings = replace(self.settings, **ajustes)
        self.deployer = DeployerSimulado(self.settings, self.mundo)
        self.cola = DeployQueue(self.deployer, 50, Notificador(f"{self.servidor.url}/aviso"))

    @property
    def avisos(self) -> list[dict]:
        return self.servidor.avisos

    @property
    def estado(self) -> dict:
        return self.deployer.read_state(self.app)

    @property
    def fichero_estado(self) -> Path:
        return self.settings.state_dir / f"{self.app.name}.json"

    @property
    def historico(self) -> list[dict]:
        ruta = self.settings.log_dir / f"{self.app.name}.jsonl"
        return [json.loads(x) for x in ruta.read_text(encoding="utf-8").splitlines()]

    def cerrado(self, sha: str) -> bool:
        """El reconciliador ya no tocara este commit."""
        return sha in self.deployer.attempted_shas(self.app)

    async def vaciar_cola(self) -> None:
        limite = time.monotonic() + 30
        while self.cola.snapshot()["running"] or self.cola.snapshot()["pending"]:
            assert time.monotonic() < limite, "la cola no termina"
            await asyncio.sleep(0.002)

    async def desplegar(self, sha: str, app: AppConfig | None = None) -> DeployResult:
        antes = len(self.deployer.resultados)
        self.cola.submit(app or self.app, sha, "d-1")
        await self.vaciar_cola()
        assert len(self.deployer.resultados) == antes + 1, "el despliegue revento"
        self.sin_secretos()
        return self.deployer.resultados[-1]

    async def version_anterior(self) -> None:
        """Deja en marcha la version vieja, con su Compose y dada por buena."""
        self.mundo.escribe[TAG_VIEJO] = VIEJO
        assert (await self.desplegar(SHA_VIEJO)).ok
        assert self.mundo.corre == (TAG_VIEJO, VIEJO)
        # El estado se fecha por segundos: sin esto coincidiria con el fallo que
        # viene despues y el reconciliador lo tomaria por una alineacion a mano.
        datos = self.estado | {"updated_at": "2026-01-01T00:00:00+00:00"}
        self.fichero_estado.write_text(json.dumps(datos), encoding="utf-8")
        self.mundo.olvidar()
        self.avisos.clear()

    def sin_secretos(self) -> None:
        """Regla 6, despues de cada despliegue de este fichero."""
        rastros = {
            "logs": self.caplog.text + "".join(repr(r.args) for r in self.caplog.records),
            "resultado": repr([r.as_dict() for r in self.deployer.resultados]),
            "error": "".join(r.error for r in self.deployer.resultados),
            "cola": json.dumps(self.cola.snapshot()),
            "avisos": json.dumps(self.avisos),
        }
        for ruta in self.tmp_path.rglob("*"):
            if ruta.is_file() and self.mundo.compose.parent not in ruta.parents:
                rastros[ruta.name] = ruta.read_text(encoding="utf-8", errors="replace")
        for donde, texto in rastros.items():
            assert CANARIO not in texto, f"la configuracion del Compose sale en: {donde}"


@pytest.fixture
async def banco(tmp_path, mundo, servidor, caplog):
    caplog.set_level("DEBUG")
    banco = Banco(tmp_path, mundo, servidor, caplog)
    yield banco
    await banco.cola.drain(timeout=5)


def con_prisa(app: AppConfig, **extra) -> AppConfig:
    """Para los casos que van a agotar el healthcheck: que lo agoten pronto."""
    return replace(app, health_timeout=0.5, **extra)


def aviso_corriente(resultado: DeployResult) -> str:
    """El aviso de una descarga fallida que de verdad no toco nada (HIG-329)."""
    return Notificador("http://x").resumen(DeployResult(
        app=resultado.app, sha=resultado.sha, tag=resultado.tag, ok=False,
        previous_tag=resultado.previous_tag, pull_failed=True,
        pull_attempt=resultado.pull_attempt, will_retry=resultado.will_retry,
    ))


def dice_que_volvio(texto: str) -> bool:
    return TAG_VIEJO in texto and any(v in texto for v in ("revirtio", "volvio", "vuelto"))


def no_dice_que_no_se_toco_nada(aviso: dict, resultado: DeployResult) -> None:
    texto = aviso["text"].lower()
    assert "no se cambio nada" not in texto and "no se toco nada" not in texto
    for giro in ("sigue ", "sigue en ", "sigue la ", "sigue corriendo "):
        assert f"{giro}{TAG_VIEJO}" not in texto, "la que corre es la nueva"
    assert aviso["text"] != aviso_corriente(resultado), "no se distingue de no haber tocado nada"
    assert TAG_NUEVO in aviso["text"]


# ------------------------------------------------------------------- regla 1


class TestSiNoCambiaTodoSigueIgual:
    """Regla 1. Estas pruebas pasaban antes de HIG-330 y tienen que seguir pasando."""

    async def test_ni_un_comando_de_mas(self, banco, mundo):
        """El tag si cambia, y sale en `config`: eso no es un cambio del Compose."""
        await banco.version_anterior()
        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok
        assert mundo.ordenes() == ["pull", "up", "salud"]
        assert banco.estado["current_tag"] == TAG_NUEVO
        assert banco.estado["previous_tag"] == TAG_VIEJO

    async def test_un_fichero_reescrito_con_la_misma_configuracion_no_cuenta(self, banco, mundo):
        """La tarea reescribe el Compose siempre. Un comentario no cambia nada."""
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_COMENTARIO

        assert (await banco.desplegar(SHA_NUEVO)).ok
        assert mundo.compose.read_text(encoding="utf-8") == CON_COMENTARIO
        assert mundo.ordenes() == ["pull", "up", "salud"]

    @pytest.mark.parametrize("variables", [["CLAVE_API"], ["CLAVE_API", "NIVEL", "ZONA"]],
                             ids=["cambia-la-hora", "cambian-la-hora-y-el-orden"])
    async def test_los_avisos_de_compose_no_son_un_cambio(self, banco, mundo, variables):
        """Una variable sin definir avisa en cada lectura, con la hora de esa lectura."""
        await banco.version_anterior()
        mundo.sin_definir = variables

        assert (await banco.desplegar(SHA_NUEVO)).ok
        assert mundo.ordenes() == ["pull", "up", "salud"]

    async def test_el_primer_despliegue_de_una_app_tampoco_repite(self, banco, mundo):
        assert (await banco.desplegar(SHA_NUEVO)).ok
        assert mundo.ordenes() == ["pull", "up", "salud"]

    async def test_un_arranque_fallido_vuelve_atras_con_una_sola_pasada(self, banco, mundo):
        await banco.version_anterior()
        mundo.fallo = lambda op, tag, _: no_arranca() if (op, tag) == ("up", TAG_NUEVO) else None

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.rolled_back is True
        assert mundo.ordenes(TAG_NUEVO) == ["pull", "up"]
        assert mundo.ordenes(TAG_VIEJO) == ["pull", "up"]

    async def test_un_healthcheck_fallido_vuelve_atras_con_una_sola_pasada(self, banco, mundo):
        await banco.version_anterior()
        mundo.sano = lambda tag, _: tag == TAG_VIEJO

        resultado = await banco.desplegar(SHA_NUEVO, con_prisa(banco.app))

        assert resultado.rolled_back is True
        assert mundo.ups(TAG_NUEVO) == 1 and mundo.ups(TAG_VIEJO) == 1

    async def test_una_descarga_fallida_en_la_primera_pasada_sigue_sin_tocar_nada(
        self, banco, mundo
    ):
        await banco.version_anterior()
        mundo.fallo = lambda op, *_: no_descarga() if op == "pull" else None

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.pull_failed is True and resultado.rolled_back is False
        assert mundo.ordenes() == ["pull"] * (1 + len(ESPERAS_PULL))
        assert mundo.corre == (TAG_VIEJO, VIEJO)
        # Aqui si es verdad que sigue la anterior, y el aviso lo tiene que decir.
        assert banco.avisos[-1]["text"] == aviso_corriente(resultado)


# ------------------------------------------------------------------- regla 2


class TestSegundaPasada:
    """Regla 2: si la configuracion cambia durante el despliegue, se aplica otra vez."""

    @pytest.mark.parametrize("compose, entorno", [
        (CON_SERVICIO, None), (CON_PUERTO, None), (VIEJO, "NIVEL=debug\n"),
    ], ids=["servicio-nuevo", "servicio-cambiado", "solo-el-env"])
    async def test_un_solo_despliegue_deja_en_marcha_el_compose_nuevo(
        self, banco, mundo, compose, entorno
    ):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = compose
        if entorno:
            mundo.escribe_env[TAG_NUEVO] = entorno

        resultado = await banco.desplegar(SHA_NUEVO)

        assert mundo.ordenes() == ["pull", "up", "pull", "up", "salud"]
        assert mundo.ordenes(TAG_NUEVO) == mundo.ordenes(), "las dos pasadas son del tag nuevo"
        assert mundo.corre == (TAG_NUEVO, compose)
        assert resultado.ok and resultado.error == ""
        assert resultado.rolled_back is False and resultado.pull_failed is False
        assert resultado.compose_reapplied is True
        assert banco.estado["current_tag"] == TAG_NUEVO
        assert banco.estado["previous_tag"] == TAG_VIEJO

    @pytest.mark.parametrize("compose", [CON_SERVICIO, CON_PUERTO],
                             ids=["servicio-nuevo", "servicio-cambiado"])
    async def test_los_avisos_de_compose_no_tapan_un_cambio_de_verdad(
        self, banco, mundo, compose
    ):
        """El contrario de `test_los_avisos_de_compose_no_son_un_cambio`."""
        await banco.version_anterior()
        mundo.sin_definir = ["CLAVE_API", "NIVEL", "ZONA"]
        mundo.escribe[TAG_NUEVO] = compose

        resultado = await banco.desplegar(SHA_NUEVO)

        assert mundo.ordenes() == ["pull", "up", "pull", "up", "salud"]
        assert resultado.ok and resultado.compose_reapplied is True
        assert mundo.corre == (TAG_NUEVO, compose)

    async def test_el_healthcheck_espera_a_la_segunda_pasada(self, banco, mundo):
        """La version nueva puede necesitar el Compose nuevo para estar sana."""
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.sano = lambda tag, compose: (tag == TAG_NUEVO) == (compose == CON_SERVICIO)

        resultado = await banco.desplegar(SHA_NUEVO, replace(banco.app, health_timeout=2))

        assert resultado.ok, resultado.error
        assert resultado.rolled_back is False

    async def test_si_vuelve_a_cambiar_no_hay_tercera_pasada(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = siempre_distinto()

        resultado = await banco.desplegar(SHA_NUEVO)

        assert mundo.ups(TAG_NUEVO) == 2
        assert resultado.ok and resultado.compose_reapplied is True
        assert mundo.ordenes()[-1] == "salud"

    async def test_tambien_en_el_primer_despliegue_de_una_app(self, banco, mundo):
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok and resultado.compose_reapplied is True
        assert mundo.corre == (TAG_NUEVO, CON_SERVICIO)

    async def test_el_despliegue_siguiente_ya_no_la_necesita(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe |= {TAG_NUEVO: CON_SERVICIO, TAG_TERCERO: CON_SERVICIO}
        assert (await banco.desplegar(SHA_NUEVO)).compose_reapplied is True
        mundo.olvidar()

        resultado = await banco.desplegar(SHA_TERCERO)

        assert resultado.ok and resultado.compose_reapplied is False
        assert mundo.ordenes() == ["pull", "up", "salud"]

    async def test_un_corte_breve_en_la_segunda_descarga_no_la_impide(self, banco, mundo):
        """La segunda descarga tiene las mismas esperas que la primera (HIG-329)."""
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        cortes = [no_descarga() for _ in ESPERAS_PULL]
        mundo.fallo = lambda op, _, compose: (
            cortes.pop() if op == "pull" and compose == CON_SERVICIO and cortes else None
        )

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok and resultado.compose_reapplied is True
        assert resultado.pull_failed is False
        assert banco.deployer.esperas == list(ESPERAS_PULL)
        assert mundo.corre == (TAG_NUEVO, CON_SERVICIO)

    async def test_la_configuracion_se_lee_del_compose_de_la_app(self, banco, mundo):
        await banco.version_anterior()
        await banco.desplegar(SHA_NUEVO)

        assert mundo.configs, "la configuracion se lee con `docker compose ... config`"
        for orden in mundo.configs:
            assert orden[:2] == ["docker", "compose"]
            assert str(banco.app.compose_path) in orden and banco.app.name in orden
            # Lleva secretos: tampoco puede acabar en un fichero (regla 6).
            assert not any(a in ("-o", "--output") or a.startswith("--output=") for a in orden)

    async def test_un_config_que_falla_antes_del_up_no_impide_el_despliegue(self, banco, mundo):
        await banco.version_anterior()
        mundo.fallo = lambda op, tag, _: (
            config_roto() if op == "config" and not mundo.ups(TAG_NUEVO) else None
        )

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok, resultado.error
        assert resultado.rolled_back is False
        assert 1 <= mundo.ups(TAG_NUEVO) <= 2
        assert banco.estado["current_tag"] == TAG_NUEVO

    async def test_un_config_que_falla_antes_del_up_no_tapa_el_fallo_del_up(self, banco, mundo):
        await banco.version_anterior()

        def fallo(op, tag, _):
            if op == "config" and not mundo.ups(tag):
                return config_roto()
            return no_arranca() if (op, tag) == ("up", TAG_NUEVO) else None

        mundo.fallo = fallo
        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok is False and resultado.rolled_back is True
        assert "no arranca" in resultado.error, "el motivo es el del `up`"
        assert resultado.pull_failed is False


# ------------------------------------------------------------------- regla 3


def sin_red_para_lo_nuevo(op, tag, compose):
    """La imagen que falta es la que solo aparece en el Compose nuevo."""
    return no_descarga() if (op, tag, compose) == ("pull", TAG_NUEVO, CON_SERVICIO) else None


class TestLaSegundaPasadaNoDescarga:
    """Regla 3: sigue lo que ya funciona y se repite, con el mecanismo de HIG-329."""

    @pytest.fixture
    async def a_medias(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo
        return banco

    async def test_si_lo_que_corre_esta_sano_se_queda(self, a_medias, mundo):
        estado = a_medias.fichero_estado.read_bytes()

        resultado = await a_medias.desplegar(SHA_NUEVO)

        assert mundo.ordenes() == ["pull", "up"] + ["pull"] * (1 + len(ESPERAS_PULL)) + ["salud"]
        assert a_medias.deployer.esperas == list(ESPERAS_PULL)
        assert mundo.corre == (TAG_NUEVO, VIEJO)
        assert resultado.ok is False and resultado.error
        assert resultado.pull_failed is True and resultado.will_retry is True
        assert resultado.pull_attempt == 1
        assert resultado.rolled_back is False
        assert resultado.compose_reapplied is False, "no llego a completarse"
        assert a_medias.fichero_estado.read_bytes() == estado
        assert not a_medias.cerrado(SHA_NUEVO), "el reconciliador lo tiene que repetir"

    async def test_sin_health_url_cuenta_como_sano(self, a_medias, mundo):
        resultado = await a_medias.desplegar(SHA_NUEVO, replace(a_medias.app, health_url=None))

        assert resultado.ok is False
        assert resultado.pull_failed is True and resultado.rolled_back is False
        assert mundo.corre == (TAG_NUEVO, VIEJO)

    async def test_una_descarga_que_agota_su_limite_no_se_repite_en_el_momento(
        self, a_medias, mundo
    ):
        mundo.fallo = lambda *a: no_descarga(TIMEOUT) if sin_red_para_lo_nuevo(*a) else None

        resultado = await a_medias.desplegar(SHA_NUEVO)

        assert mundo.ordenes() == ["pull", "up", "pull", "salud"]
        assert resultado.pull_failed is True and resultado.rolled_back is False

    async def test_sin_reconciliador_no_promete_repetirlo(self, a_medias):
        a_medias.montar(reconcile_interval=0)
        resultado = await a_medias.desplegar(SHA_NUEVO)
        assert resultado.pull_failed is True and resultado.will_retry is False

    async def test_el_aviso_no_dice_que_no_se_toco_nada(self, a_medias):
        """La version nueva ya corre; lo que falta es su Compose."""
        resultado = await a_medias.desplegar(SHA_NUEVO)

        assert len(a_medias.avisos) == 1
        no_dice_que_no_se_toco_nada(a_medias.avisos[0], resultado)
        assert "caido" not in a_medias.avisos[0]["text"], "se acaba de comprobar que esta sano"
        assert a_medias.avisos[0]["will_retry"] is True

    async def test_en_el_primer_despliegue_de_una_app_tampoco(self, banco, mundo):
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok is False and resultado.pull_failed is True
        assert resultado.previous_tag is None and banco.estado == {}
        no_dice_que_no_se_toco_nada(banco.avisos[0], resultado)

    async def test_si_lo_que_corre_no_esta_sano_se_vuelve_atras(self, a_medias, mundo):
        """Aqui no hay nada que funcione que conservar, asi que es una decision:
        si quedara abierta, el reconciliador repetiria el rollback en cada ciclo."""
        mundo.sano = lambda tag, _: tag == TAG_VIEJO

        resultado = await a_medias.desplegar(SHA_NUEVO, con_prisa(a_medias.app))

        assert resultado.ok is False and resultado.rolled_back is True
        assert mundo.corre == (TAG_VIEJO, VIEJO)
        assert a_medias.estado["current_tag"] == TAG_VIEJO
        assert resultado.compose_reapplied is False
        assert resultado.will_retry is False
        assert a_medias.cerrado(SHA_NUEVO)
        aviso = a_medias.avisos[-1]
        assert aviso["rolled_back"] is True and dice_que_volvio(aviso["text"])
        assert "repetira solo" not in aviso["text"]

    @pytest.mark.parametrize("con_anterior", [True, False], ids=["rollback-off", "sin-anterior"])
    async def test_no_sano_y_sin_vuelta_atras_posible(self, banco, mundo, con_anterior):
        if con_anterior:
            await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo
        mundo.sano = lambda *_: False

        resultado = await banco.desplegar(
            SHA_NUEVO, con_prisa(banco.app, rollback=not con_anterior)
        )

        assert mundo.ordenes().count("pull") == 2 + len(ESPERAS_PULL)
        assert resultado.ok is False and resultado.rolled_back is False
        assert mundo.ordenes(TAG_VIEJO) == []
        assert banco.estado.get("current_tag") != TAG_NUEVO


class TestElReconciliadorLoRepite:
    """Regla 3, con el reconciliador y la cola de verdad y una API de GitHub falsa."""

    @staticmethod
    def reconciliador(banco) -> Reconciliador:
        ahora = datetime.now(timezone.utc)
        run = {
            "id": 101, "name": "build", "head_sha": SHA_NUEVO, "head_branch": "main",
            "event": "push", "status": "completed", "conclusion": "success",
            "created_at": (ahora - timedelta(minutes=25)).isoformat(),
            "updated_at": (ahora - timedelta(minutes=20)).isoformat(),
            "head_repository": {"full_name": banco.app.repo},
        }

        def responder(peticion: httpx.Request) -> httpx.Response:
            if peticion.url.path.endswith("/workflows"):
                return httpx.Response(200, json={"workflows": [{"id": 7, "name": "build"}]})
            return httpx.Response(200, json={"workflow_runs": [run]})

        return Reconciliador(
            banco.settings, lambda: {banco.app.name: banco.app}, banco.deployer, banco.cola,
            transport=httpx.MockTransport(responder),
        )

    async def ciclos(self, banco, cuantos: int) -> list[str]:
        reconciliador, acciones = self.reconciliador(banco), []
        for _ in range(cuantos):
            (decision,) = await reconciliador.ciclo()
            acciones.append(decision.accion)
            await banco.vaciar_cola()
        banco.sin_secretos()
        return acciones

    async def test_lo_repite_hasta_el_maximo_y_se_rinde(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo
        banco.deployer.resultados.clear()

        acciones = await self.ciclos(banco, MAX_DESCARGAS + 2)

        assert acciones == [DESPLEGAR] * MAX_DESCARGAS + [OMITIR] * 2
        resultados = banco.deployer.resultados
        assert [r.pull_failed for r in resultados] == [True] * MAX_DESCARGAS
        assert [r.pull_attempt for r in resultados] == list(range(1, MAX_DESCARGAS + 1))
        assert [r.will_retry for r in resultados] == [True] * (MAX_DESCARGAS - 1) + [False]
        assert mundo.corre == (TAG_NUEVO, VIEJO), "ninguna repeticion toca lo que funciona"
        assert not any(r.rolled_back for r in resultados)
        assert banco.estado["current_tag"] == TAG_VIEJO
        assert len(banco.avisos) == 2, "avisa al empezar y al rendirse"

    async def test_el_aviso_de_rendicion_tampoco_dice_que_sigue_la_anterior(self, banco, mundo):
        """En las repeticiones el Compose nuevo ya esta en disco, asi que falla
        la PRIMERA descarga. Pero la version nueva corre desde el primer intento."""
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo

        await self.ciclos(banco, MAX_DESCARGAS)

        assert mundo.corre == (TAG_NUEVO, VIEJO)
        ultimo = banco.avisos[-1]
        assert ultimo["will_retry"] is False
        no_dice_que_no_se_toco_nada(ultimo, banco.deployer.resultados[-1])

    async def test_cuando_vuelve_la_red_termina_el_despliegue(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo
        assert await self.ciclos(banco, 1) == [DESPLEGAR]
        assert mundo.corre == (TAG_NUEVO, VIEJO)

        mundo.fallo = lambda *_: None
        acciones = await self.ciclos(banco, 2)

        assert acciones[0] == DESPLEGAR and acciones[1] != DESPLEGAR
        assert banco.deployer.resultados[-1].ok
        assert mundo.corre == (TAG_NUEVO, CON_SERVICIO)
        assert banco.estado["current_tag"] == TAG_NUEVO
        assert banco.estado["previous_tag"] == TAG_VIEJO

    async def test_si_hubo_vuelta_atras_no_lo_repite(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = sin_red_para_lo_nuevo
        mundo.sano = lambda tag, _: tag == TAG_VIEJO
        banco.app = con_prisa(banco.app)

        assert await self.ciclos(banco, 3) == [DESPLEGAR, OMITIR, OMITIR]
        assert banco.deployer.resultados[-1].rolled_back is True


# ------------------------------------------------------------------- regla 4


def falla_el_segundo_up(op, tag, compose):
    return no_arranca() if (op, tag, compose) == ("up", TAG_NUEVO, CON_SERVICIO) else None


class TestLaSegundaPasadaArrancaMal:
    """Regla 4: se vuelve a la version anterior, y el aviso lo dice."""

    @staticmethod
    def comprobar_vuelta_atras(banco, mundo, resultado):
        assert resultado.ok is False and resultado.error
        assert resultado.rolled_back is True
        assert resultado.pull_failed is False and resultado.will_retry is False
        assert mundo.corre == (TAG_VIEJO, VIEJO)
        assert banco.estado["current_tag"] == TAG_VIEJO
        assert banco.cerrado(SHA_NUEVO), "un rollback es una decision: no se repite"
        aviso = banco.avisos[-1]
        assert aviso["rolled_back"] is True
        assert dice_que_volvio(aviso["text"])

    async def test_el_segundo_up_falla(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = falla_el_segundo_up

        resultado = await banco.desplegar(SHA_NUEVO)

        assert mundo.ordenes(TAG_NUEVO) == ["pull", "up", "pull", "up"]
        assert resultado.compose_reapplied is False, "no llego a completarse"
        self.comprobar_vuelta_atras(banco, mundo, resultado)

    async def test_el_healthcheck_falla_despues_de_la_segunda_pasada(self, banco, mundo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        # Sana con el Compose viejo: solo la segunda pasada la estropea.
        mundo.sano = lambda tag, compose: (tag, compose) != (TAG_NUEVO, CON_SERVICIO)

        resultado = await banco.desplegar(SHA_NUEVO, con_prisa(banco.app))

        assert mundo.ups(TAG_NUEVO) == 2
        assert "healthcheck" in resultado.error
        self.comprobar_vuelta_atras(banco, mundo, resultado)

    @pytest.mark.parametrize("codigo", [15, TIMEOUT], ids=["error", "agota-su-limite"])
    async def test_un_config_que_falla_despues_del_up_es_arrancar_mal(self, banco, mundo, codigo):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = lambda op, tag, _: (
            config_roto(codigo=codigo)
            if (op, tag) == ("config", TAG_NUEVO) and mundo.ups(TAG_NUEVO) else None
        )

        resultado = await banco.desplegar(SHA_NUEVO)

        assert mundo.ups(TAG_NUEVO) == 1, "no se aplica un Compose que no se puede leer"
        assert resultado.compose_reapplied is False
        self.comprobar_vuelta_atras(banco, mundo, resultado)

    async def test_el_error_de_un_config_fallido_es_fijo(self, banco, mundo):
        """No basta con recortar la salida: no puede depender de ella."""
        await banco.version_anterior()
        errores = []
        for detalle in ("yaml invalido en la linea 7", "clave repetida: token"):
            mundo.compose.write_text(VIEJO, encoding="utf-8")
            mundo.olvidar()
            mundo.fallo = lambda op, tag, _, detalle=detalle: (
                config_roto(detalle)
                if (op, tag) == ("config", TAG_NUEVO) and mundo.ups(TAG_NUEVO) else None
            )
            resultado = await banco.desplegar(SHA_NUEVO)
            assert resultado.ok is False
            assert detalle not in json.dumps(resultado.as_dict(), ensure_ascii=False)
            errores.append(resultado.error)

        assert errores[0] and errores[0] == errores[1]

    async def test_un_compose_nuevo_invalido_no_se_da_por_bueno_ni_se_filtra(self, banco, mundo):
        """El caso real: con el Compose roto en disco no falla solo `config`,
        fallan todos los comandos, los del rollback incluidos, y Docker Compose
        repite en cada error el valor que no entiende (comprobado con la 5.8.1).
        """
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = INVALIDO
        mundo.fallo = lambda op, tag, compose: config_roto() if compose == INVALIDO else None

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok is False and resultado.pull_failed is False
        assert banco.estado["current_tag"] == TAG_VIEJO
        # Se consiga o no volver atras, no se puede afirmar lo que no paso.
        assert resultado.rolled_back is (mundo.corre == (TAG_VIEJO, VIEJO))
        assert banco.avisos[-1]["rolled_back"] is resultado.rolled_back

    @pytest.mark.parametrize("con_anterior", [True, False], ids=["rollback-off", "sin-anterior"])
    async def test_sin_vuelta_atras_posible_no_se_inventa(self, banco, mundo, con_anterior):
        if con_anterior:
            await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = falla_el_segundo_up

        resultado = await banco.desplegar(
            SHA_NUEVO, replace(banco.app, rollback=not con_anterior)
        )

        assert mundo.ups(TAG_NUEVO) == 2 and mundo.ordenes(TAG_VIEJO) == []
        assert resultado.ok is False and resultado.rolled_back is False
        assert resultado.pull_failed is False
        assert banco.estado.get("current_tag") != TAG_NUEVO


# ------------------------------------------------------------------- regla 5


class TestLaVueltaAtras:
    """Regla 5: termina con el Compose de la version anterior, no solo con su tag."""

    @pytest.fixture
    async def version_mala(self, banco, mundo):
        """La nueva cambia el Compose y no pasa el healthcheck."""
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.sano = lambda tag, _: tag == TAG_VIEJO
        banco.app = con_prisa(banco.app)
        return banco

    async def test_recupera_tambien_el_compose(self, version_mala, mundo):
        resultado = await version_mala.desplegar(SHA_NUEVO)

        assert [x for x in mundo.ordenes(TAG_VIEJO) if x != "salud"] == ["pull", "up"] * 2
        assert mundo.corre == (TAG_VIEJO, VIEJO)
        assert mundo.compose.read_text(encoding="utf-8") == VIEJO
        assert resultado.rolled_back is True

    async def test_tampoco_tiene_tercera_pasada(self, version_mala, mundo):
        mundo.escribe[TAG_NUEVO] = siempre_distinto()
        mundo.escribe[TAG_VIEJO] = siempre_distinto()

        resultado = await version_mala.desplegar(SHA_NUEVO)

        assert mundo.ups(TAG_NUEVO) == 2 and mundo.ups(TAG_VIEJO) == 2
        assert resultado.rolled_back is True

    @pytest.mark.parametrize("op_rota, error", [
        ("pull", no_descarga()), ("up", no_arranca()), ("config", config_roto()),
    ], ids=["no-descarga", "no-arranca", "config-invalido"])
    async def test_si_su_segunda_pasada_falla_no_se_da_por_revertido(
        self, version_mala, mundo, op_rota, error
    ):
        mundo.fallo = lambda op, tag, _: (
            error if (op, tag) == (op_rota, TAG_VIEJO) and mundo.ups(TAG_VIEJO) else None
        )

        resultado = await version_mala.desplegar(SHA_NUEVO)

        assert mundo.ups(TAG_VIEJO) >= 1, "la primera pasada de la vuelta atras si se hizo"
        assert resultado.ok is False
        assert resultado.rolled_back is False
        assert resultado.pull_failed is False and resultado.will_retry is False
        assert version_mala.cerrado(SHA_NUEVO)
        aviso = version_mala.avisos[-1]
        assert aviso["rolled_back"] is False and "en pie" not in aviso["text"]


# ------------------------------------------------------------- regla 6 y campos


def _config_falla(cuando):
    def preparar(mundo):
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        mundo.fallo = lambda op, tag, _: (
            config_roto() if op == "config" and cuando(mundo, tag) else None
        )
    return preparar


def _todo_bien(mundo):
    mundo.escribe[TAG_NUEVO] = CON_SERVICIO


def _vuelta_atras(mundo):
    mundo.escribe[TAG_NUEVO] = CON_SERVICIO
    mundo.fallo = falla_el_segundo_up


def _config_falla_al_volver(mundo):
    mundo.escribe[TAG_NUEVO] = CON_SERVICIO
    mundo.fallo = lambda op, tag, compose: (
        config_roto() if (op, tag) == ("config", TAG_VIEJO) and mundo.ups(TAG_VIEJO)
        else falla_el_segundo_up(op, tag, compose)
    )


def _no_descarga(mundo):
    mundo.escribe[TAG_NUEVO] = CON_SERVICIO
    mundo.fallo = sin_red_para_lo_nuevo


class TestLaConfiguracionNoSaleDeAqui:
    """Regla 6. Ademas, `Banco.desplegar` lo comprueba en todas las pruebas."""

    @pytest.mark.parametrize("preparar", [
        _todo_bien,
        _vuelta_atras,
        _no_descarga,
        _config_falla(lambda mundo, tag: tag == TAG_NUEVO and not mundo.ups(tag)),
        _config_falla(lambda mundo, tag: tag == TAG_NUEVO and mundo.ups(tag)),
        _config_falla_al_volver,
        _config_falla(lambda mundo, tag: True),
    ], ids=["segunda-pasada", "vuelta-atras", "no-descarga", "falla-antes", "falla-despues",
            "falla-en-la-vuelta-atras", "falla-siempre"])
    async def test_ni_en_logs_ni_en_error_ni_en_pasos_ni_en_historico_ni_en_avisos(
        self, banco, mundo, preparar
    ):
        await banco.version_anterior()
        preparar(mundo)

        resultado = await banco.desplegar(SHA_NUEVO)

        # Sin esto la prueba pasaria tambien si nadie leyera la configuracion.
        assert any(CANARIO in salida for salida in mundo.salidas_config)
        assert CANARIO not in resultado.error
        assert all(CANARIO not in f"{p.name}{p.detail}" for p in resultado.steps)
        assert CANARIO not in json.dumps(banco.historico) + banco.caplog.text
        assert CANARIO not in json.dumps([banco.avisos, banco.cola.snapshot()])


class TestComposeReapplied:
    def test_es_falso_mientras_nadie_diga_lo_contrario(self):
        resultado = DeployResult(app="mi-api", sha=SHA_NUEVO, tag=TAG_NUEVO, ok=True)
        assert resultado.compose_reapplied is False
        assert resultado.as_dict()["compose_reapplied"] is False

    @pytest.mark.parametrize("compose, esperado", [(VIEJO, False), (CON_SERVICIO, True)],
                             ids=["igual", "cambia"])
    async def test_llega_al_resultado_al_historico_y_a_la_cola(
        self, banco, mundo, compose, esperado
    ):
        await banco.version_anterior()
        mundo.escribe[TAG_NUEVO] = compose

        resultado = await banco.desplegar(SHA_NUEVO)

        assert resultado.ok and resultado.compose_reapplied is esperado
        assert resultado.as_dict()["compose_reapplied"] is esperado
        assert banco.historico[-1]["compose_reapplied"] is esperado
        assert banco.cola.snapshot()["history"][0]["compose_reapplied"] is esperado

    @pytest.mark.parametrize("config_falla", [False, True], ids=["reaplicado", "config-invalido"])
    def test_status_lo_publica_y_no_publica_la_configuracion(
        self, tmp_path, mundo, servidor, monkeypatch, caplog, config_falla
    ):
        """El servicio entero: del webhook firmado a lo que responde /status."""
        from app.main import app as fastapi_app

        caplog.set_level("DEBUG")
        secreto, ficha = "s" * 48, "t" * 32
        mundo.escribe[TAG_NUEVO] = CON_SERVICIO
        if config_falla:
            _config_falla(lambda mundo, tag: mundo.ups(tag))(mundo)

        async def ejecutar(_self, app, args, tag):
            return await mundo.ejecutar(app, args, tag)

        monkeypatch.setattr(Deployer, "_run", ejecutar)
        (tmp_path / "apps.yml").write_text(json.dumps({"apps": [{
            "name": "mi-api", "repo": "higerotech/mi-api", "workflow": "build",
            "project_dir": str(mundo.compose.parent), "image": "ghcr.io/higerotech/mi-api",
            "health_url": f"{servidor.url}/salud", "health_interval": 0.01,
        }]}), encoding="utf-8")
        for clave, valor in {
            "WEBHOOK_SECRET": secreto, "STATUS_TOKEN": ficha,
            "APPS_FILE": str(tmp_path / "apps.yml"),
            "STATE_DIR": str(tmp_path / "state"), "LOG_DIR": str(tmp_path / "logs"),
            "NOTIFY_URL": f"{servidor.url}/aviso", "NOTIFY_ON": "always",
            "RECONCILE_INTERVAL": "0",
        }.items():
            monkeypatch.setenv(clave, valor)
        cuerpo = json.dumps({
            "action": "completed",
            "repository": {"full_name": "higerotech/mi-api"},
            "workflow_run": {
                "name": "build", "conclusion": "success", "event": "push",
                "head_branch": "main", "head_sha": SHA_NUEVO,
                "head_repository": {"full_name": "higerotech/mi-api"},
            },
        }).encode()

        with TestClient(fastapi_app) as cliente:
            respuesta = cliente.post("/webhook", content=cuerpo, headers={
                "X-GitHub-Event": "workflow_run", "X-GitHub-Delivery": "d-status",
                "X-Hub-Signature-256": compute_signature(secreto, cuerpo),
            })
            assert respuesta.json()["status"] == "queued", respuesta.text
            limite = time.monotonic() + 20
            while True:
                status = cliente.get("/status", headers={"Authorization": f"Bearer {ficha}"})
                if status.json()["history"] and servidor.avisos:
                    break
                assert time.monotonic() < limite, "el despliegue no termina"
                time.sleep(0.01)

        (entrada,) = status.json()["history"]
        assert entrada["ok"] is not config_falla
        assert entrada["compose_reapplied"] is not config_falla
        assert any(CANARIO in salida for salida in mundo.salidas_config)
        historico = (tmp_path / "logs" / "mi-api.jsonl").read_text(encoding="utf-8")
        for texto in (status.text, historico, json.dumps(servidor.avisos), caplog.text):
            assert CANARIO not in texto
