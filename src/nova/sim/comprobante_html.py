"""Página aparte para armar un comprobante de PRUEBA y descargarlo (solo en desarrollo).

Sirve para probar por WhatsApp real: quien prueba compra desde su teléfono, abre esta página, pone
su número, descarga la imagen y la manda al número del negocio. El banco es ficticio y la imagen
dice «DOCUMENTO DE PRUEBA - SIN VALOR»: no sirve como pago de verdad.
"""

COMPROBANTE_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Comprobante de prueba</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, "Segoe UI", Roboto, Arial, sans-serif;
         background: #f0f2f5; color: #1c1e21; }
  main { max-width: 980px; margin: 0 auto; padding: 24px 16px 48px;
         display: grid; grid-template-columns: 360px 1fr; gap: 24px; }
  @media (max-width: 820px) { main { grid-template-columns: 1fr; } }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { color: #65676b; font-size: 14px; margin: 0 0 16px; line-height: 1.5; }
  .card { background: #fff; border-radius: 12px; padding: 20px;
          box-shadow: 0 1px 2px rgba(0,0,0,.08); }
  label { display: block; font-size: 13px; font-weight: 600; margin: 14px 0 6px; }
  input { width: 100%; padding: 10px 12px; font-size: 15px; border: 1px solid #ccd0d5;
          border-radius: 8px; }
  input:focus { outline: 2px solid #1877f2; border-color: transparent; }
  .fila { display: flex; gap: 8px; }
  .fila input { flex: 1; }
  button { border: 0; border-radius: 8px; padding: 10px 14px; font-size: 15px; font-weight: 600;
           cursor: pointer; }
  .sec { background: #e4e6eb; color: #1c1e21; }
  .pri { background: #00a884; color: #fff; width: 100%; margin-top: 18px; }
  .pri:disabled { background: #a8d8cc; cursor: not-allowed; }
  .ter { background: #fff; color: #00a884; border: 1px solid #00a884; width: 100%;
         margin-top: 8px; }
  .dato { display: flex; justify-content: space-between; gap: 12px; font-size: 14px;
          padding: 8px 0; border-bottom: 1px solid #eef0f2; }
  .dato span { color: #65676b; }
  .dato strong { text-align: right; }
  .aviso { font-size: 13px; margin-top: 10px; min-height: 18px; color: #65676b; }
  .error { color: #d93025; }
  .ok { color: #00845f; }
  .vista { display: flex; justify-content: center; align-items: flex-start; }
  canvas { width: 100%; max-width: 420px; height: auto; border-radius: 8px;
           box-shadow: 0 2px 10px rgba(0,0,0,.12); background: #fff; }
  ol { padding-left: 18px; margin: 16px 0 0; font-size: 13px; color: #444; line-height: 1.6; }
</style>
</head>
<body>
<main>
  <section>
    <div class="card">
      <h1>🧾 Comprobante de prueba</h1>
      <p class="sub">Para probar el pago por WhatsApp real. El banco es ficticio y la imagen dice
        «DOCUMENTO DE PRUEBA - SIN VALOR».</p>

      <label for="telefono">Tu número de WhatsApp (con el que compraste)</label>
      <div class="fila">
        <input id="telefono" type="tel" placeholder="+591 7XXXXXXX" autocomplete="tel" />
        <button class="sec" type="button" id="buscar">Buscar pedido</button>
      </div>
      <div id="aviso-pedido" class="aviso"></div>

      <div id="datos" style="margin-top:8px">
        <div class="dato"><span>Negocio</span><strong id="d-negocio">…</strong></div>
        <div class="dato"><span>Destinatario (titular del QR)</span>
          <strong id="d-titular">…</strong></div>
        <div class="dato"><span>Cuenta</span><strong id="d-cuenta">…</strong></div>
      </div>

      <label for="monto">Monto pagado (Bs)</label>
      <input id="monto" type="number" min="0.01" step="0.01" placeholder="0.00" />
      <div id="aviso-monto" class="aviso"></div>

      <button class="pri" type="button" id="descargar" disabled>⬇️ Descargar comprobante</button>
      <button class="ter" type="button" id="copiar" disabled>📋 Copiar imagen</button>
      <div id="aviso-final" class="aviso"></div>

      <ol>
        <li>Haz tu compra por WhatsApp desde tu teléfono.</li>
        <li>Escribe aquí tu número y toca «Buscar pedido»: se llena el total.</li>
        <li>Descarga el comprobante (o cópialo y pégalo en WhatsApp Web).</li>
        <li>Mándalo al número del negocio como una foto.</li>
      </ol>
    </div>
  </section>
  <section class="vista">
    <canvas id="lienzo" width="720" height="960" aria-label="Vista previa del comprobante"></canvas>
  </section>
</main>
<script>
  const $ = (id) => document.getElementById(id);
  let datos = null;
  // Cada imagen que se genera lleva un número de operación nuevo: el ARM rechaza (con razón)
  // dos pagos aprobados con la misma operación.
  const nuevaOperacion = () => `PRB${Math.floor(10000000 + Math.random() * 89999999)}`;
  let operacion = nuevaOperacion();

  function aviso(id, texto, tipo) {
    const el = $(id);
    el.textContent = texto;
    el.className = 'aviso' + (tipo ? ' ' + tipo : '');
  }

  function montoValido() {
    const m = parseFloat($('monto').value);
    return Number.isFinite(m) && m > 0 ? m : null;
  }

  function dibujar() {
    const ctx = $('lienzo').getContext('2d');
    const monto = montoValido();
    const ahora = new Date();
    const dos = (n) => String(n).padStart(2, '0');
    const fecha = `${dos(ahora.getDate())}/${dos(ahora.getMonth() + 1)}/${ahora.getFullYear()} ` +
      `${dos(ahora.getHours())}:${dos(ahora.getMinutes())}`;
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, 720, 960);
    ctx.fillStyle = '#14468c';
    ctx.fillRect(0, 0, 720, 130);
    ctx.fillStyle = '#ffffff';
    ctx.font = '40px Arial';
    ctx.fillText(((datos && datos.banco) || 'Banco Demo del Sur').toUpperCase(), 40, 75);
    ctx.font = '24px Arial';
    ctx.fillText('Comprobante de transferencia QR', 40, 115);
    const filas = [
      ['Monto', monto ? `Bs ${monto.toFixed(2)}` : 'Bs —'],
      ['Destinatario', (datos && datos.titular) || '—'],
      ['Cuenta', (datos && datos.cuenta) || '—'],
      ['Ordenante', 'Cliente de Prueba'],
      ['Fecha', fecha],
      ['Nro. operación', operacion],
      ['Estado', 'Transferencia realizada'],
    ];
    let y = 200;
    for (const [etiqueta, valor] of filas) {
      ctx.fillStyle = '#6e6e6e';
      ctx.font = '22px Arial';
      ctx.fillText(etiqueta, 40, y);
      ctx.fillStyle = '#000000';
      ctx.font = '30px Arial';
      ctx.fillText(String(valor), 40, y + 36, 640);
      y += 90;
    }
    ctx.fillStyle = '#969696';
    ctx.font = '22px Arial';
    ctx.fillText('DOCUMENTO DE PRUEBA - SIN VALOR', 40, 930);
    const listo = Boolean(datos && monto);
    $('descargar').disabled = !listo;
    $('copiar').disabled = !listo;
  }

  async function cargar() {
    const telefono = $('telefono').value.trim();
    aviso('aviso-pedido', 'Buscando…');
    try {
      const res = await fetch(`/sim/comprobante/datos?phone=${encodeURIComponent(telefono)}`);
      if (!res.ok) {
        const e = await res.json().catch(() => ({}));
        aviso('aviso-pedido', e.detail || 'No se pudieron leer los datos del negocio.', 'error');
        return;
      }
      datos = await res.json();
    } catch (e) {
      aviso('aviso-pedido', 'No hay conexión con el agente. ¿Está levantado?', 'error');
      return;
    }
    $('d-negocio').textContent = datos.negocio || '—';
    $('d-titular').textContent = datos.titular || '—';
    $('d-cuenta').textContent = datos.cuenta || '—';
    if (datos.sugerido) {
      $('monto').value = Number(datos.sugerido.monto).toFixed(2);
      aviso('aviso-pedido',
        `Pedido ${datos.sugerido.pedido} por pagar: Bs ${Number(datos.sugerido.monto).toFixed(2)}`,
        'ok');
    } else if (telefono) {
      aviso('aviso-pedido', 'Ese número no tiene un pedido por pagar. Escribe el monto a mano.');
    } else {
      aviso('aviso-pedido', 'Escribe tu número para traer el total de tu pedido.');
    }
    operacion = nuevaOperacion();
    dibujar();
  }

  function nombreArchivo() {
    return `comprobante-prueba-${Date.now()}.png`;
  }

  $('buscar').addEventListener('click', cargar);
  $('telefono').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); cargar(); }
  });
  $('monto').addEventListener('input', () => {
    operacion = nuevaOperacion();
    aviso('aviso-monto', montoValido() || !$('monto').value ? '' : 'Escribe un monto mayor que 0.',
      montoValido() ? '' : 'error');
    dibujar();
  });

  $('descargar').addEventListener('click', () => {
    if (!montoValido()) { aviso('aviso-monto', 'Escribe un monto mayor que 0.', 'error'); return; }
    $('lienzo').toBlob((blob) => {
      if (!blob) { aviso('aviso-final', 'No se pudo generar la imagen.', 'error'); return; }
      const enlace = document.createElement('a');
      enlace.href = URL.createObjectURL(blob);
      enlace.download = nombreArchivo();
      document.body.appendChild(enlace);
      enlace.click();
      enlace.remove();
      setTimeout(() => URL.revokeObjectURL(enlace.href), 4000);
      aviso('aviso-final', 'Descargado. Mándalo por WhatsApp como foto.', 'ok');
      operacion = nuevaOperacion();
      dibujar();
    }, 'image/png');
  });

  $('copiar').addEventListener('click', () => {
    if (!montoValido()) { aviso('aviso-monto', 'Escribe un monto mayor que 0.', 'error'); return; }
    $('lienzo').toBlob(async (blob) => {
      try {
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
        aviso('aviso-final', 'Copiado. Pégalo en WhatsApp Web con Cmd+V.', 'ok');
        operacion = nuevaOperacion();
        dibujar();
      } catch (e) {
        aviso('aviso-final', 'Este navegador no deja copiar imágenes: usa «Descargar».', 'error');
      }
    }, 'image/png');
  });

  cargar();
</script>
</body>
</html>
"""
