"""El despliegue que cambia su propio Compose, contra Docker real — HIG-330.

Reproduce el fallo de Yggdrasil en pequeno: `sync` es una tarea de un solo uso
que, durante el `up -d`, sustituye el Compose por el del commit que se despliega.
Ese `up -d` ya habia leido el anterior, asi que un servicio nuevo no arrancaba.

`api` espera a que `sync` termine (`service_completed_successfully`), como en
Yggdrasil: es lo que hace que `up -d` no vuelva antes de que el fichero cambie.

`api` usa ademas una variable sin definir, a proposito: Compose avisa de ella en
cada lectura con la hora puesta, y eso no es un cambio de la configuracion.

Cada version tiene su Compose en `versiones/<tag>.yml`:

* `sha-vieja` -> solo `api`, sana.
* `sha-nueva` -> `api`, sana, y un servicio mas, `extra`.
* `sha-rota`  -> lo mismo que la nueva, pero `api` termina nada mas arrancar.

Y tres cuyo Compose es lo que falla. Al volver, el del disco sigue siendo ese:

* `sha-comando`  -> `extra` tiene un comando que no existe.
* `sha-propia`   -> ademas, `extra` usa una imagen que no existe con otro tag.
* `sha-invalida` -> Compose no lo entiende.

Necesita un Docker en marcha; si no lo hay, se salta.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from app.config import AppConfig, Settings
from app.deployer import Deployer

# Las mismas bases que test_rollback_e2e.py. No se retiran al terminar: pueden
# ser de otro. Lo que se retira es lo que lleva el nombre unico de esta ejecucion.
BASE_SANA = "traefik/whoami:v1.10"
BASE_ROTA = "alpine:3.20"
REPO_IMAGEN = f"cd-e2e-compose-{uuid.uuid4().hex[:8]}"

SHA_VIEJA, SHA_NUEVA, SHA_ROTA = "vieja", "nueva", "rota"
SHA_COMANDO, SHA_PROPIA, SHA_INVALIDA = "comando", "propia", "invalid"
IMAGENES = {
    SHA_VIEJA: BASE_SANA, SHA_NUEVA: BASE_SANA, SHA_ROTA: BASE_ROTA,
    SHA_COMANDO: BASE_SANA, SHA_PROPIA: BASE_SANA, SHA_INVALIDA: BASE_SANA,
}
# Solo existe con el tag de la version que lo trae.
IMAGEN_PROPIA = f"{REPO_IMAGEN}-extra:sha-{SHA_PROPIA}"

COMPOSE = """\
services:
  sync:
    image: {base}
    pull_policy: never
    network_mode: none
    restart: "no"
    command: ["cp", "/app/versiones/${{IMAGE_TAG:?IMAGE_TAG es obligatorio}}.yml", "/app/docker-compose.yml"]
    volumes:
      - .:/app
  api:
    image: {repo}:${{IMAGE_TAG}}
    pull_policy: never
    environment:
      SIN_DEFINIR: "${{CD_E2E_SIN_DEFINIR}}"
    ports:
      - "127.0.0.1:{puerto}:80"
    depends_on:
      sync:
        condition: service_completed_successfully
"""
EXTRA = """\
  extra:
    image: {base}
    pull_policy: never
    init: true
    command: ["sleep", "600"]
"""
NO_EXISTE = "/no/existe"
# Sin `init`: con el, lo que arranca es tini y el `up` acaba bien.
EXTRA_ROTO = EXTRA.replace('["sleep", "600"]', f'["{NO_EXISTE}"]').replace("    init: true\n", "")
SECRETO = "s3cr3t0-que-compose-repite"
INVALIDO = f'services:\n  api:\n    image: x\n    ports: ["{SECRETO}:80"]\n'


def _correr(*args: str, timeout: int = 300, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout, **extra)


def _hay_docker() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return _correr("docker", "info", timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not _hay_docker(), reason="requiere un Docker en marcha"),
]


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def imagenes():
    try:
        for base in (BASE_SANA, BASE_ROTA):
            if _correr("docker", "image", "inspect", base).returncode != 0:
                assert _correr("docker", "pull", base).returncode == 0, f"no se pudo traer {base}"
        for sha, base in IMAGENES.items():
            assert _correr("docker", "tag", base, f"{REPO_IMAGEN}:sha-{sha}").returncode == 0
        assert _correr("docker", "tag", BASE_ROTA, IMAGEN_PROPIA).returncode == 0
        yield
    finally:
        for sha in IMAGENES:
            _correr("docker", "rmi", f"{REPO_IMAGEN}:sha-{sha}", timeout=120)
        _correr("docker", "rmi", IMAGEN_PROPIA, timeout=120)


class Escenario:
    def __init__(self, raiz: Path) -> None:
        self.proyecto = f"cd-e2e-{uuid.uuid4().hex[:8]}"
        self.raiz = raiz
        puerto = _puerto_libre()
        solo_api = COMPOSE.format(base=BASE_ROTA, repo=REPO_IMAGEN, puerto=puerto)
        self.compose = {
            SHA_VIEJA: solo_api,
            SHA_NUEVA: solo_api + EXTRA.format(base=BASE_ROTA),
            SHA_ROTA: solo_api + EXTRA.format(base=BASE_ROTA),
            SHA_COMANDO: solo_api + EXTRA_ROTO.format(base=BASE_ROTA),
            SHA_PROPIA: solo_api + EXTRA_ROTO.format(base=REPO_IMAGEN + "-extra:${IMAGE_TAG}"),
            SHA_INVALIDA: INVALIDO,
        }
        (raiz / "versiones").mkdir()
        for sha, texto in self.compose.items():
            (raiz / "versiones" / f"sha-{sha}.yml").write_bytes(texto.encode())
        self.app = AppConfig(
            name=self.proyecto,
            repo="higerotech/cd-e2e",
            project_dir=raiz,
            image=REPO_IMAGEN,
            health_url=f"http://127.0.0.1:{puerto}/",
            health_timeout=15,
            health_interval=0.5,
            command_timeout=240,
        )
        self.app.compose_path.write_bytes(self.compose[SHA_VIEJA].encode())
        self.deployer = Deployer(Settings(
            webhook_secret="x" * 40,
            apps_file=raiz / "apps.yml",
            state_dir=raiz / "state",
            log_dir=raiz / "logs",
            docker_host="",  # el Docker del entorno, no el socket-proxy
        ))

    def en_marcha(self, *todos: str) -> dict[str, str]:
        """{servicio: imagen} de los contenedores que corren; con `-a`, de todos."""
        salida = _correr(
            "docker", "ps", *todos, "--filter", f"label=com.docker.compose.project={self.proyecto}",
            "--format", '{{.Label "com.docker.compose.service"}} {{.Image}}', timeout=60,
        )
        assert salida.returncode == 0, salida.stderr
        return dict(linea.split(" ", 1) for linea in salida.stdout.splitlines())

    def compose_en_disco(self) -> str:
        return self.app.compose_path.read_text(encoding="utf-8")

    def responde(self) -> bool:
        try:
            return httpx.get(self.app.health_url, timeout=5.0).status_code == 200
        except httpx.HTTPError:
            return False

    def _restos(self, *tipo: str) -> list[str]:
        filtro = f"label=com.docker.compose.project={self.proyecto}"
        return _correr("docker", *tipo, "-q", "--filter", filtro, timeout=60).stdout.split()

    def derribar(self) -> None:
        """Por etiqueta y no solo con `down`: el Compose en disco puede ser cualquiera."""
        _correr(
            "docker", "compose", "-f", str(self.app.compose_path), "-p", self.proyecto,
            "down", "-v", "--remove-orphans", "-t", "1",
            env={**os.environ, "IMAGE_TAG": f"sha-{SHA_VIEJA}"}, timeout=180,
        )
        for ident in self._restos("ps", "-a"):
            _correr("docker", "rm", "-f", "-v", ident, timeout=60)
        for ident in self._restos("network", "ls"):
            _correr("docker", "network", "rm", ident, timeout=60)
        assert not self._restos("ps", "-a") and not self._restos("network", "ls"), (
            f"quedan restos de {self.proyecto}"
        )


@pytest.fixture
def escenario(tmp_path: Path, imagenes):
    caso = Escenario(tmp_path)
    try:
        yield caso
    finally:
        caso.derribar()


async def test_un_servicio_nuevo_queda_en_marcha_tras_un_solo_despliegue(escenario: Escenario):
    vieja = await escenario.deployer.deploy(escenario.app, SHA_VIEJA)
    assert vieja.ok, vieja.error
    assert set(escenario.en_marcha()) == {"api"}

    nueva = await escenario.deployer.deploy(escenario.app, SHA_NUEVA)

    assert nueva.ok, nueva.error
    # El escenario es el que dice ser: la tarea cambio el Compose durante el `up`.
    assert escenario.compose_en_disco() == escenario.compose[SHA_NUEVA]
    assert escenario.en_marcha() == {
        "api": f"{REPO_IMAGEN}:sha-{SHA_NUEVA}", "extra": BASE_ROTA,
    }
    assert escenario.responde()
    # El Compose de la vieja no cambio en su propio despliegue; el de la nueva, si.
    assert vieja.compose_reapplied is False
    assert nueva.compose_reapplied is True


async def test_la_vuelta_atras_recupera_el_compose_anterior(escenario: Escenario):
    assert (await escenario.deployer.deploy(escenario.app, SHA_VIEJA)).ok

    rota = await escenario.deployer.deploy(escenario.app, SHA_ROTA)

    assert rota.ok is False
    assert rota.rolled_back is True, [f"{p.name}: {p.detail}" for p in rota.steps]
    assert escenario.compose_en_disco() == escenario.compose[SHA_VIEJA]
    # Ni rastro de `extra`: lo que corre es el Compose anterior, no solo su tag.
    assert escenario.en_marcha() == {"api": f"{REPO_IMAGEN}:sha-{SHA_VIEJA}"}
    assert escenario.responde()
    assert escenario.deployer.read_state(escenario.app)["current_tag"] == f"sha-{SHA_VIEJA}"


@pytest.mark.parametrize("sha", [SHA_COMANDO, SHA_PROPIA, SHA_INVALIDA])
async def test_vuelve_aunque_lo_que_falla_sea_el_compose_nuevo(escenario: Escenario, sha):
    """El Compose del disco repetiria el mismo error: no se puede volver con el."""
    assert (await escenario.deployer.deploy(escenario.app, SHA_VIEJA)).ok

    mala = await escenario.deployer.deploy(escenario.app, sha)

    assert mala.ok is False
    if sha != SHA_INVALIDA:
        assert NO_EXISTE in mala.error, "tiene que fallar por el servicio nuevo"
    assert mala.rolled_back is True, [f"{p.name}: {p.detail}" for p in mala.steps]
    assert escenario.responde()
    assert escenario.en_marcha() == {"api": f"{REPO_IMAGEN}:sha-{SHA_VIEJA}"}
    # Ni parado ni en `created`. `sync` si queda, terminado: es de un solo uso.
    assert set(escenario.en_marcha("-a")) == {"api", "sync"}
    assert escenario.compose_en_disco() == escenario.compose[SHA_VIEJA]
    assert escenario.deployer.read_state(escenario.app)["current_tag"] == f"sha-{SHA_VIEJA}"
    # El Compose de la invalida lleva un valor que Compose repite al fallar.
    registro = escenario.raiz / "logs" / f"{escenario.proyecto}.jsonl"
    assert SECRETO not in registro.read_text(encoding="utf-8")
