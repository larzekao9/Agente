"""Componente de memoria: temas, decisiones, preguntas pendientes y eventos.

El código guarda el estado y el modelo solo interpreta. Las tablas son la única fuente: el
turno carga de ellas antes de entrar al grafo y guarda al salir, en la misma transacción
que la respuesta. Precios, stock y pedidos siguen siendo cosa del ARM.
"""
