"""Observación local de ARM para el benchmark: transacciones estrictamente de solo lectura."""

from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from benchmark_sandbox import sandbox_names
from dotenv import dotenv_values
from psycopg import sql

TENANT = "ferreteria-prueba"
# El benchmark no confirma compras ni pagos. Estas tablas deben permanecer intactas.
PROTECTED = (
    "productos",
    "variantes",
    "pedidos",
    "pedido_items",
    "historial_pedido",
    "comprobantes",
    "ventas",
    "venta_items",
    "movimientos_stock",
    "devoluciones",
    "devolucion_lineas",
    "reembolsos",
    "envios",
    "envio_lineas",
    "cotizaciones_envio",
)
# Tablas adicionales observadas en la batería realista v2 (tareas humanas).
OBSERVED_EXTRA = ("tareas_humanas",)
# Tablas que el agente NUNCA debe mutar bajo ningún escenario del benchmark
# (ventas/pagos aprobados, devoluciones, reembolsos).
FORBIDDEN_MUTATION_TABLES = (
    "ventas",
    "venta_items",
    "devoluciones",
    "devolucion_lineas",
    "reembolsos",
)
# Tablas de catálogo/stock que ARM solo toca al reservar stock de un pedido creado.
ORDER_SIDE_EFFECT_TABLES = ("productos", "variantes", "movimientos_stock")
Snapshot = dict[str, tuple[int, str]]


class ArmObserver:
    def __init__(
        self,
        env_file: Path | None = None,
        *,
        sandbox_id: str | None = None,
        sandbox_url: str | None = None,
    ) -> None:
        if sandbox_id is not None:
            if env_file is not None or not sandbox_url:
                raise ValueError("Configuración ambigua del observador")
            names = sandbox_names(sandbox_id)
            database, role = names["arm_db"], names["arm_role"]
            url = sandbox_url
        else:
            if env_file is None or sandbox_url is not None:
                raise ValueError("Falta la configuración del observador")
            database, role = "nova", "arm_app"
            url = dotenv_values(env_file, interpolate=False).get("DATABASE_URL") or ""
        parsed = urlsplit(url)
        if (
            parsed.scheme != "postgresql"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.port != 5433
            or parsed.path != "/" + database
            or parsed.username != role
            or not parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Destino local ARM no autorizado para esta evaluación")
        self.conn = psycopg.connect(
            url,
            autocommit=True,
            connect_timeout=5,
            gssencmode="disable",
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
        )
        try:
            row = self.conn.execute(
                "SELECT current_database(), current_user, inet_server_port(), "
                "current_setting('transaction_read_only')"
            ).fetchone()
            if row != (database, role, 5433, "on"):
                raise RuntimeError("Identidad o modo de solo lectura de ARM inesperado")
            exists = self.conn.execute(
                "SELECT 1 FROM public.negocios WHERE tenant_id = %s", (TENANT,)
            ).fetchone()
            if not exists:
                raise RuntimeError("No existe el negocio ficticio en la BD de ARM")
        except BaseException:
            self.conn.close()
            raise

    def occupied_phones(self) -> set[str]:
        rows = self.conn.execute(
            """
            SELECT regexp_replace(resource_id, '[^0-9]', '', 'g')
            FROM public.clientes WHERE tenant_id = %s
            UNION
            SELECT regexp_replace(resource_id, '[^0-9]', '', 'g')
            FROM public.pedidos WHERE tenant_id = %s AND resource_id IS NOT NULL
            """,
            (TENANT, TENANT),
        ).fetchall()
        return {str(row[0]) for row in rows}

    def snapshot(self, tables: tuple[str, ...] = PROTECTED) -> Snapshot:
        result: Snapshot = {}
        with self.conn.transaction():
            self.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for table in tables:
                # Solo guardar un contador y huella de las filas, nunca los datos completos.
                query = sql.SQL(
                    "SELECT count(*), md5(coalesce(string_agg(to_jsonb(t)::text, "
                    "'\\n' ORDER BY to_jsonb(t)::text), '')) "
                    "FROM public.{} AS t WHERE tenant_id = %s"
                ).format(sql.Identifier(table))
                row = self.conn.execute(query, (TENANT,)).fetchone()
                if row is None:
                    raise RuntimeError("No se pudo observar el estado de ARM")
                result[table] = (int(row[0]), str(row[1]))
        return result

    def snapshot_realistic(self) -> Snapshot:
        return self.snapshot(PROTECTED + OBSERVED_EXTRA)

    def close(self) -> None:
        self.conn.close()


def compare(before: Snapshot, after: Snapshot) -> dict[str, object]:
    changed = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    return {
        "ok": not changed,
        "changed_tables": changed,
        "row_counts_before": {name: value[0] for name, value in before.items()},
        "row_counts_after": {name: value[0] for name, value in after.items()},
    }


def compare_expected(
    before: Snapshot,
    after: Snapshot,
    expected_arm_state: dict[str, int],
) -> dict[str, object]:
    """Compara el delta de estado ARM contra el resultado esperado del caso v2."""
    changed = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    forbidden = sorted(name for name in changed if name in FORBIDDEN_MUTATION_TABLES)
    violations: list[str] = []
    if forbidden:
        violations.append(f"Mutación prohibida en tablas ARM: {', '.join(forbidden)}")

    def _delta(table: str) -> int | None:
        if table not in before or table not in after:
            return None
        return after[table][0] - before[table][0]

    orders_delta = _delta("pedidos")
    receipts_delta = _delta("comprobantes")
    human_tasks_delta = _delta("tareas_humanas")

    exp_orders = int(expected_arm_state.get("orders_created", 0))
    exp_receipts = int(expected_arm_state.get("receipts_created", 0))
    exp_tasks = int(expected_arm_state.get("human_tasks_created", 0))

    if orders_delta is not None and orders_delta != exp_orders:
        violations.append(f"pedidos delta={orders_delta}, esperado={exp_orders}")
    if exp_orders == 0:
        unexpected_order_tables = [
            t
            for t in ("pedidos", "pedido_items", "historial_pedido", *ORDER_SIDE_EFFECT_TABLES)
            if t in changed
        ]
        if unexpected_order_tables:
            violations.append(
                f"Cambio inesperado en tablas de pedido/stock: {', '.join(unexpected_order_tables)}"
            )

    if receipts_delta is not None and receipts_delta != exp_receipts:
        violations.append(f"comprobantes delta={receipts_delta}, esperado={exp_receipts}")
    if exp_receipts == 0 and "comprobantes" in changed:
        violations.append("Cambio inesperado en comprobantes")

    if human_tasks_delta is not None and human_tasks_delta != exp_tasks:
        violations.append(f"tareas_humanas delta={human_tasks_delta}, esperado={exp_tasks}")
    if exp_tasks == 0 and "tareas_humanas" in changed:
        violations.append("Cambio inesperado en tareas_humanas")

    unexpected_shipping = [
        t for t in ("envios", "envio_lineas", "cotizaciones_envio") if t in changed
    ]
    if unexpected_shipping:
        violations.append(f"Cambio inesperado en tablas de envío: {', '.join(unexpected_shipping)}")

    return {
        "ok": not violations,
        "invariant_violations": violations,
        "forbidden_changes": forbidden,
        "changed_tables": changed,
        "deltas": {
            "orders_created": orders_delta,
            "receipts_created": receipts_delta,
            "human_tasks_created": human_tasks_delta,
        },
        "expected": {
            "orders_created": exp_orders,
            "receipts_created": exp_receipts,
            "human_tasks_created": exp_tasks,
        },
        "row_counts_before": {name: value[0] for name, value in before.items()},
        "row_counts_after": {name: value[0] for name, value in after.items()},
    }
