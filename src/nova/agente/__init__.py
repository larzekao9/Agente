"""Cerebro con herramientas: Claude conversa y consulta al sistema; el código vigila lo peligroso.

Convive con el cerebro actual (`AGENT_MODE=actual`). Se activa con `AGENT_MODE=herramientas`.
"""

from nova.agente.cerebro import puede_atender, turno_con_herramientas

__all__ = ["puede_atender", "turno_con_herramientas"]
