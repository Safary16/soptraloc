"""CEREBRO de SOPTRALOC: la capa de decision APRENDIDA (P4 del plan V6).

* `cerebro.politica.CerebroPolicy`: implementa `sim.interfaces.Policy` (assign + repivot) y compite
  por el MISMO enchufe que la politica `greedy` del gimnasio.
* `cerebro.entrenar`: entrena los pesos jugando dias completos en el simulador, con la recompensa
  de la mision. v2.1 (Seba, 23-12: "1 hora atrasado es servicio rechazado", medido "desde la hora de
  programacion"): servicios que llegan a su hora programada menos la perdida por atraso desde esa
  hora (min(atraso / 1 h, 1) por servicio; no entregado = 1).

El mundo (verdad, eventos, limites duros) lo pone `sim/`; el cerebro solo decide.
"""

VERSION = "cerebro_v2_1"
