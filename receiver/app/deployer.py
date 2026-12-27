"""Ejecucion de un despliegue: pull de la imagen, arranque, healthcheck y rollback."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import httpx

from .config import AppConfig, Settings, reconciliable

logger = logging.getLogger("cd.deployer")


@dataclass
class Step:
    name: str
    ok: bool
    seconds: float
    detail: str = ""


@dataclass
class DeployResult:
    app: str
    sha: str
    tag: str
    ok: bool
    rolled_back: bool = False
    # A donde se revirtio, o a donde se PODRIA haber revertido. Sin este dato,
    # un aviso de rollback no puede decir a que version volvio el servicio.
    previous_tag: str | None = None
    started_at: str = ""
    seconds: float = 0.0
    steps: list[Step] = field(default_factory=list)
    error: str = ""
    # Fallo al DESCARGAR: sigue la version anterior o, con partial_tag, la que
    # diga. Es el unico fallo que se puede repetir sin riesgo de bucle.
    pull_failed: bool = False
    pull_attempt: int = 0
    will_retry: bool = False
    # HIG-330: el despliegue cambio su propio Compose y se aplico otra vez.
    compose_reapplied: bool = False
    # Version que ya corre sin los cambios de su Compose, porque no se pudieron
    # descargar. No esta en el estado: el despliegue sigue sin terminar.
    partial_tag: str | None = None
    # La descarga fallo porque el Compose del servidor no se puede leer.
    compose_unreadable: bool = False

    def as_dict(self) -> dict:
        return {
            "app": self.app,
            "sha": self.sha,
            "tag": self.tag,
            "ok": self.ok,
            "rolled_back": self.rolled_back,
            "previous_tag": self.previous_tag,
            "started_at": self.started_at,
            "seconds": round(self.seconds, 2),
            "error": self.error,
            "pull_failed": self.pull_failed,
            "will_retry": self.will_retry,
            "compose_reapplied": self.compose_reapplied,
            "partial_tag": self.partial_tag,
            "compose_unreadable": self.compose_unreadable,
            "steps": [
                {"name": s.name, "ok": s.ok, "seconds": round(s.seconds, 2), "detail": s.detail}
                for s in self.steps
            ],
        }


# HIG-329. Un corte de red de segundos no puede dejar una release sin desplegar.
# Dentro de un despliegue se repite el `pull` tras estas esperas; si no basta, el
# reconciliador vuelve a desplegar en sus siguientes ciclos, hasta este maximo.
ESPERAS_PULL = (10.0, 30.0)
MAX_DESCARGAS = 5
_TIMEOUT = -1


class Descargas(NamedTuple):
    """Las descargas fallidas de un commit que aun no se ha llegado a desplegar."""

    veces: int
    ultima: str  # cuando empezo el ultimo intento, en ISO 8601


class CommandError(RuntimeError):
    def __init__(self, command: str, code: int, output: str) -> None:
        super().__init__(f"{command} fallo con codigo {code}")
        self.command = command
        self.code = code
        self.output = output


class ComposeInvalido(RuntimeError):
    """El Compose que hay en disco no se puede leer."""

    def __init__(self, cuando: str) -> None:
        # Sin la salida del comando: Compose repite la linea que no entiende, y
        # puede llevar un secreto.
        super().__init__(f"docker compose no puede leer el Compose {cuando} (salida omitida)")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


class Deployer:
    """Despliega una app y deja rastro en disco de que version esta viva."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Por app, la version anterior y su Compose resuelto. Lleva secretos: solo
        # en memoria, y solo mientras el despliegue no termina.
        self._anteriores: dict[str, tuple[str, str | None]] = {}
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        settings.log_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- estado

    def _state_file(self, app: AppConfig) -> Path:
        return self._settings.state_dir / f"{app.name}.json"

    def read_state(self, app: AppConfig) -> dict:
        path = self._state_file(app)
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_state(self, app: AppConfig, current_tag: str, previous_tag: str | None) -> None:
        payload = {
            "app": app.name,
            "current_tag": current_tag,
            "previous_tag": previous_tag,
            "updated_at": _now(),
        }
        path = self._state_file(app)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)

    # -------------------------------------------------------------- comandos

    async def _run(self, app: AppConfig, args: list[str], tag: str, entrada: str | None = None) -> str:
        """Ejecuta un comando en el directorio de la app con IMAGE_TAG inyectado.

        `entrada` llega por la entrada estandar: puede llevar secretos, y en un
        argumento se verian con `ps`.

        Se usa exec (lista de argumentos, sin shell) para que nada de lo que
        llega en el webhook pueda convertirse en un comando.
        """
        env = os.environ.copy()
        env["IMAGE_TAG"] = tag
        env["IMAGE"] = app.image
        # El cliente habla con el socket-proxy, nunca con /var/run/docker.sock:
        # asi el proceso no necesita pertenecer al grupo docker (ADR-0005).
        # Un docker_host vacio es una renuncia EXPLICITA: deja el destino al
        # cliente del entorno. Solo se usa en las pruebas de integracion; en
        # produccion el valor por defecto es el proxy.
        if self._settings.docker_host:
            env["DOCKER_HOST"] = self._settings.docker_host

        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(app.project_dir),
            env=env,
            stdin=None if entrada is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(None if entrada is None else entrada.encode("utf-8")),
                timeout=app.command_timeout,
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise CommandError(
                " ".join(args), _TIMEOUT, f"timeout tras {app.command_timeout}s"
            ) from None

        output = (stdout or b"").decode("utf-8", errors="replace")
        if process.returncode != 0:
            output += (stderr or b"").decode("utf-8", errors="replace")
            raise CommandError(" ".join(args), process.returncode or -1, output)
        # Sin stderr: un aviso de Docker delante del YAML de `config` lo estropea.
        return output

    def _compose(self, app: AppConfig, *args: str) -> list[str]:
        return ["docker", "compose", "-f", str(app.compose_path), "-p", app.name, *args]

    async def _esperar(self, segundos: float) -> None:
        await asyncio.sleep(segundos)

    async def _pull(self, app: AppConfig, tag: str) -> None:
        await self._run(app, self._compose(app, "pull", *app.services), tag)

    async def _pull_con_reintentos(self, app: AppConfig, tag: str) -> None:
        for espera in ESPERAS_PULL:
            try:
                return await self._pull(app, tag)
            except CommandError as exc:
                # Si agoto `command_timeout`, repetirlo aqui bloquearia la cola
                # de la app otro tanto: eso se deja al reconciliador.
                if exc.code == _TIMEOUT:
                    raise
                logger.warning("%s %s: el pull fallo, se repite en %.0f s", app.name, tag, espera)
            await self._esperar(espera)
        await self._pull(app, tag)

    async def _up(self, app: AppConfig, tag: str) -> None:
        await self._run(app, self._compose(app, "up", "-d", "--remove-orphans"), tag)

    # ------------------------------------------- un Compose que se cambia solo

    async def _configuracion(self, app: AppConfig, tag: str) -> str | None:
        """La configuracion efectiva del Compose; None si no se puede leer.

        Lleva los secretos del `.env` ya resueltos: no sale de la memoria, y del
        fallo tampoco se cuenta la salida.
        """
        try:
            salida = await self._run(app, self._compose(app, "config"), tag)
        except CommandError as exc:
            logger.warning("%s %s: docker compose config fallo con codigo %s", app.name, tag, exc.code)
            return None
        # Los avisos van por stderr y `_run` ya los aparta. Se quitan tambien aqui
        # porque uno solo delante del YAML impediria volver atras.
        return "\n".join(linea for linea in salida.split("\n") if not linea.startswith('time="'))

    async def _huella(self, app: AppConfig, tag: str) -> str | None:
        texto = await self._configuracion(app, tag)
        return None if texto is None else hashlib.sha256(texto.encode("utf-8")).hexdigest()

    async def _compose_cambio(self, app: AppConfig, tag: str, antes: str | None) -> bool:
        """Si el `up` que acaba de terminar dejo en disco otro Compose (HIG-330).

        Pasa cuando una tarea del propio Compose actualiza el repositorio: el
        `up` ya lo habia leido, y sin otra pasada lo nuevo espera al despliegue
        siguiente. Sin huella previa se responde que si: otro `up` no cambia
        nada si el Compose es el mismo.
        """
        despues = await self._huella(app, tag)
        if despues is None:
            raise ComposeInvalido("que dejo el despliegue")
        return despues != antes

    async def _guardar_anterior(self, app: AppConfig, previous_tag: str, a_medias: str | None) -> None:
        """Guarda con que Compose corre la version anterior, para poder volver.

        Despues ya no se puede: el despliegue lo cambia en disco. En un
        despliegue a medias ya lo cambio, y vale lo que guardo el primer intento.
        """
        if a_medias is None:
            texto = await self._configuracion(app, previous_tag)
            self._anteriores[app.name] = (previous_tag, texto)

    async def _volver_con(self, app: AppConfig, tag: str, compose: str) -> None:
        """Levanta `tag` con un Compose guardado en memoria, no con el de disco."""
        base = [
            "docker", "compose", "-f", "-",
            "--project-directory", str(app.compose_path.parent), "-p", app.name,
        ]
        try:
            await self._run(app, [*base, "pull", *app.services], tag, entrada=compose)
        except CommandError as exc:
            # Esas imagenes corrian hace un momento. `up` baja solo la que falte.
            logger.warning("%s %s: el pull de la vuelta atras fallo con codigo %s", app.name, tag, exc.code)
        await self._run(app, [*base, "up", "-d", "--remove-orphans"], tag, entrada=compose)

    # ----------------------------------------------------------- healthcheck

    async def _wait_healthy(self, app: AppConfig) -> str:
        if not app.health_url:
            return "sin health_url configurada, se omite"

        deadline = time.monotonic() + app.health_timeout
        last_error = "sin intentos"
        async with httpx.AsyncClient(timeout=5.0) as client:
            while time.monotonic() < deadline:
                try:
                    response = await client.get(app.health_url)
                    if response.status_code < 400:
                        return f"{app.health_url} respondio {response.status_code}"
                    last_error = f"HTTP {response.status_code}"
                except httpx.HTTPError as exc:
                    last_error = type(exc).__name__
                await asyncio.sleep(app.health_interval)

        raise RuntimeError(f"healthcheck agotado tras {app.health_timeout}s ({last_error})")

    # ------------------------------------------------------------ despliegue

    async def deploy(self, app: AppConfig, sha: str) -> DeployResult:
        tag = app.tag_for(sha)
        previous_tag = self.read_state(app).get("current_tag")

        result = DeployResult(
            app=app.name, sha=sha, tag=tag, ok=False,
            previous_tag=previous_tag, started_at=_now(),
        )
        started = time.monotonic()
        puede_volver = bool(app.rollback and previous_tag and previous_tag != tag)

        async def step(name: str, coro) -> None:
            begin = time.monotonic()
            try:
                detail = await coro
            except Exception:
                result.steps.append(Step(name, False, time.monotonic() - begin))
                raise
            result.steps.append(
                Step(name, True, time.monotonic() - begin, str(detail or "")[:400])
            )

        try:
            if not app.compose_path.exists():
                raise RuntimeError(f"no existe {app.compose_path}")

            a_medias = self._a_medias(app)
            if puede_volver:
                await self._guardar_anterior(app, previous_tag, a_medias)
            antes = await self._huella(app, tag)
            try:
                await step(f"descargar {tag}", self._pull_con_reintentos(app, tag))
            except CommandError:
                self._marcar_descarga_fallida(app, result, a_medias)
                if antes is None:
                    result.compose_unreadable = True
                    raise ComposeInvalido("que hay en el servidor") from None
                raise

            await step(f"desplegar {tag}", self._up(app, tag))
            # El healthcheck espera a la segunda pasada: la version nueva puede
            # necesitar su Compose para estar sana. Solo hay una: si el Compose
            # vuelve a cambiar, no se persigue.
            if await self._compose_cambio(app, tag, antes):
                await self._descargar_compose_nuevo(app, tag, result, step)
                await step(f"desplegar {tag} con el Compose nuevo", self._up(app, tag))
                result.compose_reapplied = True
            await step("healthcheck", self._wait_healthy(app))

            result.ok = True
            self._write_state(app, current_tag=tag, previous_tag=previous_tag)

        except Exception as exc:
            result.error = self._describe(exc)
            # Sin descarga no hay a donde volver: sigue la version anterior o, si
            # fallo la segunda pasada, la nueva, que esta sana (partial_tag).
            if not result.pull_failed and puede_volver:
                result.rolled_back = await self._rollback(app, previous_tag, result)

        if result.partial_tag is None:
            self._anteriores.pop(app.name, None)
        result.seconds = time.monotonic() - started
        self._append_log(result)
        return result

    async def _descargar_compose_nuevo(self, app: AppConfig, tag: str, result: DeployResult, step) -> None:
        """El `pull` de la segunda pasada. Si no puede, decide entre repetir y volver."""
        try:
            await step(f"descargar {tag} con el Compose nuevo", self._pull_con_reintentos(app, tag))
        except CommandError as fallo:
            # La version nueva ya corre con el Compose viejo. Sana, se queda y el
            # reconciliador termina el trabajo; si no, es un arranque fallido.
            try:
                await step("healthcheck", self._wait_healthy(app))
            except Exception as exc:
                raise RuntimeError(
                    f"no se pudo descargar lo que pide el Compose nuevo y lo que corre no esta sano: {exc}"
                ) from fallo
            self._marcar_descarga_fallida(app, result, tag)
            raise

    def _marcar_descarga_fallida(self, app: AppConfig, result: DeployResult, a_medias: str | None) -> None:
        result.pull_failed = True
        result.partial_tag = a_medias
        previas = self.failed_pulls(app).get(result.sha)
        result.pull_attempt = (previas.veces if previas else 0) + 1
        # Solo se promete repetir si el reconciliador esta actuando sobre esta app.
        result.will_retry = (
            result.pull_attempt < MAX_DESCARGAS
            and self._settings.reconcile_interval > 0
            and not self._settings.reconcile_dry_run
            and reconciliable(app)
        )

    async def _rollback(self, app: AppConfig, previous_tag: str, result: DeployResult) -> bool:
        begin = time.monotonic()
        name = f"rollback a {previous_tag}"
        guardado_tag, compose = self._anteriores.get(app.name, (None, None))
        try:
            if compose is not None and guardado_tag == previous_tag:
                await self._volver_con(app, previous_tag, compose)
            else:
                compose = None
                await self._volver_con_el_disco(app, previous_tag)
        except Exception as exc:
            detalle = self._describe(exc, con_salida=compose is not None)
            result.steps.append(Step(name, False, time.monotonic() - begin, detalle))
            return False
        result.steps.append(
            Step(name, True, time.monotonic() - begin, "servicio restaurado a la version anterior")
        )
        return True

    async def _volver_con_el_disco(self, app: AppConfig, tag: str) -> None:
        """La vuelta atras sin Compose guardado: el receptor se reinicio a medias.

        En disco esta el Compose nuevo. Si llega a arrancar, su tarea repone el
        anterior y hace falta otra pasada para aplicarlo.
        """
        antes = await self._huella(app, tag)
        await self._pull(app, tag)
        await self._up(app, tag)
        if await self._compose_cambio(app, tag, antes):
            await self._pull(app, tag)
            await self._up(app, tag)

    @staticmethod
    def _describe(exc: Exception, con_salida: bool = True) -> str:
        if isinstance(exc, CommandError):
            if not con_salida:
                # El Compose de disco puede no ser valido: el error repetiria la
                # linea que falla, y puede llevar un secreto.
                return f"{exc}\n(salida omitida: puede llevar secretos)"
            return f"{exc}\n{_tail(exc.output)}"
        return f"{type(exc).__name__}: {exc}"

    def _log_file(self, app_name: str) -> Path:
        return self._settings.log_dir / f"{app_name}.jsonl"

    def _append_log(self, result: DeployResult) -> None:
        with self._log_file(result.app).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result.as_dict(), ensure_ascii=False) + "\n")

    def attempted_shas(self, app: AppConfig, last: int = 500) -> set[str]:
        """Commits con el despliegue ya decidido, saliera bien o mal.

        El reconciliador (ADR-0011) no toca nada de esta lista: un fallo con
        rollback ya se decidio y se aviso, y repetirlo cada ciclo seria un
        bucle de rollbacks. Un commit que solo ha fallado al descargarse sigue
        abierto hasta MAX_DESCARGAS (HIG-329), aunque ya corra sin los cambios
        de su Compose (HIG-330).
        """
        intentos = self._intentos(app, last)
        return {
            sha for sha, descargas in intentos.items()
            if descargas is None or descargas.veces >= MAX_DESCARGAS
        }

    def failed_pulls(self, app: AppConfig, last: int = 500) -> dict[str, Descargas]:
        """Commits que solo han fallado al descargarse."""
        return {sha: d for sha, d in self._intentos(app, last).items() if d is not None}

    def _a_medias(self, app: AppConfig) -> str | None:
        """La version que dejo a medias el ultimo despliegue, si fue asi.

        Cada descarga fallida arrastra el dato, asi que basta la ultima linea. Un
        estado posterior a ella es una alineacion a mano, y manda.
        """
        try:
            ultima = json.loads(self._log_file(app.name).read_text(encoding="utf-8").splitlines()[-1])
            a_medias = ultima.get("partial_tag")
            alineado = self.read_state(app).get("updated_at")
            if a_medias and alineado and (
                datetime.fromisoformat(alineado) > datetime.fromisoformat(ultima["started_at"])
            ):
                return None
            return a_medias
        except (OSError, IndexError, KeyError, TypeError, ValueError, AttributeError):
            return None

    def _intentos(self, app: AppConfig, last: int) -> dict[str, Descargas | None]:
        """Por commit, sus descargas fallidas; None si se llego a desplegar.

        Se lee del historico en disco, no de la memoria, porque tiene que
        sobrevivir a los reinicios del servicio. Una linea sin `pull_failed`,
        anterior a HIG-329, cuenta como despliegue decidido.
        """
        path = self._log_file(app.name)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-last:]
        except OSError:
            return {}
        intentos: dict[str, Descargas | None] = {}
        for line in lines:
            try:
                entrada = json.loads(line)
                sha, sin_descargar = entrada.get("sha"), entrada.get("pull_failed") is True
            except (json.JSONDecodeError, AttributeError):
                continue
            if not sha:
                continue
            previas = intentos.get(str(sha), Descargas(0, ""))
            intentos[str(sha)] = (
                Descargas(previas.veces + 1, str(entrada.get("started_at") or ""))
                if sin_descargar and previas is not None else None
            )
        return intentos
