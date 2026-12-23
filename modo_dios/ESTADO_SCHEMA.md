# Esquema de estado para el RADAR (`modo_dios.snapshot()`)

Un **JSON por snapshot** (un archivo por instante muestreado). `EngineDios.snapshot()` devuelve
exactamente este objeto; el exportador (`modo_dios.estado.exportar_snapshots`) lo valida y lo
escribe en el directorio privado de trabajo (nunca dentro del repo).

Unidades: `t_min` son minutos desde las 00:00 del dia simulado (870 = 14:30; puede pasar de
1440 si el dia se corre hasta la madrugada). `lat`/`lng` son grados decimales o `null`.

## Esquema

```json
{
  "t_min": 870,
  "hora": "14:30",
  "camiones": [
    {"id": "C07", "lat": -33.5, "lng": -70.7, "estado": "en_ruta", "servicio": "S012", "factor": 1.05}
  ],
  "servicios": [
    {"id": "S012", "destino": "CD-x", "lat": -33.4, "lng": -70.6, "ventana": [840, 900],
     "eta_min": 880, "estado": "asignado", "critico": true, "expo": false, "camion": "C07"}
  ],
  "eventos": [
    {"t_min": 870, "tipo": "falla", "objetivo": "C07", "origen": "inyectado"}
  ],
  "pivotes": [
    {"t_min": 875, "servicio": "S012", "de": "C07", "a": "C03"}
  ]
}
```

### `camiones[]`

| campo | tipo | notas |
|---|---|---|
| `id` | string | id local `C01..` (los camiones del mundo se renombran `T01..` -> `C01..`) |
| `lat`, `lng` | number \| null | ver "Coordenadas" |
| `estado` | `en_ruta` \| `en_cd` \| `libre` \| `falla` | `en_ruta`: fase de conduccion (deadhead/carry/retorno); `en_cd`: cualquier permanencia (dwell_P, espera, dwell_D, dwell_R); `libre`: sin servicio actual; `falla`: bloqueado (falla inyectada, no-show, huelga o ausente) |
| `servicio` | string \| null | servicio principal en curso, o el primero de su cola si esta libre; `null` si no tiene |
| `factor` | number | factor de rendimiento estable del camion (multiplicador de tiempos, ~1.0) |

### `servicios[]`

Servicios principales conocidos a la hora del snapshot (imp/expo, incluidos los urgentes
inyectados). Los retornos de vacio (hijos automaticos `S###r`) no se exportan.

| campo | tipo | notas |
|---|---|---|
| `id` | string | `S###` o `U###` (urgente inyectado) |
| `destino` | string | nodo de entrega (id local del topo) |
| `lat`, `lng` | number \| null | coordenada del nodo `destino` |
| `ventana` | `[inicio, fin]` | ventana EFECTIVA (puede haberse reprogramado) |
| `eta_min` | number \| null | ETA de llegada al destino; si ya llego es la llegada real; `null` si aun no tiene ETA (pendiente sin asignar) |
| `estado` | `programado` \| `asignado` \| `en_ruta` \| `entregado` \| `atrasado` | `programado`: pendiente sin asignar; `asignado`: en cola de un camion; `en_ruta`: en curso; `atrasado`: no entregado y ya paso el fin de ventana; `entregado`: llego |
| `critico` | bool | atraso critico: proyeccion/llegada > 30 min sobre el fin de ventana (`UMBRAL_CRITICO_MIN`) -> "incendiado" |
| `expo` | bool | true si el movimiento es exportacion/importacion de puerto (ventana inmutable en pivotes) |
| `camion` | string \| null | camion asignado o en curso; `null` si programado |

### `eventos[]`

Caos inyectado por el modo Dios (guion del escenario o comandos del REPL), en orden de
aparicion. `tipo` ∈ `falla`, `atasco`, `no_show`, `huelga`, `corte`, `urgente`, `cierre`;
`objetivo` es el camion, nodo, corredor `A>B`, `ruta` (corte) o destino (urgente);
`origen` = `inyectado`.

### `pivotes[]`

Un elemento por cada cambio aplicado por la politica (historial de `pivot_log`), ordenado por
`t_min`: `{"t_min", "servicio", "de", "a"}`. `de` es el camion del que salio y `a` el camion
destino. Si el cambio fue una **reprogramacion de ventana**, `a` es `null` (no cambia de camion).
Las sugerencias en modo `shadow` no aparecen aqui.

## Coordenadas

Se leen de un CSV privado apuntado por `SOPTRALOC_SIM_COORDS` con columnas
`destino_pseudo, lat, lng, tipo, volumen`. La clave `destino_pseudo` se busca igual al id de
nodo del simulador (destino del servicio o nodo actual/ruta del camion). Reglas:

* Servicio: coordenada de su `destino`.
* Camion en ruta (fase de conduccion): **interpolacion lineal** entre `fase_origen` y
  `fase_destino` segun el progreso `(t - fase_inicio) / (fin_programado - fase_inicio)`.
* Camion detenido: coordenada del nodo actual (`loc`).
* Si falta alguna coordenada (o la variable no esta definida): `lat` y `lng` = `null`.

## Archivos exportados

`exportar_snapshots(snapshots, out_dir, prefijo)` escribe
`<prefijo>_estado_<indice:04d>_t<t_min:04d>.json` (un JSON compacto por snapshot) y devuelve las
rutas. Rechaza un `out_dir` dentro del repo publico. `validar_estado(doc)` devuelve la lista de
errores de esquema (vacia = valido).

## Estado vivo para el RADAR (extension opcional de salida)

`modo_dios.radar.EscritorRadar` publica UN solo `estado.json` actualizado en cada marca de muestreo.
El objeto base de arriba se mantiene byte a byte bajo las mismas seis claves; el archivo vivo agrega
solo dos claves opcionales en el nivel superior, que el RADAR tambien acepta:

* `decisiones[]`: bitacora normalizada de la politica, sin volver a decidir. Cada entrada contiene
  `servicio`, `accion`, `elegido`, `candidatos` (elegido + hasta 3 alternativas), `por_que_no_otros`,
  `costo_cambio`, `restricciones_aplicadas` y el estado de guardas al publicar. El cerebro aporta su
  `bitacora` con puntajes y pesos; greedy aporta ETA/P(en ventana); CP-SAT aporta plan, diff, costo y
  motivos de congelado. Si una politica no conserva un ranking (p. ej. el solver CP-SAT), se muestra
  esa limitacion y nunca se inventan candidatos.
* `restricciones`: EXPO inmutable, congelado de 45 min cuando aplica al autopivot CP-SAT, cooldown de
  15 min, maximo de 2 re-pivotes, anti-loop A->B->A y costo de cambio declarado por la politica.

La escritura es atomica (`*.json.parcial` + `replace`), fuera del repo, directorio 700 y archivo 600.
La ruta se usa directamente como `SOPTRALOC_RADAR_ESTADO_JSON` y la vista con `fuente=archivo`.

```bash
python -m modo_dios --escenario dia_normal --politica greedy --hasta 18:00 \
  --paso 5 --radar-estado <RUTA_PRIVADA>/estado.json
```

Las politicas `planner` y `cerebro` reutilizan los enchufes ya existentes. La segunda exige el paquete
del cerebro, `SOPTRALOC_CEREBRO_DEMO=on` y `SOPTRALOC_CEREBRO_PESOS=<RUTA_PRIVADA>/pesos.json`; no se
auto-habilita ni cambia el motor de decision del despliegue.
