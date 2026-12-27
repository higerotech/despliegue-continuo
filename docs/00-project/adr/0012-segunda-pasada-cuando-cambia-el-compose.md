# ADR-0012: Un despliegue que cambia su propio Compose se aplica dos veces

* **Estado:** accepted
* **Fecha:** 2026-12-27
* **Decisores:** Jeremi Alcala
* **Fase AI-DLC:** 02-design
* **Versión:** 1.0.0
* **ID:** ADR-0012
* **Supersede / Superseded-by:** complementa a ADR-0011 (el reconciliador y las descargas fallidas)
* **Controles OWASP afectados:** A08 (integridad de software y datos), A09 (registro y monitorización)

## Contexto

Origina: RF05 y RF10, HIG-330. En Yggdrasil, una tarea del propio Compose (`sync-host`) pone el repositorio en el
commit que se despliega. Lo hace durante el `up -d`, que ya había leído el Compose anterior. Un servicio, una red o un
límite nuevos no se aplican hasta el despliegue siguiente.

Yggdrasil lo compensaba relanzando su workflow, para que hubiera dos despliegues del mismo commit. Eso solo funciona si
llegan los dos webhooks. Desde noviembre llegan al receptor de otro servidor, y midgard despliega por el reconciliador,
que ve las dos ejecuciones como un commit y despliega una vez. Las tres versiones con cambios en el Compose desde
entonces quedaron a medias, con el despliegue dado por bueno y sin aviso.

La vuelta atrás tenía el mismo defecto: la versión anterior se quedaba con el Compose de la nueva.

## Decisión

**El receptor compara la configuración del Compose antes y después del `up`. Si cambió, repite `pull` y `up` una vez.**

- Se compara un resumen SHA-256 de `docker compose config`, que resuelve los `include` y las variables. Un comentario no
  cuenta; un cambio en el `.env`, sí. Los avisos de Compose llevan la hora y se descartan.
- Hay **una** segunda pasada como máximo. Si el Compose vuelve a cambiar, no se persigue.
- El healthcheck va al final: la versión nueva puede necesitar su Compose para estar sana.
- Vale para todas las apps. Con el mismo Compose no hay ningún `pull` ni `up` de más.

**Antes de desplegar, el receptor guarda en memoria la configuración con la que corre la versión anterior.** La vuelta
atrás levanta esa copia con `docker compose -f -`, y no el Compose de disco, que ya es el nuevo. Con el de disco, un
servicio nuevo que no arranca impediría también volver, y dejaría paradas las apps que funcionaban. Si el `pull` de la
vuelta atrás falla se sigue con el `up`: las imágenes anteriores corrían hace un momento.

**Si la segunda pasada falla:**

| Qué falla | Qué se hace |
|---|---|
| La descarga, y lo que corre está sano | Se queda la versión nueva sin los cambios de su Compose. `pull_failed` y `partial_tag`; el reconciliador lo repite (ADR-0011) |
| La descarga, y lo que corre no está sano | Vuelta atrás |
| El arranque o el healthcheck | Vuelta atrás |
| `config`, porque el Compose nuevo no es válido | Vuelta atrás |

**La configuración no sale de la memoria.** `docker compose config` trae los secretos del `.env` ya resueltos. La copia
de la versión anterior viaja a Compose por la entrada estándar, no se escribe en disco y se olvida al terminar; si queda a
medias, se conserva hasta el despliegue siguiente. Si `config` falla, tampoco se muestra su salida: Compose repite la línea que no entiende.

## Alternativas consideradas

| Opción | Pros | Contras |
|---|---|---|
| **Comparar y repetir dentro del despliegue (elegida)** | No depende de por dónde llegue el evento; arregla también la vuelta atrás; un solo aviso | Tres lecturas de la configuración por despliegue |
| Que el reconciliador distinga dos runs del mismo commit | Cambio pequeño | Rompe su invariante de no repetir lo decidido; no arregla la vuelta atrás |
| Llevar los webhooks también a midgard | Recupera lo que había | Otra pieza de red; un webhook perdido vuelve a dejarlo a medias |
| Volver atrás con el Compose de disco y dos pasadas | No guarda nada | Un servicio nuevo que no arranca bloquea también la vuelta atrás (reproducido en la revisión) |
| Actualizar el repositorio antes del `up` | Una sola pasada | El receptor tendría que conocer el repositorio de cada app |

## Consecuencias

- Positivas: un cambio en el Compose entra con su versión. Los workflows no necesitan relanzarse.
- Positivas: se puede volver aunque el Compose nuevo no sea válido o traiga un servicio que no arranca.
- Negativas: si el receptor se reinicia con un despliegue a medias, pierde la copia. La vuelta atrás usa entonces el
  Compose de disco, y no puede completarse si ese Compose no arranca con la versión anterior. Se avisa de que no se pudo.
- Límite: la copia sale del Compose que había en disco al empezar. Si el receptor murió a mitad de un despliegue, ese ya
  es el nuevo: se vuelve a la versión anterior, pero un servicio añadido sigue corriendo hasta el despliegue siguiente.
- Límite: si ningún servicio espera a la tarea que cambia el Compose (`service_completed_successfully`), `up -d` puede
  volver antes de que el fichero cambie, y la comparación no lo ve.
- Límite: con `services:` en el inventario, `pull` no baja los servicios que no estén en la lista. Los baja el `up`, y un
  corte de red ahí acaba en vuelta atrás y no en reintento.
