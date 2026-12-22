# Panel de observación de simulación (Fase 1)

**Esto es una SIMULACIÓN.** El artefacto `estado_dia.js` declara `es_simulacion: true` y el HTML se
autodestruye si ese flag no es `true` literal: el panel **nunca** muestra operación real. Todos los
identificadores son seudónimos del generador sintético (`S###` servicios, `T##` camiones, `C##`
centros de distribución, `CNT-…` contenedores hasheados): no hay nombres, direcciones ni patentes
reales que ocultar porque nunca entran. El guard `sim/tests/test_panel_pii.py` lo verifica en CI.

## Qué muestra

Un día completo de un planificador de flota corriendo contra un mundo **sintético determinista**
(semilla fija): la mesa de servicios con su ventana prometida, la llegada real medida por el radar del
simulador y el **gap** (real − fin de ventana, en minutos) pintado en verde si entró en ventana y en
rojo si se fue fuera. A la derecha, el mapa vivo de la flota (canvas propio, sin tokens de mapas de
terceros). Abajo, los controles del supervisor: pausa, 1×/2×/4×, scrub temporal e inyección de
eventos (falla / atasco / no-show) para ver cómo reacciona la observación.

Es la capa de **observación** del bucle que estamos construyendo: asignación → vigilancia → pivote.
La Fase 2 (árbol de decisiones top-k con el "por qué" de cada movimiento) va encima de la política
aprendida, todavía no está.

## Verlo

Está publicado en GitHub Pages en `/panel/` de este repositorio. Abierto en local, sin servidor:

```bash
xdg-open panel/index.html
```

## Regenerar los datos

```bash
python panel/exportar_estado_dia.py     # reescribe panel/estado_dia.js (determinista, semilla fija)
```

Unidades: `t` en minutos desde la medianoche; `gap` en minutos; `lat`/`lng` en grados decimales.

Los datos se regeneran byte a byte: el exportador vuelve a sembrar el mundo (`sim.synthetic`), corre
el motor (`sim.engine`) y el radar (`sim.radar.RadarDelDia`), y **revienta antes de escribir** si
aparece cualquier string que no sea un seudónimo declarado.
