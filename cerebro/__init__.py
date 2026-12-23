"""CEREBRO de SOPTRALOC: la capa de decision APRENDIDA (P4 del plan V6).

* `cerebro.politica.CerebroPolicy`: implementa `sim.interfaces.Policy` (assign + repivot) y compite
  por el MISMO enchufe que la politica `greedy` del gimnasio.
* `cerebro.entrenar`: entrena los pesos jugando dias completos en el simulador, con la UNICA
  recompensa de la mision (servicios que llegan al CD dentro de su ventana original).

El mundo (verdad, eventos, limites duros) lo pone `sim/`; el cerebro solo decide.
"""

VERSION = "cerebro_v1"
