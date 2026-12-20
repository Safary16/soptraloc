"""MODO DIOS: el gimnasio convertido en torre de control.

Permite inyectar caos a mitad del dia, pausar, avanzar minuto a minuto, mirar al pivote
reaccionar y jugar escenarios "tipo examen" comparando politicas.

  modo_dios.motor     EngineDios (subclase de sim.engine.Engine) con run_until/avanzar/snapshot
  modo_dios.estado    coordenadas privadas + exportador de estado (esquema en ESTADO_SCHEMA.md)
  modo_dios.examen    tarjeta de notas greedy vs rollout sobre escenarios guionados
  modo_dios.visor     HTML autocontenido (Gantt, timeline play/pausa, criticos parpadeando)
  modo_dios.cli       REPL de control y modo batch (`python -m modo_dios`)
"""

__version__ = "1.0.0"
