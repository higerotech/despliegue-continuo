"""Carga de configuracion: ajustes del receptor (env) e inventario de apps (YAML)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigError(RuntimeError):
    """La configuracion es invalida y el receptor no debe arrancar."""


@dataclass(frozen=True)
class AppConfig:
    """Una aplicacion desplegable. Se declara en config/apps.yml."""

    name: str
    repo: str
    project_dir: Path
    image: str
    branch: str = "main"
    event: str = "workflow_run"
    workflow: str | None = None
    compose_file: str = "docker-compose.yml"
    tag_template: str = "sha-{short_sha}"
    services: list[str] = field(default_factory=list)
    health_url: str | None = None
    health_timeout: int = 90
    health_interval: float = 3.0
    rollback: bool = True
    command_timeout: int = 600

    def tag_for(self, sha: str) -> str:
        return self.tag_template.format(sha=sha, short_sha=sha[:7])

    @property
    def compose_path(self) -> Path:
        return self.project_dir / self.compose_file


def reconciliable(app: AppConfig) -> bool:
    """Solo apps que esperan un workflow con nombre (ADR-0011).

    Una app `push` no tiene run que consultar, y una `workflow_run` sin
    `workflow` aceptaria cualquier workflow correcto del repo: reconciliarla
    desplegaria con el primero que pasara, sea o no un build.
    """
    return app.event == "workflow_run" and bool(app.workflow)


@dataclass(frozen=True)
class Settings:
    """Ajustes del proceso receptor. Todo viene del entorno."""

    webhook_secret: str
    apps_file: Path
    state_dir: Path
    log_dir: Path
    host: str = "127.0.0.1"
    port: int = 9000
    docker_host: str = "tcp://127.0.0.1:2375"  # socket-proxy, no el socket crudo
    max_body_bytes: int = 1_048_576
    delivery_cache_size: int = 1024
    history_size: int = 50
    # Canal de avisos (DS-03). Vacio = desactivado, que es el defecto: el
    # receptor tiene que funcionar sin depender de un servicio externo.
    notify_url: str = ""
    notify_on: str = "failure"
    notify_timeout: float = 5.0
    # Reconciliador (ADR-0011). Intervalo 0 = desactivado, que es el defecto
    # por la misma razon que el canal de avisos.
    reconcile_interval: int = 0
    reconcile_grace: int = 120
    reconcile_dry_run: bool = False
    reconcile_token: str = ""
    reconcile_api_url: str = "https://api.github.com"


_TRUE = {"1", "true", "yes", "si", "on"}
_FALSE = {"", "0", "false", "no", "off"}


def _env_bool(env: dict[str, str], name: str) -> bool:
    raw = env.get(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} debe ser true o false, recibido {raw!r}")


def _env_int(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} debe ser un entero, recibido {raw!r}") from exc


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)

    secret = env.get("WEBHOOK_SECRET", "").strip()
    if not secret:
        raise ConfigError(
            "WEBHOOK_SECRET no esta definido. Genera uno con "
            "`openssl rand -hex 32` y registralo tambien en GitHub."
        )
    if len(secret) < 32:
        raise ConfigError("WEBHOOK_SECRET debe tener al menos 32 caracteres.")

    reconcile_interval = _env_int(env, "RECONCILE_INTERVAL", 0)
    # Por debajo de un minuto no se gana nada: el margen de gracia ya retrasa
    # cada recuperacion dos minutos, y sin token el limite es de 60 consultas/h.
    if reconcile_interval and reconcile_interval < 60:
        raise ConfigError("RECONCILE_INTERVAL debe ser 0 (desactivado) o al menos 60 segundos.")
    reconcile_grace = _env_int(env, "RECONCILE_GRACE", 120)
    if reconcile_grace < 0:
        raise ConfigError("RECONCILE_GRACE no puede ser negativo.")

    return Settings(
        webhook_secret=secret,
        apps_file=Path(env.get("APPS_FILE", "/etc/cd-receiver/apps.yml")),
        state_dir=Path(env.get("STATE_DIR", "/var/lib/cd-receiver")),
        log_dir=Path(env.get("LOG_DIR", "/var/log/cd-receiver")),
        host=env.get("BIND_HOST", "127.0.0.1"),
        port=_env_int(env, "BIND_PORT", 9000),
        docker_host=env.get("DOCKER_HOST", "tcp://127.0.0.1:2375"),
        max_body_bytes=_env_int(env, "MAX_BODY_BYTES", 1_048_576),
        delivery_cache_size=_env_int(env, "DELIVERY_CACHE_SIZE", 1024),
        history_size=_env_int(env, "HISTORY_SIZE", 50),
        notify_url=env.get("NOTIFY_URL", "").strip(),
        notify_on=env.get("NOTIFY_ON", "failure").strip().lower(),
        notify_timeout=float(env.get("NOTIFY_TIMEOUT", "5") or 5),
        reconcile_interval=reconcile_interval,
        reconcile_grace=reconcile_grace,
        reconcile_dry_run=_env_bool(env, "RECONCILE_DRY_RUN"),
        reconcile_token=env.get("RECONCILE_TOKEN", "").strip(),
        reconcile_api_url=(
            env.get("RECONCILE_API_URL", "").strip() or "https://api.github.com"
        ).rstrip("/"),
    )


_REQUIRED_APP_KEYS = ("name", "repo", "project_dir", "image")
_ALLOWED_EVENTS = ("push", "workflow_run")


def load_apps(path: Path) -> dict[str, AppConfig]:
    """Lee apps.yml y devuelve las apps indexadas por `name`.

    Solo se despliega lo que aparece aqui: el inventario ES la allowlist.

    Un repositorio puede declarar varias apps (ADR-0010), pero un evento nunca
    puede corresponder a mas de una: si comparten repo, todas escuchan
    `workflow_run` y cada una nombra un workflow distinto. Se comprueba al
    cargar y no al recibir el webhook, para que un inventario ambiguo impida
    arrancar en vez de desplegar la app equivocada.
    """
    if not path.exists():
        raise ConfigError(f"No existe el inventario de apps: {path}")

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = data.get("apps")
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f"{path} debe contener una lista no vacia bajo la clave `apps`.")

    apps: dict[str, AppConfig] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"apps[{index}] debe ser un mapa.")
        missing = [key for key in _REQUIRED_APP_KEYS if not entry.get(key)]
        if missing:
            raise ConfigError(f"apps[{index}] no define: {', '.join(missing)}")

        event = str(entry.get("event", "workflow_run"))
        if event not in _ALLOWED_EVENTS:
            raise ConfigError(
                f"apps[{index}].event={event!r} no soportado; usa uno de {_ALLOWED_EVENTS}."
            )

        app = AppConfig(
            name=str(entry["name"]),
            repo=str(entry["repo"]).lower(),
            project_dir=Path(str(entry["project_dir"])).expanduser(),
            image=str(entry["image"]),
            branch=str(entry.get("branch", "main")),
            event=event,
            workflow=entry.get("workflow"),
            compose_file=str(entry.get("compose_file", "docker-compose.yml")),
            tag_template=str(entry.get("tag_template", "sha-{short_sha}")),
            services=[str(item) for item in entry.get("services", [])],
            health_url=entry.get("health_url"),
            health_timeout=int(entry.get("health_timeout", 90)),
            health_interval=float(entry.get("health_interval", 3.0)),
            rollback=bool(entry.get("rollback", True)),
            command_timeout=int(entry.get("command_timeout", 600)),
        )
        # `name` es el proyecto compose, el fichero de estado y la cola: dos
        # apps con el mismo nombre se pisarian las tres cosas.
        if app.name in apps:
            raise ConfigError(f"La app {app.name} esta declarada dos veces en {path}.")
        apps[app.name] = app

    _check_one_app_per_event(apps, path)
    return apps


def _check_one_app_per_event(apps: dict[str, AppConfig], path: Path) -> None:
    """Falla si un mismo evento de un repo pudiera corresponder a dos apps."""
    by_repo: dict[str, list[AppConfig]] = {}
    for app in apps.values():
        by_repo.setdefault(app.repo, []).append(app)

    for repo, group in by_repo.items():
        if len(group) == 1:
            continue
        names = ", ".join(sorted(app.name for app in group))
        # Una app `push`, o una `workflow_run` sin `workflow`, acepta cualquier
        # evento de su tipo: junto a otra app del mismo repo seria ambigua.
        if any(app.event != "workflow_run" or not app.workflow for app in group):
            raise ConfigError(
                f"El repo {repo} declara varias apps ({names}) en {path}: todas deben "
                "usar event workflow_run y definir `workflow`."
            )
        workflows = [str(app.workflow) for app in group]
        repeated = sorted({w for w in workflows if workflows.count(w) > 1})
        if repeated:
            raise ConfigError(
                f"El repo {repo} declara el workflow {', '.join(repeated)} dos veces "
                f"en {path}: cada app del repo necesita un workflow distinto."
            )
