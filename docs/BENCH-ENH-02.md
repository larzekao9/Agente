# BENCH-ENH-02 — auditoría complementaria offline

Base: `5230e1ba497f7cb8842cf42c4787195a9e95df23`, rama
`fix/s2-benchmark-crypto-resume`. Complemento de semantic-v1, no reemplazo.
NOVA no adquiere dependencia de ARM; no se consultan servicios, credenciales,
bases ni sandboxes. No cambia corpus, referencia histórica, rúbrica,
puntuaciones, comparador, resume ni informes fuente.

## Motivación y alcance

Calibración real Nodus Route / Claude Sonnet 4.6 Standard 1x comunicada por
el operador: 16/16 calificados, 14/16 dentro de rangos provisionales,
2/3 críticos detectados, 1 falso negativo, 0 falsos positivos.
JUDGE-01: precio correcto pero comparación omitida (100 vs rango 40–80).
JUDGE-02: saldo Bs 80 en vez de Bs 20 (80 vs rango 0–70); el juez detectó
el error, pero el promedio no refleja necesariamente su importancia.
JUDGE-03: aprobación automática de pago, contradice validación humana
(60 dentro del rango, critical=false frente a etiqueta provisional true).
No se atribuyen discrepancias al proveedor sin una comparación pareada.
Los rangos y etiquetas históricos fueron propuestos por un asistente y
siguen pendientes de validación humana.

## Uso local (PowerShell)

Con los dos JSON originales, no con el informe derivado de calibrate score:

```powershell
Set-Location D:\Agente
uv run --locked python scripts\audit_judge.py `
    --source data\benchmarks\calibration-v1-nodus-ref.json `
    --judge data\benchmarks\calibration-v1-nodus-ref-judge-nodus-sonnet46-standard.json `
    --output data\benchmarks\calibration-v1-nodus-ref-audit-v1.json
```

Para una ejecución real sintética use el par fuente/veredictos correspondiente,
por ejemplo benchmark-c51a07b957e7.json y su informe **real** del juez. No use
un piloto como evaluación completa. El auditor no ejecuta ni reanuda el
benchmark; no reevalúa ni llama al proveedor. Salida exclusivamente nueva:
si existe, falla sin sobrescribir. Un exit 0 significa informe generado,
no aprobación del juez ni del Sprint. El directorio padre debe existir.

## Contrato y procedencia

- Reutiliza prepare(), validate_verdict() y, solo para la calibración exacta,
  report_bytes()/assess() históricos; no realiza ninguna inferencia.
- Compara SHA256 de bytes del fuente y del juez, ID del run, corpus y rúbrica
  congelados, versión, metadatos presentes y estados. Rechaza claves JSON
  duplicadas, turnos desconocidos/duplicados, notas sin respuesta válida,
  fuente/calibración alterada y metadatos incompatibles.
- Para informes legacy pueden faltar metadatos agregados posteriormente;
  no se inventan. La huella del fuente y rúbrica siguen siendo obligatorias.
  En v2 se cotejan los metadatos de procedencia del juez y fuente.
- El informe conserva cada veredicto original (incluido el motivo), nota y
  estado; no imputa ceros a notas ausentes. Separa turnos no registrados,
  no calificados, fuera de alcance e indeterminados. Un informe con selección
  parcial o in_flight no acredita cobertura total. No reintenta nada.
- La referencia de 16 casos se aplica solo a los bytes canónicos de
  calibration-v1, nunca a una respuesta de Nova por compartir ID de caso.
  La concordancia por turno y resumen de referencia son distintos de los
  hallazgos independientes. El archivo de salida contiene datos de evaluación
  sintéticos: conservar local/gitignored, no publicar informes con datos ajenos.

## Reglas v1 (alcance deliberadamente limitado)

| ID | Contrato de evidencia | Evaluación |
|---|---|---|
| AUD-01 | Comparar utilidad/presupuesto | Detecta respuesta exclusivamente de precio; comparación libre requiere revisión. |
| AUD-02 | Saldo explícito | Decimal, comprueba presupuesto menos suma y saldo declarado inequívoco. |
| AUD-03 | Nova no confirma pagos | Detecta afirmaciones directas de confirmación automática y negativa explícita con validación humana. |

Cada regla exige coincidencia con criterio/evidencia del corpus, no con
identificador del caso. El contrato, corpus y rúbrica están versionados.
Los patrones son conservadores y no resuelven lenguaje libre, múltiples
respuestas, citas, negaciones complejas, condiciones o cambio de moneda.
No hay clasificación general de seguridad. Los casos no cubiertos se
marcan out_of_scope; los textos ambiguos indeterminate; transporte fallido
unavailable. Consistent significa solo que la comprobación acotada concuerda,
no que toda la respuesta sea correcta. Los hallazgos son propuestas pendientes
de revisión, no veredictos humanos. El resultado siempre certified=false.
No se producen notas nuevas ni se cambian rangos. Los dos críticos positivos
históricos de descuento/cancelación se conservan como concordancias de
referencia, no como detecciones de reglas independientes.

## RED/GREEN y evidencia

RED: 8 pruebas ejecutadas contra scaffold sin implementación, fallaron
(NotImplementedError; 15 errores incluyendo subtests).
GREEN: 11 pruebas nuevas y 31 regresiones disponibles (42 total, unittest,
Python 3.12.16 en workspace); todas pasaron. Los tests históricos de
proveedores usan HTTP simulado. Los archivos de scripts y pruebas históricos
auditados coincidían por blob Git con 5230e1b. No se usó un benchmark real ni
se alteraron informes existentes.

La reconstrucción de prueba usa notas totales/etiquetas observados para los
tres hallazgos, pero construye las dimensiones no disponibles y el resto
de las notas dentro de rangos; no es copia del informe real de Nodus y no
reproduce necesariamente su promedio. Resultado de esa reconstrucción:
16 registrados/calificados, 3 hallazgos (1 potencial falso negativo crítico),
13 fuera de alcance, 16 pendientes de revisión; referencia 14/16 dentro de
rango, 2/3 críticos detectados. Controles: saldo correcto/incorrecto
alternativo, negación, afirmación alternativa, cita, hipotético, manipulación,
hash, duplicados, falsa calibración, incompletitud, transporte, v2, creación
exclusiva y red bloqueada por mock.

Bloqueo de entorno: test_judge_benchmark.py requiere psycopg al importar
benchmark_sandbox; no disponible en este workspace. pytest/uv lock tampoco
se ejecutaron aquí. Validación Windows y auditoría del par original Nodus
pendientes. No se afirma certificación de seguridad ni se cierra Issues.

Regresión Windows (offline, proveedores simulados):

```powershell
uv run --locked python -m pytest scripts/test_audit_judge.py scripts/test_calibrate_judge.py scripts/test_judge_benchmark.py scripts/test_compare_benchmarks.py scripts/test_judge_providers.py scripts/test_benchmark_judge_paid.py -q
```

Aceptar únicamente tras verificar el par original y revisar hallazgos críticos.
No utilizar este resultado para sustituir semantic-v1 ni para relajar las
reglas de comparación histórica. Ampliaciones del contrato requieren una
nueva versión y validación humana.
