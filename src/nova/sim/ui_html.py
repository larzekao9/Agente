"""Interfaz web completa de una sola página para el simulador tipo WhatsApp (Fases 1 a 5)."""

SIM_FULL_HTML = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Nova — Simulador WhatsApp (Dev)</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0b141a;
      color: #e9edef;
      height: 100vh;
      overflow: hidden;
    }
    .entry-overlay {
      position: fixed; inset: 0; z-index: 50; display: none;
      align-items: center; justify-content: center; background: #0b141a;
    }
    .entry-overlay.open { display: flex; }
    .entry-card {
      width: 380px; max-width: 92vw; background: #111b21; border: 1px solid #222d34;
      border-radius: 12px; padding: 24px; display: flex; flex-direction: column; gap: 10px;
    }
    .entry-card h1 { margin: 0 0 4px; font-size: 1.2rem; }
    .entry-card label { font-size: 0.78rem; color: #8696a0; }
    .entry-card input, .entry-card select {
      width: 100%; padding: 10px; border-radius: 8px; border: 1px solid #2a3942;
      background: #202c33; color: #e9edef; font-size: 0.95rem;
    }
    .entry-card button {
      padding: 10px; border: 0; border-radius: 8px; background: #00a884; color: #06251d;
      font-weight: 600; font-size: 0.95rem; cursor: pointer;
    }
    .entry-card button:disabled { opacity: 0.5; cursor: default; }
    .entry-error { min-height: 1.1em; font-size: 0.8rem; color: #f15c6d; }
    .session-bar {
      padding: 8px 12px; font-size: 0.78rem; color: #8696a0; border-bottom: 1px solid #222d34;
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
    }
    .app-grid {
      display: grid;
      grid-template-columns: 280px 1fr 340px;
      height: 100vh;
      width: 100vw;
    }
    .sidebar, .inspector {
      background: #111b21;
      border-right: 1px solid #222d34;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .inspector { border-right: none; border-left: 1px solid #222d34; }
    .panel-hdr {
      background: #202c33;
      padding: 0.7rem 0.9rem;
      display: flex;
      align-items: center;
      justify-content: space-between;
      border-bottom: 1px solid #2a3942;
      min-height: 56px;
    }
    .panel-hdr h2 { margin: 0; font-size: 0.95rem; font-weight: 600; }
    .btn-sm {
      background: #00a884;
      color: #111b21;
      border: none;
      border-radius: 6px;
      padding: 0.35rem 0.65rem;
      font-size: 0.78rem;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-sec {
      background: #2a3942;
      color: #e9edef;
      border: 1px solid #3b4a54;
      border-radius: 6px;
      padding: 0.4rem 0.65rem;
      font-size: 0.78rem;
      cursor: pointer;
      width: 100%;
      text-align: left;
      margin-bottom: 0.4rem;
    }
    .btn-sec:hover { background: #354752; }
    .chat-list { flex: 1; overflow-y: auto; }
    .chat-item {
      padding: 0.7rem 0.9rem;
      border-bottom: 1px solid #1f2c33;
      cursor: pointer;
    }
    .chat-item.active { background: #2a3942; }
    .chat-item:hover { background: #202c33; }
    .chat-item .cname { font-size: 0.9rem; font-weight: 600; }
    .chat-item .csub {
      font-size: 0.75rem;
      color: #8696a0;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-top: 2px;
    }
    .scenario-box {
      padding: 0.75rem;
      border-top: 1px solid #222d34;
      background: #182229;
    }
    .scenario-box select {
      width: 100%;
      padding: 0.4rem;
      border-radius: 6px;
      background: #2a3942;
      color: #e9edef;
      border: 1px solid #3b4a54;
      margin-bottom: 0.45rem;
      font-size: 0.8rem;
    }
    .chat-pane {
      display: flex;
      flex-direction: column;
      height: 100vh;
      background: #0b141a;
      position: relative;
    }
    .chat-pane.dragover::after {
      content: "Suelta imagen, PDF o audio aquí para adjuntar";
      position: absolute;
      inset: 0;
      background: rgba(0, 168, 132, 0.18);
      border: 2px dashed #00a884;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 1.1rem;
      font-weight: 600;
      z-index: 20;
      pointer-events: none;
    }
    .status-line { font-size: 0.78rem; color: #8696a0; margin-top: 2px; }
    .pill {
      font-size: 0.72rem;
      padding: 0.18rem 0.5rem;
      border-radius: 999px;
      border: 1px solid #00a884;
      color: #00a884;
    }
    .pill.warn { border-color: #f59e0b; color: #fbbf24; }
    .messages {
      flex: 1;
      overflow-y: auto;
      padding: 1rem 1.25rem;
      display: flex;
      flex-direction: column;
      gap: 0.45rem;
    }
    .day-sep {
      align-self: center;
      background: #182229;
      color: #8696a0;
      font-size: 0.73rem;
      padding: 0.25rem 0.7rem;
      border-radius: 8px;
      margin: 0.4rem 0;
    }
    .msg-wrap { display: flex; flex-direction: column; max-width: 76%; }
    .msg-wrap.inbound { align-self: flex-end; align-items: flex-end; }
    .msg-wrap.outbound { align-self: flex-start; align-items: flex-start; }
    .bubble {
      padding: 0.48rem 0.7rem;
      border-radius: 8px;
      line-height: 1.42;
      font-size: 0.91rem;
      word-wrap: break-word;
      position: relative;
      user-select: text;
      min-width: 110px;
    }
    .inbound .bubble { background: #005c4b; }
    .outbound .bubble { background: #202c33; }
    .outbound.human_agent .bubble {
      background: #1e3a5f;
      border: 1px solid #3b82f6;
    }
    .outbound.template .bubble {
      background: #2b2640;
      border: 1px solid #8b5cf6;
    }
    .bubble.deleted { font-style: italic; color: #8696a0; opacity: 0.85; }
    .role-tag {
      font-size: 0.68rem;
      font-weight: 600;
      color: #93c5fd;
      margin-bottom: 2px;
      display: block;
    }
    .quote-box {
      background: rgba(0, 0, 0, 0.25);
      border-left: 3px solid #00a884;
      padding: 0.25rem 0.45rem;
      border-radius: 4px;
      font-size: 0.76rem;
      color: #cbd5e1;
      margin-bottom: 4px;
    }
    .link-card {
      background: rgba(0, 0, 0, 0.22);
      border-left: 3px solid #38bdf8;
      padding: 0.25rem 0.5rem;
      border-radius: 4px;
      font-size: 0.75rem;
      color: #7dd3fc;
      margin-bottom: 4px;
    }
    .media-img {
      max-width: 240px;
      max-height: 220px;
      border-radius: 6px;
      display: block;
      margin-bottom: 4px;
    }
    .sticker-box { font-size: 2.2rem; padding: 0.2rem; }
    .meta-row {
      display: flex;
      justify-content: flex-end;
      align-items: center;
      gap: 4px;
      font-size: 0.68rem;
      color: #99beb7;
      margin-top: 3px;
    }
    .ticks.read { color: #53bdeb; font-weight: 700; }
    .actions-bar {
      display: flex;
      gap: 4px;
      margin-top: 2px;
      opacity: 0.65;
      font-size: 0.7rem;
    }
    .actions-bar:hover { opacity: 1; }
    .act-btn {
      background: #182229;
      color: #8696a0;
      border: 1px solid #2a3942;
      border-radius: 4px;
      padding: 1px 5px;
      cursor: pointer;
      font-size: 0.68rem;
    }
    .reactions-pill {
      background: #1f2c34;
      border: 1px solid #2a3942;
      border-radius: 999px;
      padding: 1px 6px;
      font-size: 0.76rem;
      margin-top: -4px;
      z-index: 2;
    }
    .wa-buttons {
      display: flex;
      flex-direction: column;
      gap: 4px;
      width: 100%;
      margin-top: 4px;
    }
    .wa-btn {
      background: #202c33;
      color: #00a884;
      border: 1px solid #2a3942;
      border-radius: 6px;
      padding: 0.42rem 0.6rem;
      font-size: 0.84rem;
      font-weight: 600;
      cursor: pointer;
      text-align: center;
    }
    .wa-btn:hover { background: #2a3942; }
    .preview-tray {
      background: #182229;
      border-top: 1px solid #2a3942;
      padding: 0.5rem 0.9rem;
      font-size: 0.8rem;
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 0.6rem;
    }
    .preview-tray.visible { display: flex; }
    .composer {
      background: #202c33;
      padding: 0.55rem 0.75rem;
      display: flex;
      gap: 0.45rem;
      align-items: flex-end;
      position: relative;
    }
    .icon-btn {
      background: #2a3942;
      color: #e9edef;
      border: none;
      border-radius: 8px;
      padding: 0.55rem 0.7rem;
      cursor: pointer;
      font-size: 0.95rem;
    }
    .icon-btn.rec { background: #b91c1c; color: #fff; }
    .composer textarea {
      flex: 1;
      resize: none;
      max-height: 132px;
      min-height: 38px;
      line-height: 1.35;
      padding: 0.55rem 0.8rem;
      border-radius: 8px;
      border: none;
      background: #2a3942;
      color: #e9edef;
      font-size: 0.92rem;
      font-family: inherit;
      outline: none;
    }
    .char-counter {
      font-size: 0.7rem;
      color: #fbbf24;
      align-self: center;
      display: none;
    }
    .attach-menu {
      position: absolute;
      bottom: 58px;
      left: 12px;
      background: #233138;
      border: 1px solid #3b4a54;
      border-radius: 8px;
      padding: 0.45rem;
      display: none;
      flex-direction: column;
      gap: 4px;
      z-index: 15;
      width: 210px;
    }
    .attach-menu.open { display: flex; }
    .receipt-panel {
      position: absolute;
      bottom: 58px;
      left: 12px;
      width: 300px;
      background: #233138;
      border: 1px solid #3b4a54;
      border-radius: 10px;
      padding: 0.8rem;
      display: none;
      flex-direction: column;
      gap: 8px;
      z-index: 16;
      font-size: 0.82rem;
      color: #e9edef;
    }
    .receipt-panel.open { display: flex; }
    .receipt-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 600;
    }
    .receipt-row { display: flex; flex-direction: column; gap: 2px; }
    .receipt-row span, .receipt-panel label { color: #8696a0; font-size: 0.72rem; }
    .receipt-panel input {
      background: #2a3942;
      border: 1px solid #3b4a54;
      border-radius: 6px;
      color: #e9edef;
      padding: 0.45rem;
      font-size: 1rem;
      width: 100%;
      box-sizing: border-box;
    }
    .receipt-hint { color: #53bdeb; font-size: 0.72rem; }
    .receipt-error { color: #f87171; font-size: 0.72rem; min-height: 1em; }
    .tabs {
      display: flex;
      background: #182229;
      border-bottom: 1px solid #2a3942;
    }
    .tab {
      flex: 1;
      padding: 0.55rem 0.3rem;
      text-align: center;
      font-size: 0.76rem;
      cursor: pointer;
      color: #8696a0;
      border-bottom: 2px solid transparent;
    }
    .tab.active { color: #00a884; border-bottom-color: #00a884; font-weight: 600; }
    .tab-body { flex: 1; overflow-y: auto; padding: 0.8rem; font-size: 0.8rem; }
    .flow-sum { display: flex; justify-content: space-between; align-items: center;
      margin-bottom: 0.5rem; color: #8696a0; }
    .flow-total { color: #e9edef; font-weight: 600; }
    #turn-select { width: 100%; margin: 0.5rem 0; background: #111b21; color: #e9edef;
      border: 1px solid #2a3942; border-radius: 6px; padding: 0.35rem; font-size: 0.76rem; }
    .fbox { border: 1px solid #00a884; background: #0f2a24; border-radius: 8px;
      padding: 0.45rem 0.55rem; min-width: 0; }
    .fbox.warn { border-color: #e0663a; background: #2b1a14; }
    .fbox.wait { border-color: #2a3942; background: #111b21; }
    .fhead { display: flex; justify-content: space-between; gap: 0.5rem; color: #e9edef;
      font-weight: 600; }
    .fhead span:last-child { color: #8696a0; font-weight: 400; white-space: nowrap; }
    .fsub { color: #8696a0; font-size: 0.74rem; margin-top: 0.15rem; word-break: break-word; }
    .fcall { display: flex; justify-content: space-between; gap: 0.5rem; margin-top: 0.25rem;
      padding: 0.15rem 0.4rem; border-radius: 4px; background: #111b21; color: #cfd8dc;
      font-size: 0.74rem; }
    .fcall.bad { color: #ff9a76; }
    .farrow { text-align: center; color: #3b4a54; line-height: 1; padding: 0.2rem 0; }
    .frow { display: flex; gap: 0.35rem; align-items: stretch; }
    .frow > .fbox { flex: 1; }
    pre.json-box {
      background: #0b141a;
      padding: 0.55rem;
      border-radius: 6px;
      font-size: 0.72rem;
      overflow-x: auto;
      white-space: pre-wrap;
      border: 1px solid #222d34;
    }
    .toast {
      position: fixed;
      bottom: 72px;
      right: 360px;
      background: #b91c1c;
      color: #fff;
      padding: 0.5rem 0.85rem;
      border-radius: 6px;
      font-size: 0.82rem;
      display: none;
      z-index: 50;
    }
    .field {
      width: 100%;
      padding: 0.42rem 0.55rem;
      margin-bottom: 0.45rem;
      border-radius: 6px;
      border: 1px solid #3b4a54;
      background: #2a3942;
      color: #e9edef;
      font-size: 0.8rem;
    }
  </style>
</head>
<body>
  <div id="entry-overlay" class="entry-overlay">
    <form class="entry-card" onsubmit="submitEntry(event)">
      <h1>Entrar al chat</h1>
      <label for="entry-phone">Teléfono del cliente</label>
      <input id="entry-phone" type="tel" placeholder="+591 70000000" autocomplete="off" required />
      <label for="entry-tenant">Negocio (del ARM)</label>
      <select id="entry-tenant" required></select>
      <div id="entry-error" class="entry-error"></div>
      <button id="entry-btn" type="submit">Entrar</button>
    </form>
  </div>
  <div class="app-grid">
    <!-- Columna 1: Lista de chats simulados y escenarios -->
    <aside class="sidebar">
      <div class="panel-hdr">
        <h2>Chats Simulados</h2>
        <button class="btn-sm" onclick="promptNewChat()">+ Nuevo</button>
      </div>
      <div class="session-bar">
        <span id="session-label">Sin sesión</span>
        <button class="btn-sm" onclick="changeSession()">Cambiar</button>
      </div>
      <div id="chat-list" class="chat-list"></div>
      <div class="scenario-box">
        <div style="font-size:0.76rem;color:#8696a0;margin-bottom:4px;">Escenarios (Fase 5)</div>
        <select id="scenario-select"></select>
        <button class="btn-sm" style="width:100%;" onclick="runSelectedScenario()">
          ▶ Ejecutar escenario
        </button>
        <div id="scenario-result" style="font-size:0.73rem;margin-top:5px;color:#8696a0;"></div>
      </div>
    </aside>

    <!-- Columna 2: Conversación estilo WhatsApp -->
    <section id="chat-pane" class="chat-pane">
      <header class="panel-hdr">
        <div>
          <h2 id="active-chat-title">Cliente Simulado</h2>
          <div id="substatus" class="status-line">+51999000111 • en línea</div>
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          <button
            type="button"
            id="reset-chat-btn"
            class="btn-sm"
            style="background:#3b2326;color:#fca5a5;border:1px solid #7f1d1d;"
            title="Borra mensajes, temas, recuerdos y estado para empezar de cero"
            onclick="resetActiveChat()"
          >
            🧹 Borrar memoria
          </button>
          <span id="conv-pill" class="pill">open</span>
          <span id="sse-badge" class="pill">SSE…</span>
        </div>
      </header>

      <main id="messages" class="messages"></main>

      <div id="quote-tray" class="preview-tray">
        <span id="quote-label"></span>
        <button class="act-btn" onclick="clearQuote()">✕</button>
      </div>
      <div id="link-tray" class="preview-tray">
        <span id="link-label"></span>
        <button class="act-btn" onclick="hideLinkPreview()">✕</button>
      </div>
      <div id="media-tray" class="preview-tray">
        <span id="media-label"></span>
        <button class="act-btn" onclick="clearPendingMedia()">✕ Quitar</button>
      </div>

      <div id="attach-menu" class="attach-menu">
        <button class="btn-sec" onclick="pickFile('image/jpeg,image/png,image/webp')">
          🖼️ Imagen / Comprobante (≤5MB)
        </button>
        <button class="btn-sec" onclick="openReceiptForm()">🧾 Crear comprobante de pago</button>
        <button class="btn-sec" onclick="pickFile('application/pdf')">
          📄 Documento PDF (≤100MB)
        </button>
        <button class="btn-sec" onclick="pickFile('audio/*')">
          🎵 Archivo de audio
        </button>
        <button class="btn-sec" onclick="sendSticker('pago')">💸 Sticker: Pago enviado</button>
        <button class="btn-sec" onclick="sendSticker('ok')">👍 Sticker: Todo bien</button>
        <button class="btn-sec" onclick="sendLocation()">📍 Enviar ubicación</button>
        <button class="btn-sec" onclick="sendContact()">👤 Enviar contacto</button>
      </div>
      <div id="receipt-panel" class="receipt-panel">
        <div class="receipt-head">
          <span>🧾 Comprobante de prueba</span>
          <button class="act-btn" type="button" onclick="closeReceiptForm()">✕</button>
        </div>
        <div class="receipt-row">
          <span>Destinatario (titular del QR)</span><strong id="rc-titular">…</strong>
        </div>
        <div class="receipt-row"><span>Cuenta</span><strong id="rc-cuenta">…</strong></div>
        <label for="rc-monto">Monto pagado (Bs)</label>
        <input id="rc-monto" type="number" min="0.01" step="0.01" placeholder="0.00"
          oninput="document.getElementById('rc-error').textContent = ''"
          onkeydown="if (event.key === 'Enter') { event.preventDefault(); sendReceipt(); }" />
        <div id="rc-sugerido" class="receipt-hint"></div>
        <div id="rc-error" class="receipt-error"></div>
        <button class="btn-sm" type="button" onclick="sendReceipt()">Enviar comprobante</button>
      </div>
      <input id="hidden-file" type="file" style="display:none;" />

      <form id="composer" class="composer">
        <button type="button" class="icon-btn" title="Adjuntar" onclick="toggleAttachMenu()">
          ＋
        </button>
        <button
          type="button"
          id="rec-btn"
          class="icon-btn"
          title="Grabar nota de voz"
          onclick="toggleRecording()"
        >🎤</button>
        <textarea
          id="text-input"
          rows="1"
          maxlength="4096"
          placeholder="Escribe o pega texto/captura (Enter envía, Shift+Enter salto)…"
        ></textarea>
        <span id="char-counter" class="char-counter"></span>
        <button id="send-btn" class="btn-sm" style="padding:0.6rem 1rem;" type="submit">
          Enviar
        </button>
      </form>
    </section>

    <!-- Columna 3: Depuración, Reglas WhatsApp y Pestaña Humana -->
    <aside class="inspector">
      <div class="tabs">
        <div class="tab active" data-tab="flow" onclick="switchTab('flow')">Flujo</div>
        <div class="tab" data-tab="debug" onclick="switchTab('debug')">Depuración</div>
        <div class="tab" data-tab="rules" onclick="switchTab('rules')">Reglas WA</div>
        <div class="tab" data-tab="human" onclick="switchTab('human')">Humano</div>
      </div>

      <div id="tab-flow" class="tab-body">
        <div class="flow-sum"><span id="flow-state">Esperando un mensaje…</span>
          <span class="flow-total" id="flow-total"></span></div>
        <select id="turn-select" aria-label="Turno" onchange="renderTurn()"></select>
        <div id="flow-chart"></div>
      </div>

      <div id="tab-debug" class="tab-body" style="display:none;">
        <div class="kv"><b>Chat ID:</b> <span id="dbg-chat">sim_default</span></div>
        <div class="kv"><b>Estado conv:</b> <span id="dbg-status">-</span></div>
        <div class="kv"><b>Ventana 24 h:</b> <span id="dbg-window">-</span></div>
        <div class="kv"><b>Último entrante:</b> <span id="dbg-last-in">-</span></div>
        <div class="kv"><b>Contadores:</b> <span id="dbg-counts">-</span></div>
        <hr style="border-color:#222d34;" />
        <div class="kv"><b>Última traza (trace_id):</b></div>
        <pre id="dbg-trace" class="json-box">Sin turnos todavía</pre>
      </div>

      <div id="tab-rules" class="tab-body" style="display:none;">
        <p style="margin-top:0;color:#8696a0;">Ventana de 24 h y error 131047</p>
        <button class="btn-sec" onclick="setWindow(0, false)">
          🟢 Abrir ventana 24 h (ahora)
        </button>
        <button class="btn-sec" onclick="setWindow(26, true)">
          🔴 Cerrar ventana (-26 h + forzar 131047)
        </button>
        <button class="btn-sec" onclick="triggerProactiveOutbox()">
          📤 Enviar seguimiento por Outbox (usa plantilla si cerrada)
        </button>
        <hr style="border-color:#222d34;" />
        <p style="color:#8696a0;">Duplicados, ráfagas y firma HMAC</p>
        <button class="btn-sec" onclick="resendLastDuplicate()">
          🔁 Reenviar último con misma Idempotency-Key
        </button>
        <button class="btn-sec" onclick="sendBurstDemo()">
          ⚡ Enviar ráfaga de 3 mensajes seguidos
        </button>
        <button class="btn-sec" onclick="simulateInvalidSignature()">
          🛡️ Simular webhook con firma inválida (401)
        </button>
        <hr style="border-color:#222d34;" />
        <p style="color:#8696a0;">Interactivos (Fase 3)</p>
        <button class="btn-sec" onclick="injectButtonsDemo()">
          🔘 Inyectar botones de pago (máx. 3)
        </button>
        <button class="btn-sec" onclick="injectListDemo()">
          📋 Inyectar lista interactiva
        </button>
      </div>

      <div id="tab-human" class="tab-body" style="display:none;">
        <p style="margin-top:0;color:#8696a0;">
          Intervención humana (Handoff y silencio automático de Nova)
        </p>
        <button class="btn-sec" onclick="escalateToHuman()">
          🙋 Tomar conversación (activar Handoff)
        </button>
        <button class="btn-sec" onclick="resumeNova()">
          🤖 Devolver conversación a Nova (open)
        </button>
        <hr style="border-color:#222d34;" />
        <input id="human-name" class="field" value="María (Operadora)" placeholder="Nombre" />
        <textarea
          id="human-text"
          class="field"
          rows="3"
          placeholder="Escribe al cliente en el mismo hilo…"
        ></textarea>
        <button class="btn-sm" style="width:100%;" onclick="sendHumanReply()">
          Responder como humano
        </button>
      </div>
    </aside>
  </div>

  <div id="toast" class="toast"></div>

  <script>
    const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
    const MAX_DOC_BYTES = 100 * 1024 * 1024;
    const ALLOWED_MIMES = new Set([
      'image/jpeg', 'image/png', 'image/webp',
      'application/pdf',
      'audio/ogg', 'audio/mpeg', 'audio/mp4', 'audio/webm'
    ]);

    const chatsMap = new Map();
    let activeChatId = '';
    let lastDayKey = '';
    const msgElements = new Map();
    let replyToExternalId = null;
    let pendingMedia = null;
    let lastSentRequest = null;
    let mediaRecorder = null;
    let recordedChunks = [];

    const messagesEl = document.getElementById('messages');
    const substatusEl = document.getElementById('substatus');
    const badgeEl = document.getElementById('sse-badge');
    const convPillEl = document.getElementById('conv-pill');
    const inputEl = document.getElementById('text-input');
    const counterEl = document.getElementById('char-counter');
    const sendBtn = document.getElementById('send-btn');

    function showToast(msg, ok = false) {
      const t = document.getElementById('toast');
      t.textContent = msg;
      t.style.background = ok ? '#15803d' : '#b91c1c';
      t.style.display = 'block';
      setTimeout(() => { t.style.display = 'none'; }, 3600);
    }

    function escapeHtml(raw) {
      return String(raw || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
    }

    function formatWhatsAppText(raw) {
      let s = escapeHtml(raw);
      s = s.replace(/`([^`\\n]+)`/g, '<code>$1</code>');
      s = s.replace(/\\*([^\\*\\n]+)\\*/g, '<strong>$1</strong>');
      s = s.replace(/_([^_\\n]+)_/g, '<em>$1</em>');
      s = s.replace(/~([^~\\n]+)~/g, '<del>$1</del>');
      return s;
    }

    function extractFirstDomain(raw) {
      const m = String(raw || '').match(/https?:\\/\\/([^\\/\\s]+)/i);
      return m ? m[1] : null;
    }

    function formatDayLabel(iso) {
      if (!iso) return 'Hoy';
      const d = new Date(iso);
      const today = new Date();
      if (d.toDateString() === today.toDateString()) return 'Hoy';
      const yest = new Date();
      yest.setDate(today.getDate() - 1);
      if (d.toDateString() === yest.toDateString()) return 'Ayer';
      return d.toLocaleDateString();
    }

    function ticksForStatus(st) {
      if (st === 'sending') return '<span class="ticks">🕒</span>';
      if (st === 'sent') return '<span class="ticks">✓</span>';
      if (st === 'delivered') return '<span class="ticks">✓✓</span>';
      if (st === 'read') return '<span class="ticks read">✓✓</span>';
      if (st === 'failed') return '<span class="ticks" style="color:#f87171">!</span>';
      return '';
    }

    function renderBubbleContent(msg) {
      if (msg.delivery_status === 'deleted') {
        return '<span class="deleted">🚫 Se eliminó este mensaje</span>';
      }
      const parts = [];
      if (msg.sender_role === 'human_agent') {
        const ag = (msg.payload && msg.payload.agent_name) || 'Agente Humano';
        parts.push(`<span class="role-tag">👤 ${escapeHtml(ag)}</span>`);
      } else if (msg.message_type === 'template') {
        parts.push('<span class="role-tag">📋 Plantilla WhatsApp</span>');
      }

      const uiMeta = (msg.payload && msg.payload.ui_meta) || {};
      const ctxId = uiMeta.reply_to_id ||
        (((msg.payload || {}).message || {}).context || {}).id;
      if (ctxId) {
        parts.push(`<div class="quote-box">↩ Respuesta a ${escapeHtml(ctxId.slice(-8))}</div>`);
      }

      const dom = extractFirstDomain(msg.text_body);
      if (dom) {
        parts.push(`<div class="link-card">🔗 Vista previa: ${escapeHtml(dom)}</div>`);
      }

      if (uiMeta.media) {
        const med = uiMeta.media;
        if (med.mime_type.startsWith('image/')) {
          parts.push(`<img class="media-img" src="${escapeHtml(med.url)}" alt="imagen" />`);
        } else if (med.mime_type.startsWith('audio/')) {
          parts.push(
            `<audio controls src="${escapeHtml(med.url)}" style="max-width:230px"></audio>`
          );
        } else {
          parts.push(
            `<a href="${escapeHtml(med.url)}" target="_blank" style="color:#38bdf8">` +
            `📄 ${escapeHtml(med.filename)}</a><br/>`
          );
        }
      } else if (uiMeta.sticker) {
        parts.push(`<div class="sticker-box">${escapeHtml(uiMeta.sticker.emoji || '🖼️')}</div>`);
      } else if (msg.payload && msg.payload.image) {
        const outImg = msg.payload.image;
        const src = outImg.link
          ? outImg.link
          : (outImg.base64
            ? `data:${outImg.mime_type || 'image/png'};base64,${outImg.base64}`
            : '');
        if (src) {
          parts.push(`<img class="media-img" src="${escapeHtml(src)}" alt="qr" />`);
        }
      } else if (msg.payload && msg.payload.interactive && msg.payload.interactive.header &&
          msg.payload.interactive.header.image) {
        // Botones con foto de encabezado (ficha de producto): la foto va arriba, como en WhatsApp.
        const head = msg.payload.interactive.header.image;
        const src = head.link
          ? head.link
          : (head.base64 ? `data:${head.mime_type || 'image/png'};base64,${head.base64}` : '');
        if (src) {
          parts.push(`<img class="media-img" src="${escapeHtml(src)}" alt="producto" />`);
        }
      }

      if (msg.text_body) {
        const body = formatWhatsAppText(msg.text_body);
        parts.push(`<span style="white-space:pre-wrap">${body}</span>`);
      }
      const timeStr = msg.created_at
        ? new Date(msg.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
        : '';
      const ticks = msg.direction === 'inbound' ? ticksForStatus(msg.delivery_status) : '';
      parts.push(`<div class="meta-row"><span>${timeStr}</span>${ticks}</div>`);
      return parts.join('');
    }

    function buildInteractiveControls(msg) {
      const inter = (msg.payload || {}).interactive;
      if (!inter || msg.direction !== 'outbound') return null;
      const box = document.createElement('div');
      box.className = 'wa-buttons';

      if (inter.type === 'button' && inter.action && Array.isArray(inter.action.buttons)) {
        inter.action.buttons.forEach((b) => {
          const rep = b.reply || {};
          const btn = document.createElement('button');
          btn.className = 'wa-btn';
          btn.textContent = rep.title || rep.id;
          btn.onclick = () => sendInteractiveReply({ button_reply_id: rep.id, text: rep.title });
          box.appendChild(btn);
        });
      } else if (inter.type === 'list' && inter.action && Array.isArray(inter.action.sections)) {
        inter.action.sections.forEach((sec) => {
          (sec.rows || []).forEach((r) => {
            const btn = document.createElement('button');
            btn.className = 'wa-btn';
            btn.textContent = `📋 ${r.title}`;
            btn.onclick = () => sendInteractiveReply({ list_reply_id: r.id, text: r.title });
            box.appendChild(btn);
          });
        });
      }
      return box.childNodes.length ? box : null;
    }

    function upsertMessageDom(msg) {
      if (msg.chat_id !== activeChatId) {
        refreshChatList();
        return;
      }
      if (msgElements.has(msg.id)) {
        const existing = msgElements.get(msg.id);
        existing.bubble.innerHTML = renderBubbleContent(msg);
        if (msg.delivery_status === 'deleted') existing.bubble.classList.add('deleted');
        const reactions = (msg.payload && msg.payload.sim_reactions) || [];
        existing.reactEl.textContent = reactions.join(' ');
        existing.reactEl.style.display = reactions.length ? 'inline-block' : 'none';
        return;
      }

      const dayLabel = formatDayLabel(msg.created_at);
      if (dayLabel !== lastDayKey) {
        lastDayKey = dayLabel;
        const sep = document.createElement('div');
        sep.className = 'day-sep';
        sep.textContent = dayLabel;
        messagesEl.appendChild(sep);
      }

      const wrap = document.createElement('div');
      const roleCls = msg.sender_role === 'human_agent'
        ? 'human_agent'
        : (msg.message_type === 'template' ? 'template' : '');
      wrap.className = `msg-wrap ${msg.direction} ${roleCls}`.trim();

      const bubble = document.createElement('div');
      bubble.className = 'bubble' + (msg.delivery_status === 'deleted' ? ' deleted' : '');
      bubble.innerHTML = renderBubbleContent(msg);
      wrap.appendChild(bubble);

      const reactEl = document.createElement('span');
      reactEl.className = 'reactions-pill';
      const reactions = (msg.payload && msg.payload.sim_reactions) || [];
      reactEl.textContent = reactions.join(' ');
      reactEl.style.display = reactions.length ? 'inline-block' : 'none';
      wrap.appendChild(reactEl);

      const interBox = buildInteractiveControls(msg);
      if (interBox) wrap.appendChild(interBox);

      const bar = document.createElement('div');
      bar.className = 'actions-bar';
      bar.innerHTML = `
        <button class="act-btn" title="Copiar">Copiar</button>
        <button class="act-btn" title="Responder">↩</button>
        <button class="act-btn" title="Reaccionar">👍</button>
        <button class="act-btn" title="Eliminar">🗑</button>
      `;
      const [copyBtn, replyBtn, reactBtn, delBtn] = bar.querySelectorAll('button');
      copyBtn.onclick = () => {
        navigator.clipboard.writeText(msg.text_body || '');
        showToast('Texto copiado', true);
      };
      replyBtn.onclick = () => setQuote(msg.external_message_id, msg.text_body || msg.message_type);
      reactBtn.onclick = () => sendReaction(msg.external_message_id, '👍');
      delBtn.onclick = () => deleteMessage(msg.id);
      wrap.appendChild(bar);

      messagesEl.appendChild(wrap);
      msgElements.set(msg.id, { wrap, bubble, reactEl });
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    async function refreshChatList() {
      const res = await fetch('/sim/chats');
      if (!res.ok) return;
      const data = await res.json();
      (data.chats || []).forEach((c) => chatsMap.set(c.chat_id, c));
      const listEl = document.getElementById('chat-list');
      listEl.innerHTML = '';
      chatsMap.forEach((c) => {
        const div = document.createElement('div');
        div.className = 'chat-item' + (c.chat_id === activeChatId ? ' active' : '');
        const ident = c.customer_phone || c.customer_bsuid || c.chat_id;
        div.innerHTML = `
          <div class="cname">${escapeHtml(c.customer_name || c.chat_id)}</div>
          <div class="csub">${escapeHtml(ident)} • ${escapeHtml(c.last_text || 'nuevo')}</div>
        `;
        div.onclick = () => selectChat(c.chat_id);
        listEl.appendChild(div);
      });
    }

    async function selectChat(chatId) {
      activeChatId = chatId;
      const info = chatsMap.get(chatId) || { chat_id: chatId, customer_name: chatId };
      document.getElementById('active-chat-title').textContent = info.customer_name || chatId;
      const ident = info.customer_phone ||
        (info.customer_bsuid ? `BSUID:${info.customer_bsuid}` : chatId);
      substatusEl.textContent = `${ident} • en línea`;
      document.getElementById('dbg-chat').textContent = chatId;
      messagesEl.innerHTML = '';
      msgElements.clear();
      lastDayKey = '';
      await refreshChatList();
      const res = await fetch(`/sim/messages?chat_id=${encodeURIComponent(chatId)}`);
      if (res.ok) {
        const data = await res.json();
        (data.messages || []).forEach(upsertMessageDom);
      }
      flow.running = false;
      await loadTurns();
      await refreshDebug();
    }

    async function refreshDebug() {
      const res = await fetch(`/sim/debug?chat_id=${encodeURIComponent(activeChatId)}`);
      if (!res.ok) return;
      applyDebugSnapshot(await res.json());
    }

    function applyDebugSnapshot(snap) {
      if (snap.chat_id !== activeChatId) return;
      document.getElementById('dbg-status').textContent = snap.status || '-';
      convPillEl.textContent = snap.status || 'nuevo';
      convPillEl.className = snap.status === 'handoff' ? 'pill warn' : 'pill';
      const closedReason = `Cerrada (${snap.window_reason || 'sin historial'})`;
      const winTxt = snap.force_131047
        ? 'Cerrada (forzado 131047)'
        : (snap.window_open ? 'Abierta (<24h)' : closedReason);
      document.getElementById('dbg-window').textContent = winTxt;
      document.getElementById('dbg-last-in').textContent = snap.last_inbound_at || '-';
      const c = snap.counts || {};
      document.getElementById('dbg-counts').textContent =
        `inbox=${c.inbox || 0} | outbox=${c.outbox || 0} | media=${c.media || 0}`;
      document.getElementById('dbg-trace').textContent = snap.latest_trace
        ? JSON.stringify(snap.latest_trace, null, 2)
        : 'Sin turnos todavía';
    }

    function promptNewChat() {
      const name = prompt('Nombre del cliente simulado:', 'Ana BSUID');
      if (!name) return;
      const phone = prompt('Teléfono (deja vacío para probar cliente solo con BSUID):', '');
      const bsuid = phone ? null : `bsuid_${Math.random().toString(36).slice(2, 8)}`;
      const chatId = `sim_${Math.random().toString(36).slice(2, 8)}`;
      chatsMap.set(chatId, {
        chat_id: chatId,
        customer_name: name,
        customer_phone: phone || null,
        customer_bsuid: bsuid
      });
      selectChat(chatId);
    }

    function activeIdentityFields() {
      const c = chatsMap.get(activeChatId) || {};
      return {
        chat_id: activeChatId,
        phone_number: c.customer_phone !== undefined ? c.customer_phone : '+51999000111',
        business_scoped_user_id: c.customer_bsuid || null,
        display_name: c.customer_name || 'Cliente Simulado'
      };
    }

    function setQuote(extId, label) {
      replyToExternalId = extId;
      document.getElementById('quote-label').textContent =
        `↩ Respondiendo a: ${String(label).slice(0, 60)}`;
      document.getElementById('quote-tray').classList.add('visible');
      inputEl.focus();
    }

    function clearQuote() {
      replyToExternalId = null;
      document.getElementById('quote-tray').classList.remove('visible');
    }

    function hideLinkPreview() {
      document.getElementById('link-tray').classList.remove('visible');
    }

    function clearPendingMedia() {
      pendingMedia = null;
      document.getElementById('media-tray').classList.remove('visible');
    }

    async function stageAndUploadFile(file) {
      const mime = (file.type || '').toLowerCase();
      if (!ALLOWED_MIMES.has(mime)) {
        showToast(`Tipo no soportado por Nova: ${mime || file.name}`);
        return;
      }
      if (mime.startsWith('image/') && file.size > MAX_IMAGE_BYTES) {
        showToast('La imagen supera el límite de 5 MB');
        return;
      }
      if (mime === 'application/pdf' && file.size > MAX_DOC_BYTES) {
        showToast('El documento supera el límite de 100 MB');
        return;
      }
      const res = await fetch('/sim/media', {
        method: 'POST',
        headers: {
          'Content-Type': mime,
          'X-Filename': encodeURIComponent(file.name || 'clipboard.png')
        },
        body: file
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: 'Error al subir archivo' }));
        showToast(err.detail || 'Archivo rechazado');
        return;
      }
      pendingMedia = await res.json();
      const kb = (pendingMedia.size_bytes / 1024).toFixed(1);
      document.getElementById('media-label').textContent =
        `📎 Listo para enviar: ${pendingMedia.filename} (${pendingMedia.kind}, ${kb} KB) — ` +
        `puedes escribir un pie de foto abajo`;
      document.getElementById('media-tray').classList.add('visible');
      inputEl.focus();
    }

    function toggleAttachMenu() {
      document.getElementById('attach-menu').classList.toggle('open');
    }

    function pickFile(accept) {
      document.getElementById('attach-menu').classList.remove('open');
      const inp = document.getElementById('hidden-file');
      inp.accept = accept;
      inp.onchange = () => {
        if (inp.files && inp.files[0]) stageAndUploadFile(inp.files[0]);
        inp.value = '';
      };
      inp.click();
    }

    // Comprobante de PRUEBA dibujado en el navegador: misma cuenta que el QR, el monto lo pone
    // quien prueba. Sale por el mismo camino que una foto adjunta.
    let receiptData = null;

    async function openReceiptForm() {
      document.getElementById('attach-menu').classList.remove('open');
      document.getElementById('rc-error').textContent = '';
      const { phone_number } = activeIdentityFields();
      const telefono = encodeURIComponent(phone_number || '');
      const res = await fetch(`/sim/comprobante/datos?phone=${telefono}`);
      if (!res.ok) {
        const e = await res.json().catch(() => ({}));
        showToast(e.detail || 'No se pudieron leer los datos del QR');
        return;
      }
      receiptData = await res.json();
      document.getElementById('rc-titular').textContent = receiptData.titular;
      document.getElementById('rc-cuenta').textContent = receiptData.cuenta || '—';
      const monto = document.getElementById('rc-monto');
      const hint = document.getElementById('rc-sugerido');
      if (receiptData.sugerido) {
        const total = Number(receiptData.sugerido.monto).toFixed(2);
        monto.value = total;
        hint.textContent = `Total del pedido ${receiptData.sugerido.pedido}: Bs ${total}`;
      } else {
        monto.value = '';
        hint.textContent = 'Este chat no tiene un pedido por pagar.';
      }
      document.getElementById('receipt-panel').classList.add('open');
      monto.focus();
      monto.select();
    }

    function closeReceiptForm() {
      document.getElementById('receipt-panel').classList.remove('open');
    }

    function drawReceipt(d, monto) {
      const canvas = document.createElement('canvas');
      canvas.width = 720;
      canvas.height = 960;
      const ctx = canvas.getContext('2d');
      const now = new Date();
      const two = (n) => String(n).padStart(2, '0');
      const fecha = `${two(now.getDate())}/${two(now.getMonth() + 1)}/${now.getFullYear()} ` +
        `${two(now.getHours())}:${two(now.getMinutes())}`;
      const operacion = `PRB${Math.floor(10000000 + Math.random() * 89999999)}`;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, 720, 960);
      ctx.fillStyle = '#14468c';
      ctx.fillRect(0, 0, 720, 130);
      ctx.fillStyle = '#ffffff';
      ctx.font = '40px Arial';
      ctx.fillText((d.banco || 'Banco Demo del Sur').toUpperCase(), 40, 75);
      ctx.font = '24px Arial';
      ctx.fillText('Comprobante de transferencia QR', 40, 115);
      const filas = [
        ['Monto', `Bs ${monto.toFixed(2)}`],
        ['Destinatario', d.titular],
        ['Cuenta', d.cuenta || '—'],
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
      return new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
    }

    async function sendReceipt() {
      const err = document.getElementById('rc-error');
      const monto = parseFloat(document.getElementById('rc-monto').value);
      if (!receiptData) {
        err.textContent = 'Vuelva a abrir el comprobante.';
        return;
      }
      if (!Number.isFinite(monto) || monto <= 0) {
        err.textContent = 'Escriba un monto mayor que 0.';
        return;
      }
      err.textContent = '';
      const blob = await drawReceipt(receiptData, monto);
      if (!blob) {
        err.textContent = 'No se pudo dibujar el comprobante.';
        return;
      }
      const archivo = `comprobante-${Date.now()}.png`;
      await stageAndUploadFile(new File([blob], archivo, { type: 'image/png' }));
      if (!pendingMedia) return;
      closeReceiptForm();
      document.getElementById('composer').requestSubmit();
    }

    async function dispatchSimSend(payload) {
      lastSentRequest = payload;
      flowStart();
      const res = await fetch('/sim/send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        showToast(`Webhook ${res.status}: ${err.detail}`);
        return null;
      }
      const data = await res.json();
      if (data.status === 'duplicate') {
        showToast('Duplicado ignorado por X-Idempotency-Key (0 respuestas)', true);
      } else if (data.status === 'handoff_silenced') {
        showToast('Conversación en Handoff: Nova guardó silencio', true);
      }
      await refreshChatList();
      await refreshDebug();
      return data;
    }

    async function sendInteractiveReply(extra) {
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'interactive',
        ...extra
      });
    }

    async function sendSticker(stickerId) {
      document.getElementById('attach-menu').classList.remove('open');
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'sticker',
        sticker_id: stickerId
      });
    }

    async function sendLocation() {
      document.getElementById('attach-menu').classList.remove('open');
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'location',
        latitude: -12.1211,
        longitude: -77.0299,
        location_name: 'Parque Kennedy',
        location_address: 'Miraflores, Lima'
      });
    }

    async function sendContact() {
      document.getElementById('attach-menu').classList.remove('open');
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'contacts',
        contact_name: 'Carlos Pagador',
        contact_phone: '+51988777666'
      });
    }

    async function sendReaction(targetExtId, emoji) {
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'reaction',
        reaction_target_id: targetExtId,
        reaction_emoji: emoji
      });
    }

    async function deleteMessage(id) {
      await fetch(`/sim/messages/${id}`, { method: 'DELETE' });
    }

    async function toggleRecording() {
      const btn = document.getElementById('rec-btn');
      if (mediaRecorder && mediaRecorder.state === 'recording') {
        mediaRecorder.stop();
        btn.classList.remove('rec');
        return;
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        showToast('MediaRecorder no disponible en este navegador; usa Adjuntar audio');
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        recordedChunks = [];
        mediaRecorder = new MediaRecorder(stream);
        mediaRecorder.ondataavailable = (e) => {
          if (e.data.size > 0) recordedChunks.push(e.data);
        };
        mediaRecorder.onstop = async () => {
          stream.getTracks().forEach((t) => t.stop());
          const blob = new Blob(recordedChunks, { type: 'audio/webm' });
          const file = new File([blob], 'nota_voz.webm', { type: 'audio/webm' });
          await stageAndUploadFile(file);
          if (pendingMedia) {
            const tr = prompt(
              'Transcripción simulada de Kapso (opcional):',
              'Quiero hacer un pedido'
            );
            const mediaId = pendingMedia.media_id;
            clearPendingMedia();
            await dispatchSimSend({
              ...activeIdentityFields(),
              message_type: 'audio',
              media_id: mediaId,
              transcription: tr || null
            });
          }
        };
        mediaRecorder.start();
        btn.classList.add('rec');
      } catch (_err) {
        showToast('No se pudo acceder al micrófono');
      }
    }

    // Barra de escritura: auto-altura (hasta 6 líneas), contador 4096, Enter vs Shift+Enter y paste
    function syncTextareaUI() {
      inputEl.style.height = 'auto';
      inputEl.style.height = Math.min(inputEl.scrollHeight, 132) + 'px';
      const rem = 4096 - inputEl.value.length;
      if (rem <= 500) {
        counterEl.style.display = 'inline';
        counterEl.textContent = String(rem);
      } else {
        counterEl.style.display = 'none';
      }
      const dom = extractFirstDomain(inputEl.value);
      if (dom) {
        document.getElementById('link-label').textContent = `🔗 Enlace detectado: ${dom}`;
        document.getElementById('link-tray').classList.add('visible');
      } else {
        hideLinkPreview();
      }
    }

    inputEl.addEventListener('input', syncTextareaUI);
    inputEl.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        document.getElementById('composer').requestSubmit();
      }
    });

    // Pegar capturas/archivos desde portapapeles o pegar texto plano sin HTML (§3.2)
    inputEl.addEventListener('paste', (ev) => {
      const cd = ev.clipboardData;
      if (!cd) return;
      if (cd.files && cd.files.length > 0) {
        ev.preventDefault();
        stageAndUploadFile(cd.files[0]);
        return;
      }
      for (const item of cd.items || []) {
        if (item.kind === 'file') {
          const f = item.getAsFile();
          if (f) {
            ev.preventDefault();
            stageAndUploadFile(f);
            return;
          }
        }
      }
      ev.preventDefault();
      const plain = cd.getData('text/plain');
      const start = inputEl.selectionStart || 0;
      const end = inputEl.selectionEnd || 0;
      const combined = inputEl.value.slice(0, start) + plain + inputEl.value.slice(end);
      const next = combined.slice(0, 4096);
      inputEl.value = next;
      const pos = Math.min(start + plain.length, 4096);
      inputEl.setSelectionRange(pos, pos);
      syncTextareaUI();
    });

    // Drag & drop de archivos sobre la ventana del chat
    const paneEl = document.getElementById('chat-pane');
    paneEl.addEventListener('dragover', (ev) => {
      ev.preventDefault();
      paneEl.classList.add('dragover');
    });
    paneEl.addEventListener('dragleave', () => paneEl.classList.remove('dragover'));
    paneEl.addEventListener('drop', (ev) => {
      ev.preventDefault();
      paneEl.classList.remove('dragover');
      if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length > 0) {
        stageAndUploadFile(ev.dataTransfer.files[0]);
      }
    });

    document.getElementById('composer').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const text = inputEl.value.trim();
      if (!text && !pendingMedia) return;

      const base = {
        ...activeIdentityFields(),
        reply_to_id: replyToExternalId
      };
      inputEl.value = '';
      syncTextareaUI();
      clearQuote();
      // No se bloquea el envío: se puede escribir en varios mensajes seguidos.
      try {
        if (pendingMedia) {
          const m = pendingMedia;
          clearPendingMedia();
          await dispatchSimSend({
            ...base,
            message_type: m.kind,
            media_id: m.media_id,
            text: text || null
          });
        } else {
          await dispatchSimSend({
            ...base,
            message_type: 'text',
            text
          });
        }
      } finally {
        inputEl.focus();
      }
    });

    // Panel «Flujo»: en vivo mientras corre el turno y luego la traza guardada de cada uno.
    const flow = { items: [], live: [], running: false };
    const flowEl = (id) => document.getElementById(id);
    const STAGES = { supervisor: 'Supervisor (decide)', redactor: 'Redactor',
      atencion: 'Especialista: atención', ventas: 'Especialista: ventas',
      pagos: 'Especialista: pagos', postventa: 'Especialista: postventa',
      handoff: 'Especialista: persona' };
    const SOURCES = { rule: 'una regla', flow: 'el código, sin modelo,', model: 'el modelo' };
    const ms = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)} s` : `${n || 0} ms`);
    const hhmm = (iso) => new Date(iso).toLocaleTimeString('es-BO', { hour12: false });

    function box(title, right, body, cls = '') {
      return `<div class="fbox ${cls}"><div class="fhead"><span>${escapeHtml(title)}</span>` +
        `<span>${escapeHtml(right || '')}</span></div>${body || ''}</div>`;
    }
    const sub = (text) => `<div class="fsub">${escapeHtml(text)}</div>`;
    const ARROW = '<div class="farrow">↓</div>';

    function callLine(s) {
      const name = s.tipo === 'modelo' ? 'Modelo de IA' : `ARM · ${s.nombre}`;
      const extra = (s.intentos > 1 ? ` · ${s.intentos} intentos` : '') +
        (s.ok ? '' : ` · falló (${s.error || 'error'})`);
      return `<div class="fcall ${s.ok ? '' : 'bad'}"><span>${escapeHtml(name + extra)}</span>` +
        `<span>${ms(s.ms)}</span></div>`;
    }

    function stageBoxes(steps) {
      const calls = steps.filter((s) => s.tipo === 'modelo' || s.tipo === 'arm');
      const stages = steps.filter((s) => s.tipo === 'etapa');
      return (name) => {
        const own = stages.find((s) => s.nombre === name);
        const inner = calls.filter((c) => c.etapa === name).map(callLine).join('');
        return { own, inner };
      };
    }

    function deliveryBox(delivery) {
      if (!delivery) return box('Salida', '', sub('No se envió ningún mensaje'), 'wait');
      const names = { sent: 'Enviado', delivered: 'Entregado', read: 'Leído',
        pending: 'En cola', failed: 'Falló' };
      const bad = delivery.status === 'failed';
      const state = delivery.read_at ? 'Leído' : (names[delivery.status] || delivery.status);
      const tries = delivery.attempts > 1 ? ` · ${delivery.attempts} intentos` : '';
      const why = delivery.last_error ? sub(delivery.last_error) : '';
      return box('Salida a WhatsApp', state,
        sub(`${delivery.delivery_mode}${tries}`) + why, bad ? 'warn' : '');
    }

    function turnHtml(t) {
      const steps = t.steps_json || [];
      const stage = stageBoxes(steps);
      const said = sub(t.input_masked || '(sin texto)');
      const out = [box('Cliente escribió', hhmm(t.created_at), said)];
      steps.filter((s) => s.tipo === 'entrada').forEach((s) => {
        const title = s.nombre === 'transcripcion' ? 'Transcripción del audio'
          : 'Espera por más mensajes';
        out.push(box(title, ms(s.ms), '', s.ok ? '' : 'warn'));
      });
      const sup = stage('supervisor');
      const how = SOURCES[t.route_source] || t.route_source;
      out.push(box(STAGES.supervisor, sup.own ? ms(sup.own.ms) : '',
        sub(`Decidió ${how}: ${t.route_reason || '-'}`) + sup.inner));
      const used = [...new Set(steps.filter((s) => s.tipo === 'etapa')
        .map((s) => s.nombre).filter((n) => n !== 'supervisor' && n !== 'redactor'))];
      if (used.length) {
        const cards = used.map((n) => {
          const s = stage(n);
          return box(STAGES[n] || n, ms(s.own.ms), s.inner || sub('Sin consultas'),
            s.own.ok ? '' : 'warn');
        });
        out.push(used.length > 1 ? `<div class="frow">${cards.join('')}</div>` : cards[0]);
      }
      const writer = stage('redactor');
      if (writer.own) {
        const by = (t.model_used || '').startsWith('code:')
          ? `Texto armado por código (${t.model_used.slice(5)})`
          : `Texto redactado por ${t.model_used}`;
        const fb = t.used_fallback ? ' · respuesta de respaldo' : '';
        out.push(box(STAGES.redactor, ms(writer.own.ms), sub(by + fb) + writer.inner +
          sub(t.output_masked || ''), t.used_fallback ? 'warn' : ''));
      } else {
        out.push(box('Respuesta', '', sub(t.output_masked || '(sin texto)')));
      }
      const loose = steps.filter((s) => (s.tipo === 'modelo' || s.tipo === 'arm') && !s.etapa);
      if (loose.length) out.push(box('Memoria y otros', '', loose.map(callLine).join('')));
      if (t.handoff_requested) {
        out.push(box('Pasó a una persona', '', sub('Nova deja de responder')));
      }
      out.push(deliveryBox(t.delivery));
      const tokens = (t.prompt_tokens || 0) + (t.completion_tokens || 0);
      const mode = t.degradation_mode && t.degradation_mode !== 'normal'
        ? ` · modo de emergencia: ${t.degradation_mode}` : '';
      return out.join(ARROW) + sub(`${tokens} tokens${mode} · ${t.trace_id}`);
    }

    function noticeHtml(n) {
      return [
        box('Aviso del ARM', hhmm(n.created_at),
          sub(`${n.event_type || 'evento'} ${n.order_code || ''}`)),
        box('Mensaje armado por código', '', sub(n.text || '')),
        deliveryBox(n.delivery),
      ].join(ARROW);
    }

    function renderTurn() {
      const item = flow.items[Number(flowEl('turn-select').value) || 0];
      if (flow.running) return;
      if (!item) {
        flowEl('flow-chart').innerHTML = sub('Este chat todavía no tiene turnos guardados.');
        flowEl('flow-state').textContent = 'Esperando un mensaje…';
        flowEl('flow-total').textContent = '';
        return;
      }
      const turn = item.kind === 'turno';
      flowEl('flow-chart').innerHTML = turn ? turnHtml(item) : noticeHtml(item);
      flowEl('flow-state').textContent = turn ? 'Turno guardado' : 'Aviso del ARM';
      flowEl('flow-total').textContent = turn ? `Nova ${ms(item.latency_ms)}` : '';
    }

    async function loadTurns() {
      const chat = activeChatId;
      const res = await fetch(`/sim/turns?chat_id=${encodeURIComponent(chat)}`);
      if (!res.ok || chat !== activeChatId) return;
      flow.items = (await res.json()).items || [];
      const total = flow.items.filter((i) => i.kind === 'turno').length;
      let n = total;
      flowEl('turn-select').innerHTML = flow.items.map((item, idx) => {
        const label = item.kind === 'turno'
          ? `Turno ${n--} · ${hhmm(item.created_at)} · ${(item.input_masked || '').slice(0, 30)}`
          : `Aviso · ${hhmm(item.created_at)} · ${item.event_type || ''}`;
        return `<option value="${idx}">${escapeHtml(label)}</option>`;
      }).join('');
      flowEl('turn-select').style.display = flow.items.length ? '' : 'none';
      renderTurn();
    }

    function renderLive() {
      const rows = flow.live.map((s) => {
        if (s.tipo === 'modelo' || s.tipo === 'arm') return callLine(s);
        const name = s.tipo === 'entrada' ? s.nombre : (STAGES[s.nombre] || s.nombre);
        return box(name, ms(s.ms), '', s.ok ? '' : 'warn');
      });
      flowEl('flow-chart').innerHTML = rows.join('') + box('Procesando…', '', '', 'wait');
    }

    function flowStart() {
      flow.running = true;
      flow.live = [];
      flowEl('turn-select').style.display = 'none';
      flowEl('flow-state').textContent = 'En curso…';
      flowEl('flow-total').textContent = '';
      renderLive();
    }

    async function applyFlowEvent(ev) {
      if (ev.step === 'aviso') { await loadTurns(); return; }
      if (ev.chat_id !== activeChatId) return;
      if (ev.step === 'received') {
        if (!flow.running) flowStart();
      } else if (ev.step === 'paso') {
        flow.live.push(ev.paso);
        renderLive();
      } else if (ev.step === 'done') {
        flow.running = false;
        await loadTurns();
        if (ev.status === 'handoff_silenced') {
          flowEl('flow-state').textContent = 'Nova en silencio: atiende una persona';
        }
      } else if (ev.step === 'error') {
        flow.running = false;
        await loadTurns();
        flowEl('flow-state').textContent = 'El turno falló: revisa la terminal';
      }
    }

    // Controles de Reglas WhatsApp (Fase 4) y Agente Humano (Fase 5)
    function switchTab(name) {
      document.querySelectorAll('.tab').forEach((t) => {
        t.classList.toggle('active', t.dataset.tab === name);
      });
      ['flow', 'debug', 'rules', 'human'].forEach((k) => {
        document.getElementById(`tab-${k}`).style.display = k === name ? 'block' : 'none';
      });
    }

    async function setWindow(hoursAgo, force131047) {
      await fetch('/sim/window', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          chat_id: activeChatId,
          hours_ago: hoursAgo,
          force_131047: force131047
        })
      });
      await refreshDebug();
      showToast(force131047 ? 'Ventana cerrada (+131047 activo)' : 'Ventana 24 h abierta', true);
    }

    async function triggerProactiveOutbox() {
      const res = await fetch('/sim/proactive-outbox', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: activeChatId })
      });
      if (!res.ok) {
        showToast('Envía al menos un mensaje en el chat antes de probar Outbox');
        return;
      }
      await refreshDebug();
    }

    async function resendLastDuplicate() {
      if (!lastSentRequest) {
        showToast('Envía primero un mensaje para poder reenviarlo con la misma clave');
        return;
      }
      const key = lastSentRequest.idempotency_key || `dup_${Date.now()}`;
      if (!lastSentRequest.idempotency_key) {
        lastSentRequest.idempotency_key = key;
        await dispatchSimSend(lastSentRequest);
      }
      await dispatchSimSend({ ...lastSentRequest, idempotency_key: key });
    }

    async function sendBurstDemo() {
      await fetch('/sim/burst', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...activeIdentityFields(),
          texts: ['Hola Nova', 'quiero comprar', 'una mochila negra']
        })
      });
      await refreshDebug();
    }

    async function simulateInvalidSignature() {
      await dispatchSimSend({
        ...activeIdentityFields(),
        message_type: 'text',
        text: 'Prueba firma corrupta',
        simulate_invalid_signature: true
      });
    }

    async function injectButtonsDemo() {
      const idf = activeIdentityFields();
      await fetch('/sim/inject-outbound', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          chat_id: activeChatId,
          recipient: idf.phone_number || idf.business_scoped_user_id || activeChatId,
          delivery_mode: 'buttons',
          body_text: 'Paso de pago: elige cómo deseas continuar',
          buttons: [
            { id: 'opt_pago_a', title: 'Enviar comprobante' },
            { id: 'btn_human', title: 'Hablar con persona' }
          ]
        })
      });
    }

    async function injectListDemo() {
      const idf = activeIdentityFields();
      await fetch('/sim/inject-outbound', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          chat_id: activeChatId,
          recipient: idf.phone_number || idf.business_scoped_user_id || activeChatId,
          delivery_mode: 'list',
          body_text: 'Elige modalidad de entrega:',
          button_text: 'Ver entregas',
          sections: [{
            title: 'Modalidades',
            rows: [
              { id: 'recojo_tienda', title: 'Recojo en tienda', description: 'Sin costo' },
              { id: 'delivery_local', title: 'Delivery a domicilio', description: 'Según zona' }
            ]
          }]
        })
      });
    }

    async function escalateToHuman() {
      const res = await fetch('/sim/handoff/escalate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: activeChatId })
      });
      if (!res.ok) showToast('Inicia primero la conversación para activar Handoff');
      else showToast('Handoff activo: Nova ahora guardará silencio', true);
    }

    async function resumeNova() {
      const ag = document.getElementById('human-name').value || 'Supervisor';
      const res = await fetch('/sim/handoff/resume', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: activeChatId, agent_name: ag })
      });
      if (res.ok) showToast('Conversación devuelta a Nova', true);
    }

    async function sendHumanReply() {
      const ag = document.getElementById('human-name').value || 'Operadora';
      const txtEl = document.getElementById('human-text');
      const txt = txtEl.value.trim();
      if (!txt) return;
      txtEl.value = '';
      await fetch('/sim/handoff/reply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: activeChatId, agent_name: ag, text: txt })
      });
    }

    async function loadScenarios() {
      const res = await fetch('/sim/scenarios');
      if (!res.ok) return;
      const data = await res.json();
      const sel = document.getElementById('scenario-select');
      sel.innerHTML = '';
      (data.scenarios || []).forEach((s) => {
        const opt = document.createElement('option');
        opt.value = s.id;
        opt.textContent = s.title;
        sel.appendChild(opt);
      });
    }

    async function runSelectedScenario() {
      const sel = document.getElementById('scenario-select');
      if (!sel.value) return;
      const outEl = document.getElementById('scenario-result');
      outEl.textContent = 'Ejecutando escenario…';
      const res = await fetch(`/sim/scenarios/${encodeURIComponent(sel.value)}/run`, {
        method: 'POST'
      });
      const data = await res.json();
      const okSteps = (data.steps || []).filter((s) => s.passed).length;
      const total = (data.steps || []).length;
      outEl.style.color = data.passed ? '#4ade80' : '#f87171';
      outEl.textContent = `${data.passed ? '✔ PASÓ' : '✘ FALLÓ'} (${okSteps}/${total} pasos)`;
      if (data.chat_id) {
        await refreshChatList();
        await selectChat(data.chat_id);
      }
    }

    function connectStream() {
      const es = new EventSource('/sim/stream');
      es.addEventListener('ready', () => { badgeEl.textContent = 'SSE activo'; });
      es.addEventListener('message', (ev) => upsertMessageDom(JSON.parse(ev.data)));
      es.addEventListener('status', (ev) => upsertMessageDom(JSON.parse(ev.data)));
      es.addEventListener('debug', (ev) => applyDebugSnapshot(JSON.parse(ev.data)));
      es.addEventListener('flow', (ev) => applyFlowEvent(JSON.parse(ev.data)));
      es.addEventListener('reset', (ev) => {
        const d = JSON.parse(ev.data);
        if (d.chat_id === activeChatId) {
          messagesEl.innerHTML = '';
          msgElements.clear();
          document.getElementById('conv-pill').textContent = 'open';
          loadTurns();
        }
      });
      es.addEventListener('typing', (ev) => {
        const st = JSON.parse(ev.data);
        if (st.chat_id === activeChatId) {
          const c = chatsMap.get(activeChatId) || {};
          const ident = c.customer_phone || c.customer_bsuid || activeChatId;
          substatusEl.textContent = st.typing ? `${ident} • escribiendo…` : `${ident} • en línea`;
        }
      });
      es.onerror = () => { badgeEl.textContent = 'SSE reconectando…'; };
    }

    function showEntryError(msg) {
      document.getElementById('entry-error').textContent = msg || '';
    }

    async function openEntryScreen() {
      const overlay = document.getElementById('entry-overlay');
      const sel = document.getElementById('entry-tenant');
      const btn = document.getElementById('entry-btn');
      overlay.classList.add('open');
      document.getElementById('entry-phone').value = localStorage.getItem('sim_last_phone') || '';
      sel.innerHTML = '';
      btn.disabled = true;
      showEntryError('Cargando negocios del ARM…');
      const res = await fetch('/sim/negocios');
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showEntryError(data.detail || 'No se pudo leer la lista de negocios del ARM');
        const retry = document.createElement('option');
        retry.textContent = 'Sin negocios disponibles';
        retry.value = '';
        sel.appendChild(retry);
        return;
      }
      const lastTenant = localStorage.getItem('sim_last_tenant');
      (data.negocios || []).forEach((n) => {
        const opt = document.createElement('option');
        opt.value = n.tenantId;
        opt.textContent = `${n.nombre} (${n.tenantId})`;
        if (n.tenantId === lastTenant) opt.selected = true;
        sel.appendChild(opt);
      });
      showEntryError((data.negocios || []).length ? '' : 'El ARM no tiene negocios');
      btn.disabled = !(data.negocios || []).length;
    }

    async function submitEntry(ev) {
      ev.preventDefault();
      const btn = document.getElementById('entry-btn');
      const phone = document.getElementById('entry-phone').value;
      const tenant = document.getElementById('entry-tenant').value;
      btn.disabled = true;
      showEntryError('Entrando…');
      const res = await fetch('/sim/session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tenant_id: tenant, phone_number: phone })
      });
      const data = await res.json().catch(() => ({}));
      btn.disabled = false;
      if (!res.ok) {
        showEntryError(typeof data.detail === 'string' ? data.detail : 'No se pudo entrar al chat');
        return;
      }
      localStorage.setItem('sim_last_phone', phone);
      localStorage.setItem('sim_last_tenant', tenant);
      showEntryError('');
      await applySession(data.session);
    }

    async function applySession(session) {
      document.getElementById('entry-overlay').classList.remove('open');
      document.getElementById('session-label').textContent =
        `${session.tenant_name} · ${session.phone_number}`;
      chatsMap.clear();
      chatsMap.set(session.chat_id, {
        chat_id: session.chat_id,
        customer_name: `Cliente ${session.phone_number}`,
        customer_phone: session.phone_number,
        customer_bsuid: null
      });
      await selectChat(session.chat_id);
    }

    async function resetActiveChat() {
      if (!activeChatId) return;
      const ok = confirm(
        '¿Borrar toda la memoria y mensajes de esta conversación para empezar de cero?'
      );
      if (!ok) return;
      const btn = document.getElementById('reset-chat-btn');
      if (btn) btn.disabled = true;
      try {
        const res = await fetch(`/sim/chats/${encodeURIComponent(activeChatId)}/reset`, {
          method: 'POST',
        });
        if (!res.ok) {
          showToast('No se pudo borrar la memoria de la conversación');
          return;
        }
        messagesEl.innerHTML = '';
        msgElements.clear();
        clearQuote();
        clearPendingMedia();
        document.getElementById('conv-pill').textContent = 'open';
        await loadTurns();
        await selectChat(activeChatId);
        showToast('Memoria borrada: conversación reiniciada de cero');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function changeSession() {
      await fetch('/sim/session', { method: 'DELETE' });
      messagesEl.innerHTML = '';
      msgElements.clear();
      chatsMap.clear();
      activeChatId = '';
      document.getElementById('chat-list').innerHTML = '';
      document.getElementById('session-label').textContent = 'Sin sesión';
      await openEntryScreen();
    }

    (async () => {
      await loadScenarios();
      connectStream();
      const res = await fetch('/sim/session');
      const data = await res.json().catch(() => ({ session: null }));
      if (data.session) {
        await applySession(data.session);
      } else {
        await openEntryScreen();
      }
    })();
  </script>
</body>
</html>
"""
