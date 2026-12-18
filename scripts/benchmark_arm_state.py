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

    def snapshot(self) -> Snapshot:
        result: Snapshot = {}
        with self.conn.transaction():
            self.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for table in PROTECTED:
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
