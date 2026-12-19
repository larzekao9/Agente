"""Comercio de Nova, sin depender de ningún sistema de negocio (ADR-001, Agente #11).

Aquí viven los tipos neutros (hechos comerciales con procedencia, dinero decimal) que el núcleo
usa para verificar lo que se le dice al cliente. Cada integración (hoy, el ARM) los arma desde
sus propios datos en un adaptador.
"""
