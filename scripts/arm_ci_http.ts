/** CI-only HTTP bridge to the pinned real ARM route, not a fake commercial backend.
 * The workflow copies this file into the checked-out ARM scripts directory.
 */
import { createServer } from "node:http";
import { writeFileSync } from "node:fs";

const expectedDB = "postgresql://postgres:ci@127.0.0.1:5433/arm_ci";
const tenant = "nova-ci-arm-http";
const port = 3190;
async function main() {
  if (process.env.GITHUB_ACTIONS !== "true" || process.env.DATABASE_URL !== expectedDB ||
      process.env.ARM_AI_ENABLED !== "0" || !process.env.ARM_CI_KEY_FILE) {
    throw new Error("Only the isolated ARM CI database is permitted");
  }
  const { pool } = await import("../arm/src/models/db");
  const check = await pool.query("SELECT current_database() AS name");
  if (check.rows[0].name !== "arm_ci") throw new Error("Unexpected database");
  const count = await pool.query("SELECT count(*)::int AS n FROM negocios");
  if (count.rows[0].n !== 0) throw new Error("ARM CI fixture is not empty");
  const { sembrar } = await import("../arm/src/models/db/seed");
  await sembrar(tenant, "demo");
  const { crearCredencialApi } = await import("../arm/src/models/api-arm");
  const credential = await crearCredencialApi(tenant, {
    nombre: "CI synthetic NOVA", exigirCotizacion: true, limitePorMinuto: 1000,
  });
  const { POST } = await import("../arm/src/app/api/arm/v1/[operacion]/route");
  const server = createServer(async (req, res) => {
    try {
      if (req.method === "GET" && req.url === "/health") {
        res.writeHead(200).end("ok"); return;
      }
      const op = /^\/api\/arm\/v1\/([A-Za-z]+)$/.exec(req.url ?? "");
      if (req.method !== "POST" || !op) { res.writeHead(404).end(); return; }
      const chunks: Buffer[] = [];
      for await (const chunk of req) chunks.push(Buffer.from(chunk));
      const headers = new Headers();
      for (let i = 0; i < req.rawHeaders.length; i += 2) {
        headers.append(req.rawHeaders[i], req.rawHeaders[i + 1]);
      }
      const request = new Request("http://127.0.0.1:" + port + req.url, {
        method: "POST", headers, body: Buffer.concat(chunks),
      });
      const result = await POST(request, { params: Promise.resolve({ operacion: op[1] }) });
      // Ordinary lost-response regression: ARM already returned from its actual transaction.
      if (op[1] === "confirmarCotizacion" && headers.get("X-CI-Drop-Response") === "1" &&
          result.status === 200) {
        res.destroy(); return;
      }
      res.writeHead(result.status, Object.fromEntries(result.headers.entries()));
      res.end(Buffer.from(await result.arrayBuffer()));
    } catch {
      // Never log request data or credentials.
      res.writeHead(500).end();
    }
  });
  await new Promise<void>((resolve) => server.listen(port, "127.0.0.1", resolve));
  writeFileSync(process.env.ARM_CI_KEY_FILE, credential.clave, { mode: 0o600, flag: "wx" });
  process.once("SIGTERM", () => server.close(() => { void pool.end(); }));
}
main().catch(() => { console.error("ARM CI setup failed"); process.exit(1); });
