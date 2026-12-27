# Changelog

Todos los cambios notables de este proyecto se documentan en este archivo.

El formato está basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/),
y este proyecto se adhiere a [Versionado Semántico](https://semver.org/lang/es/).

Convención de corte por gate: Gate 0 → `0.1.0`, Gate 1 → `0.2.0`, Gate 2 → `0.3.0`,
Gate 3 → `0.4.0`, Gate 4 → `0.5.0`, Gate 5 → `1.0.0`.

> **Esta convención dejó de cumplirse en `0.3.0`.** Las versiones `0.3.0` y `0.4.0` se cortaron
> para marcar *documentación de fase entregada* con sus gates aún abiertos, así que el mapeo
> gate → versión ya no es 1:1. A partir de aquí manda el contenido de cada versión, no la
> aritmética de la tabla: `0.5.0` cierra el **Gate 2**, no el Gate 4.

> **Nota sobre los cuatro primeros cortes.** El código se implementó y verificó **antes** de
> aplicar AI-DLC (ADR-0001), así que las cuatro versiones se cortan en la misma fecha con
> evidencia que ya existía: no hubo cuatro ciclos sucesivos y simular que los hubo falsearía el
> registro.
>
> **Importante:** una versión cortada marca *documentación de fase entregada*, no
> *gate superado*. Cuando se cortaron `0.3.0` y `0.4.0`, los Gates 2 y 3 seguían abiertos y así
> quedó escrito en sus entradas. **El Gate 2 se superó después, en `0.5.0`; el Gate 3 sigue
> abierto.** Estado vigente de cada uno en `.ai-dlc/gates/`.

## [Unreleased]

### Corregido

- **Un cambio en el Compose se quedaba sin aplicar hasta la versión siguiente** (HIG-330, ADR-0012). Si una tarea del
  propio Compose actualiza el repositorio, el `up` ya había leído el fichero anterior. Ahora el receptor compara la
  configuración antes y después, y si cambió la aplica otra vez, una como máximo. Si la segunda pasada no puede
  descargar, sigue la versión nueva y el reconciliador lo repite; si arranca mal, se vuelve a la anterior. El histórico y
  `/status` llevan `compose_reapplied`, `partial_tag` y `compose_unreadable`.
- **La vuelta atrás usaba el Compose de la versión que había fallado** (HIG-330, ADR-0012). Ahora usa la configuración
  anterior, guardada en memoria antes de desplegar.
- **Un corte de red al descargar las imágenes dejaba una release sin desplegar** (HIG-329,
  ADR-0011). El `pull` se intentaba una vez y el reconciliador no repite un commit ya intentado,
  así que un corte de segundos obligaba a desplegar a mano. Ahora el `pull` se repite a los 10 y a
  los 30 s, y si no basta el reconciliador vuelve a desplegar, hasta 5 veces. Un fallo de descarga
  ya no intenta un rollback, porque no llegó a tocar nada, y el aviso lo dice en vez de alarmar
  con una caída. Se avisa en el primer fallo y al rendirse. El histórico y `/status` llevan
  `pull_failed` y `will_retry`. Los fallos de arranque y de healthcheck se comportan igual.

- **El reconciliador no veía los builds de un monorepo con workflows programados** (ADR-0011).
  Pedía los 100 últimos runs correctos de la rama del repo entero. En `ves-market-watch` esos
  100 eran del sondeo externo (cada 15 min) y del E2E, así que las 6 apps de midgard salían
  siempre «sin runs correctos recientes» y ninguna se habría recuperado. En modo observar no se
  notaba: el webhook seguía llegando. Ahora consulta los runs de cada workflow por su id. La
  lista de workflows del repo se pide una vez y solo se repite si falta un nombre. Con los datos
  reales del 2026-11-02 encuentra el build vigente de las 6 apps, el mismo que corre en midgard.

### Añadido

- **Reconciliador de entregas perdidas** (ADR-0011). GitHub **no reintenta** una entrega de
  webhook fallida, y el diseño suponía que sí. El 2026-10-23, 19 entregas de un repo murieron
  por timeout mientras una WAN del servidor entraba y salía del balanceo. Una era el
  `completed` de un build correcto, que nunca se desplegó, y nadie se enteró. Ahora el
  receptor consulta cada `RECONCILE_INTERVAL` segundos el último run correcto del workflow de
  cada app y encola lo que falte. Solo recupera lo que el receptor no vio: un commit que ya se
  intentó (incluido un rollback), uno en cola o uno alineado a mano después del run no se tocan.
  El run pasa por el mismo filtro que un webhook. Es opt-in (`RECONCILE_INTERVAL=0` por
  defecto), tiene un modo observar (`RECONCILE_DRY_RUN`) y publica sus decisiones en `/status`.
  Para repos privados acepta un token de solo lectura (`RECONCILE_TOKEN`, Actions: read).

- **Un repositorio puede declarar varias apps** (ADR-0010). El inventario se indexaba por
  `repo` y rechazaba un repo repetido, así que un monorepo con seis servicios solo podía
  desplegar uno. Ahora se indexa por `name`, y cuando un repo declara varias apps el nombre del
  workflow elige cuál se despliega. Las condiciones —todas `workflow_run`, todas con
  `workflow`, ninguno repetido— se comprueban al cargar: un inventario ambiguo no arranca ni
  se recarga. Para un repo con una sola app no cambia nada.

### Corregido

- **El log publicaba la URL del canal de avisos.** httpx registraba en `INFO` cada petición con
  su URL completa, y la de ntfy lleva el tema, que hace de contraseña. Las peticiones de httpx
  pasan a `WARNING`, y el aviso enviado se registra sin URL. Con el reconciliador, además, cada
  consulta a la API habría añadido una línea al journal.

- **Dos textos afirmaban que GitHub reintenta las entregas fallidas**: el docstring de
  `DeliveryCache` y el contrato de errores. No lo hace. Corregido junto con ADR-0011.

- **La documentación decía que ntfy entiende el campo `text` del aviso, y no es así.** Con la
  URL de un tema a secas, ntfy publica el JSON entero como mensaje. El runbook explica ahora la
  plantilla que hace falta en `NOTIFY_URL`, verificada contra ntfy.sh con un despliegue fallido
  de verdad. El código no cambia.

- La `Documentation=` de `cd-receiver.service` apuntaba a `github.com/jeremialcala/despliegue-continuo`,
  que no existe: el repositorio es `higerotech/despliegue-continuo`. Quien hiciera
  `systemctl status cd-receiver` para diagnosticar se encontraba un enlace roto justo cuando lo
  necesitaba.

- **El socket-proxy quedaba permanentemente roto tras cada reinicio de dockerd, en silencio.**
  El contenedor hace bind-mount de `/var/run/docker.sock`, que es un **fichero**. Cuando dockerd
  reinicia lo recrea con un inodo nuevo, pero el bind-mount del contenedor sigue apuntando al
  viejo. Y con `"live-restore": true` en `daemon.json` los contenedores **sobreviven** al reinicio
  del daemon, así que nada los recrea: HAProxy se queda sin backend y responde `503 Service
  Unavailable` a todo, indefinidamente.

  Ocurrió en midgard: dockerd reinició el 2026-09-16 a las 14:31 UTC y el proxy, arrancado a las
  14:27, se quedó con el socket viejo. **El despliegue continuo estuvo muerto 30 horas sin que
  nadie lo notara**, porque en ese tiempo no hubo despliegues. Se descubrió el 2026-09-17 al
  desplegar una versión nueva: `docker compose pull fallo con codigo 1`, y detrás el 503.

  Se añade `deploy/cd-socket-proxy.service`, una unidad `PartOf=docker.service` que recrea el
  contenedor (`up -d --force-recreate`) cada vez que el daemon reinicia. `--force-recreate` es el
  núcleo del arreglo: sin él, `up -d` ve el contenedor corriendo y no lo toca. `install.sh` pasa a
  instalar y habilitar esa unidad en lugar de lanzar un `up -d` suelto.

### Añadido

- **Healthcheck en el socket-proxy.** El fallo anterior era invisible: el contenedor figuraba `Up`
  mientras devolvía 503 a todo. Ahora `docker ps` lo marca `unhealthy`. Docker no reinicia por su
  cuenta un contenedor unhealthy —de recrearlo se encarga la unidad—, pero el estado deja de ser
  mentira.
- **`name: cd-socket-proxy` en el compose.** Sin él, un `docker compose` lanzado desde
  `/srv/infra/socket-proxy/` deduce el nombre del proyecto del directorio (`socket-proxy`) y crea
  uno distinto que choca contra el `container_name`: *"Conflict. The container name
  /cd-socket-proxy is already in use"*. `install.sh` ya pasaba `-p cd-socket-proxy`, pero cualquier
  invocación manual fallaba.


- **Aplicación canario** (`deploy/canary/docker-compose.yml` + `config/apps.canary.yml`) para
  validar una instalación nueva. Su disparador es el propio repositorio del receptor y su
  imagen es pública con tag fijo, de modo que **solo puede fallar por la tubería**, nunca por
  el código de una aplicación. Separa "el CD está roto" de "mi app está rota", que es lo que
  más cuesta distinguir el primer día.
  Verificado en local con el `Deployer` real: despliegue y healthcheck `200` en 2,6 s.
- Sección de primera instalación en el runbook, con el canario como paso previo a dar de alta
  cualquier app real.

**Para cerrar el Gate 3, que sigue abierto:**

- Matriz OWASP ejecutada de forma sistemática.
- **D-06**: mutation testing sistemático (`mutmut`), objetivo ≥ 60 %.
- **D-07**: pruebas de contrato del OpenAPI frente a la implementación.
- DAST — de valor marginal bajo para 4 endpoints sin sesiones ni base de datos, pero es
  criterio del gate.

**Para el Gate 4 (despliegue):**

- **DS-02**: rotación del `.jsonl` de despliegues.
- **DS-03**: notificación del resultado del despliegue a un canal externo — hoy un despliegue
  fallido no se comunica a GitHub ni a ningún sitio.
- **DS-06**: decidir si `health_url` pasa a ser obligatoria en `config.load_apps`.
- Política de retención de imágenes en GHCR.

### Seguridad

- El error de un despliegue ya no repite la línea de un Compose que no es válido, que podía llevar un secreto (HIG-330).

## [0.5.0] - 2026-08-30

Cierre de **Gate 2 (implementación)**, el primero que se supera con los cinco criterios
cumplidos: SAST, SCA, cobertura medida, sin secretos y **dual review completo**. La mitad
humana la aportó la revisión del PR #3; hasta entonces el gate se mantuvo deliberadamente
abierto en lugar de darse por bueno a sí mismo.

### Añadido

- **Prueba de extremo a extremo del rollback contra Docker real** (`test_rollback_e2e.py`,
  6 pruebas): cierra la deuda **D-01**, que era la única que protegía un requisito crítico.
  RF05 pasa de estar verificado a mano a tener cobertura automática del ciclo completo
  `pull` → `up -d` → healthcheck → vuelta al tag anterior.
  El escenario usa dos tags locales sobre un mismo repositorio de imagen (`traefik/whoami`
  que sirve HTTP, `alpine` que arranca y muere) con `pull_policy: never`, de modo que
  `docker compose pull` no va al registro.
- **Validación por mutación del camino crítico**: al desactivar la condición de rollback en
  `deployer.deploy`, 2 pruebas fallan. Una prueba que pasa solo vale si falla cuando el
  código se rompe.
- Marcador `docker` en `pytest.ini`: las e2e se saltan solas si no hay daemon, así que
  `pytest -m "not docker"` sigue siendo útil en una máquina sin Docker.
- CI dividido en cuatro jobs: `test` (rápidas + umbral de cobertura), `test-e2e` (ciclo contra
  Docker), `sast` y `sca`, para que un fallo trivial no tarde tres minutos en aparecer.
- **32 pruebas rápidas nuevas** que cierran cuatro deudas de una vez:
  - `test_deployer.py` (13): bordes que las e2e no tocan — falta el compose, sin `health_url`,
    `pull` fallido, healthcheck agotado, rollback que también falla, estado corrupto,
    escritura atómica. Cierra **D-02**.
  - `test_queue.py` (9): demuestra que la misma aplicación **se serializa** (RNF04) y que
    aplicaciones distintas avanzan en paralelo; histórico acotado; un deployer que revienta no
    mata al worker. Cierra **D-03**.
  - `test_admin.py` (10): `/status` y `/reload` con y sin autorización, que un inventario roto
    no tumba el vigente, cuerpo excesivo y JSON inválido.
- **Cobertura de rama medida y con umbral**: **93,47 %**, `--cov-fail-under=80` en CI. Se mide
  solo con las pruebas rápidas: una puerta que dependa de tener Docker sería frágil.
  Cierra **D-05**.

### Corregido

- **El teardown de las pruebas e2e no derribaba nada y lo hacía en silencio.** Ejecutaba
  `docker compose down` sin `IMAGE_TAG`, y como el compose de prueba usa `${IMAGE_TAG:?}`,
  compose ni siquiera parseaba el fichero; el código de salida no se comprobaba. Cada
  ejecución dejaba un contenedor vivo reteniendo su red, hasta agotar los rangos del daemon
  (`all predefined address pools have been fully subnetted`) y romper pruebas sin relación.
  Ahora se pasa la variable, se comprueba el resultado, hay una limpieza forzada de respaldo
  y un aviso visible si hizo falta usarla.

### Cambiado

- `deployer._run` solo impone `DOCKER_HOST` **si `docker_host` tiene valor**. Un valor vacío
  es ahora una renuncia explícita que deja el destino al cliente del entorno; lo usan las
  pruebas de integración. En producción el valor por defecto sigue siendo el socket-proxy, y
  una prueba lo fija (`test_un_docker_host_vacio_solo_ocurre_si_se_pide_expresamente`).

### Seguridad

- **SAST con `bandit`** en CI (job `sast`): **0 hallazgos** en 645 líneas, en ninguna severidad.
- **SCA con `pip-audit`** sobre las dependencias de producción (job `sca`): sin
  vulnerabilidades conocidas. Se auditan las de producción y no el entorno de desarrollo,
  porque una CVE en `pytest` no llega nunca al servidor.
- **SBOM CycloneDX 1.6** generado en cada ejecución y archivado como artefacto (90 días). No
  se versiona: cambia con cada actualización de dependencias y solo generaría ruido en el diff.
  Cierra la deuda de seguridad **DS-05**.

### Deuda nueva

- **D-06**: mutation testing sistemático (`mutmut`). La mutación del rollback se hizo a mano.
- **D-07**: pruebas de contrato. Nada valida hoy el OpenAPI de `interfaces-contract.md` frente
  a la implementación real.
## [0.4.0] - 2026-08-30

Documentación de la **fase 04 (pruebas)**. **Gate 3 NO superado**: faltan pruebas de contrato y
e2e, matriz OWASP ejecutada, DAST, prueba de carga y mutation testing.

### Añadido

- `docs/04-testing/test-strategy.md`: reparto de las 52 pruebas, trazabilidad
  requisito → prueba con `requirementDiagram`, cobertura de las transiciones del
  `stateDiagram-v2` de arquitectura, y registro de las verificaciones manuales ejecutadas
  contra Docker 29.5.2.
- Registro explícito de cinco deudas de prueba (D-01 a D-05), con **D-01** (rollback sin prueba
  automática) señalada como la única que protege un requisito crítico.

## [0.3.0] - 2026-08-30

Documentación de la **fase 03 (implementación)**. El receptor queda documentado como operable.
**Gate 2 NO superado**: faltan SAST, SCA/SBOM, medición de cobertura y la revisión humana del
código.

### Añadido

- `docs/03-implementation/deployment-runbook.md`: instalación, alta de aplicaciones,
  diagnóstico por respuesta del webhook, rotación del secreto (DS-04) y verificación de
  invariantes de seguridad.
- `docs/03-implementation/repo-history.md`: grafo y bitácora **derivados del historial real**
  del repositorio con `gitgraph_from_log.py`.

### Corregido

- `config._env_int` leía de `os.environ` en lugar del diccionario `env` recibido por
  `load_settings`, lo que dejaba inerte el punto de inyección para todos los ajustes enteros.
  Lo detectó una prueba nueva (`test_rechaza_un_puerto_no_numerico`).

## [0.2.0] - 2026-08-30

Cierre de **Gate 1 (diseño)**. Threat model formal y las siete decisiones de arquitectura.

### Añadido

- `docs/02-design/architecture.md` con C4 Container, C4 Component, secuencia del flujo crítico,
  ciclo de vida del despliegue y modelo de datos del dominio.
- `docs/02-design/threat-model.md`: STRIDE sobre cinco fronteras de confianza, DREAD de doce
  amenazas y seis deudas de seguridad reconocidas.
- `docs/02-design/interfaces-contract.md`: OpenAPI 3.1 del receptor, esquema de `apps.yml` y
  las tres obligaciones del repositorio de cada aplicación.
- ADR-0002 a ADR-0008, incluida la **ADR-0006 de placement** con matriz PxD por componente y
  precios verificados con fuente y fecha.

### Cambiado

- **El acceso a Docker deja de hacerse por el grupo `docker` y pasa por un socket-proxy con la
  API recortada** (ADR-0005). El usuario `deploy` sale del grupo `docker` y el instalador lo
  retira si lo encuentra. Verificado contra Docker 29.5.2: `pull`, `up -d` y el recreado con
  otro tag funcionan; `exec` y `system` devuelven `403`.
  La ADR documenta de forma explícita que esto **reduce pero no elimina** la equivalencia a
  root, porque `POST /containers/create` sigue siendo necesario para desplegar.
- La numeración OWASP de las ADRs se alineó con **Top 10:2025** (`.ai-dlc/owasp-mapping.md`),
  donde inyección es A05 y diseño inseguro A06.

### Seguridad

- Nuevo ajuste `DOCKER_HOST`, con `tcp://127.0.0.1:2375` por defecto: el receptor **nunca**
  apunta al socket crudo salvo que se le indique de forma explícita.

## [0.1.0] - 2026-08-30

Cierre de **Gate 0 (requisitos)**. Adopción retroactiva de AI-DLC sobre un sistema ya
implementado.

### Añadido

- `docs/00-project/charter.md` con el mapa mental del alcance y las métricas de éxito.
- `docs/00-project/glossary.md`: lenguaje ubicuo de los tres contextos acotados, incluida la
  tabla de divergencias con el vocabulario de GitHub.
- `docs/00-project/data-classification.md`, con las tres reglas que impone que el repositorio
  sea público.
- `docs/01-requirements/despliegue-continuo-webhook.md`: 8 requisitos funcionales, 4 no
  funcionales, 6 de seguridad, **nueve escenarios de abuso** y la evaluación DREAD inicial.
- ADR-0001, que deja constancia de que la adopción es retroactiva y por qué no se simula lo
  contrario.
- Estructura `.ai-dlc/` con los seis gates y las plantillas.

[Unreleased]: https://github.com/higerotech/despliegue-continuo/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/higerotech/despliegue-continuo/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/higerotech/despliegue-continuo/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/higerotech/despliegue-continuo/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/higerotech/despliegue-continuo/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/higerotech/despliegue-continuo/releases/tag/v0.1.0
