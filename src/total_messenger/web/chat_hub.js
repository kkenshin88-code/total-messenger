// 통합 메신저 4구역 UI. 순수 DOM(createElement/textContent)만 쓴다. innerHTML 금지.
"use strict";

(() => {
  const PLATFORM_LABEL = { kakao: "카카오톡", telegram: "텔레그램" };
  const PII_LABEL = {
    resident_id: "주민등록번호",
    foreigner_id: "외국인등록번호",
    card: "카드번호",
  };
  const STALE_MS = 10 * 60 * 1000;

  const state = {
    csrf: "",
    rooms: new Map(), // "platform/room_id" -> room
    connectors: [],
    health: null,
    filter: "all",
    search: "",
    panes: [],
    focused: 0,
    split: false,
    tab: "files",
    limits: { max_files: 10, max_file_bytes: 20 * 1024 * 1024 },
    started: false,
    stream: null,
  };
  const STATUS_LABEL = {
    ok: "정상",
    connecting: "연결 중",
    disabled: "Business 연결 꺼짐",
    unauthorized: "토큰 거부됨",
    error: "오류",
  };
  const LOCK_ERRORS = {
    pin_format: "PIN은 숫자 4~12자리입니다.",
    pin_wrong: "PIN이 맞지 않습니다.",
    locked_out: "여러 번 틀려 잠시 잠겼습니다.",
    pin_already_set: "이미 PIN이 설정되어 있습니다.",
  };
  const TG_ERRORS = {
    token_format: "토큰 형식이 아닙니다.",
    token_rejected: "텔레그램이 토큰을 거부했습니다.",
    telegram_unreachable: "텔레그램 서버에 연결하지 못했습니다.",
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const key = (platform, roomId) => `${platform}/${roomId}`;

  function el(tag, opts = {}, children = []) {
    const node = document.createElement(tag);
    if (opts.cls) node.className = opts.cls;
    if (opts.text !== undefined) node.textContent = opts.text;
    if (opts.attrs) for (const [k, v] of Object.entries(opts.attrs)) node.setAttribute(k, v);
    for (const child of children) if (child) node.append(child);
    return node;
  }

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const b = crypto.getRandomValues(new Uint8Array(16));
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }

  function fmtTime(ms) {
    if (!ms) return "";
    const d = new Date(ms);
    const now = new Date();
    const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    return d.toDateString() === now.toDateString() ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  function fmtBytes(n) {
    if (n < 1024) return `${n}B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}KB`;
    return `${(n / 1024 / 1024).toFixed(1)}MB`;
  }

  // ── API ──────────────────────────────────────────────────
  class ApiError extends Error {
    constructor(status, data) {
      super(data && data.error ? data.error : `HTTP ${status}`);
      this.status = status;
      this.data = data || {};
    }
  }

  async function api(path, opts = {}) {
    const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
    if (init.method !== "GET") init.headers["X-CSRF-Token"] = state.csrf;
    if (opts.json !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.json);
    } else if (opts.form) {
      init.body = opts.form;
    }
    const res = await fetch(path, init);
    const ctype = res.headers.get("content-type") || "";
    const data = ctype.includes("application/json") ? await res.json() : null;
    if (res.status === 401 && !opts.auth) {
      if (data && data.error === "locked") {
        showLock(data.pin_set);
      } else {
        // 세션 만료: 페이지를 다시 열어 새 세션을 받는다.
        location.reload();
      }
      throw new ApiError(401, data);
    }
    if (!res.ok) throw new ApiError(res.status, data);
    return data;
  }

  // ── 부트스트랩 ───────────────────────────────────────────
  async function bootstrap() {
    const data = await api("/api/chat/bootstrap");
    state.csrf = data.csrf;
    state.connectors = data.connectors;
    state.limits = data.limits || state.limits;
    state.rooms.clear();
    for (const r of data.rooms) state.rooms.set(key(r.platform, r.room_id), r);
    renderStatus();
    renderRooms();
    for (const pane of state.panes) if (pane.key) loadPane(pane, pane.key);
    return data.last_event_id;
  }

  // ── 상태 표시 ────────────────────────────────────────────
  async function refreshHealth() {
    try {
      const res = await fetch("/healthz", { credentials: "same-origin" });
      state.health = await res.json();
    } catch {
      state.health = null;
    }
    renderStatus();
  }

  function renderStatus() {
    const box = $("#connector-status");
    box.replaceChildren();
    for (const c of state.connectors) {
      const h = state.health && state.health.connectors ? state.health.connectors[c.platform] : null;
      let level = "ok";
      let tip = STATUS_LABEL[c.last_status] || "정상";
      if (c.last_status === "connecting") {
        level = "warn";
      } else if (c.last_status && c.last_status !== "ok") {
        level = "bad";
      } else if (!h || !h.ok) {
        level = "bad";
        tip = "헬스체크 실패";
      } else if (c.mode === "live" && h.last_inbound_ms && Date.now() - h.last_inbound_ms > STALE_MS) {
        level = "warn";
        tip = "10분 넘게 수신 없음";
      }
      const item = el("span", { cls: "status-item", attrs: { title: tip } }, [
        el("span", { cls: `dot ${level}` }),
        el("span", { text: `${PLATFORM_LABEL[c.platform] || c.platform} (${c.mode})` }),
      ]);
      box.append(item);
    }
  }

  // ── Zone 2: 방 목록 ──────────────────────────────────────
  function sortedRooms() {
    const q = state.search.trim().toLowerCase();
    return [...state.rooms.values()]
      .filter((r) => state.filter === "all" || r.platform === state.filter)
      .filter((r) => !q || r.name.toLowerCase().includes(q))
      .sort((a, b) => b.is_favorite - a.is_favorite || b.last_msg_ms - a.last_msg_ms);
  }

  function renderRooms() {
    const list = $("#room-list");
    const shown = new Set(state.panes.map((p) => p.key).filter(Boolean));
    list.replaceChildren();
    for (const r of sortedRooms()) {
      const k = key(r.platform, r.room_id);
      const li = el("li", { cls: `room${shown.has(k) ? " selected" : ""}`, attrs: { "data-key": k } }, [
        el("span", { cls: `pf ${r.platform}`, attrs: { title: PLATFORM_LABEL[r.platform] || "" } }),
        el("span", { cls: "room-name", text: `${r.is_favorite ? "★ " : ""}${r.name}` }),
        el("span", { cls: "room-time", text: fmtTime(r.last_msg_ms) }),
        el("span", { cls: "room-preview", text: r.last_preview }),
        r.unread_count > 0 ? el("span", { cls: "badge", text: String(r.unread_count) }) : el("span"),
      ]);
      li.addEventListener("click", () => openRoom(k));
      list.append(li);
    }
  }

  // ── Zone 3: 대화창 ───────────────────────────────────────
  function createPane(index) {
    const node = $("#pane-template").content.firstElementChild.cloneNode(true);
    const pane = {
      index,
      el: node,
      key: null,
      messages: new Map(),
      oldestId: null,
      pendingForce: null,
      files: [],
    };
    node.addEventListener("mousedown", () => focusPane(index));
    node.addEventListener("focusin", () => focusPane(index));

    const input = $(".input", node);
    const fileInput = $(".file-input", node);
    input.addEventListener("keydown", (ev) => {
      if (ev.key !== "Enter" || ev.shiftKey) return;
      if (ev.isComposing || ev.keyCode === 229) return; // 한글 조합 중 전송 금지
      ev.preventDefault();
      submitPane(pane);
    });
    $(".composer", node).addEventListener("submit", (ev) => {
      ev.preventDefault();
      submitPane(pane);
    });
    fileInput.addEventListener("change", () => {
      const files = [...fileInput.files];
      const tooBig = files.find((f) => f.size > state.limits.max_file_bytes);
      if (files.length > state.limits.max_files) {
        flash(pane, `첨부는 최대 ${state.limits.max_files}개입니다.`);
        fileInput.value = "";
      } else if (tooBig) {
        flash(pane, `${tooBig.name}: 파일당 ${fmtBytes(state.limits.max_file_bytes)}까지 보낼 수 있습니다.`);
        fileInput.value = "";
      }
      $(".file-count", node).textContent = fileInput.files.length ? `${fileInput.files.length}개` : "";
    });
    $(".fav", node).addEventListener("click", async () => {
      const room = pane.key && state.rooms.get(pane.key);
      if (!room) return;
      await api(`/api/chat/rooms/${encodeURIComponent(room.platform)}/${encodeURIComponent(room.room_id)}/favorite`, {
        method: "POST",
        json: { value: !room.is_favorite },
      });
    });
    $(".load-older", node).addEventListener("click", () => loadOlder(pane));
    $(".pii-force", node).addEventListener("click", () => {
      const pending = pane.pendingForce;
      hidePii(pane);
      if (pending) doSend(pane, pending, true);
    });
    $(".pii-cancel", node).addEventListener("click", () => hidePii(pane));
    return pane;
  }

  function focusPane(index) {
    if (state.focused === index) return;
    state.focused = index;
    for (const p of state.panes) p.el.classList.toggle("focused", p.index === index);
    renderDrawer();
  }

  function setSplit(on) {
    state.split = on;
    const chats = $("#chats");
    chats.classList.toggle("split", on);
    $("#split-toggle").setAttribute("aria-pressed", String(on));
    if (on && state.panes.length < 2) {
      const pane = createPane(1);
      state.panes.push(pane);
      chats.append(pane.el);
    }
    if (!on && state.panes.length > 1) {
      const removed = state.panes.pop();
      removed.el.remove();
      state.focused = 0;
    }
    if (on) focusPane(1);
    for (const p of state.panes) p.el.classList.toggle("focused", state.split && p.index === state.focused);
    renderRooms();
    renderDrawer();
  }

  function openRoom(k) {
    const pane = state.panes[state.focused] || state.panes[0];
    loadPane(pane, k);
  }

  function clearPane(pane) {
    pane.key = null;
    pane.messages.clear();
    pane.oldestId = null;
    hidePii(pane);
    $(".pane-title", pane.el).textContent = "방을 선택하세요";
    $(".pane-platform", pane.el).className = "pane-platform";
    for (const sel of [".input", ".send", ".fav"]) $(sel, pane.el).disabled = true;
    $(".messages", pane.el).replaceChildren();
    $(".load-older", pane.el).classList.add("hidden");
  }

  async function loadPane(pane, k) {
    const room = state.rooms.get(k);
    if (!room) return;
    pane.key = k;
    pane.messages.clear();
    pane.oldestId = null;
    hidePii(pane);
    $(".pane-title", pane.el).textContent = room.name;
    const pf = $(".pane-platform", pane.el);
    pf.className = `pane-platform ${room.platform}`;
    pf.title = PLATFORM_LABEL[room.platform] || "";
    for (const sel of [".input", ".send", ".fav"]) $(sel, pane.el).disabled = false;
    $(".fav", pane.el).textContent = room.is_favorite ? "★" : "☆";
    $(".messages", pane.el).replaceChildren();
    renderRooms();
    const data = await api(roomUrl(room, "messages"));
    if (pane.key !== k) return;
    for (const m of data.messages) pane.messages.set(m.id, m);
    pane.oldestId = data.messages.length ? data.messages[0].id : null;
    $(".load-older", pane.el).classList.toggle("hidden", data.messages.length < 50);
    renderMessages(pane, true);
    markRead(room);
    renderDrawer();
  }

  async function loadOlder(pane) {
    const room = pane.key && state.rooms.get(pane.key);
    if (!room || pane.oldestId === null) return;
    const list = $(".messages", pane.el);
    const prevHeight = list.scrollHeight;
    const data = await api(`${roomUrl(room, "messages")}?before_id=${pane.oldestId}`);
    for (const m of data.messages) pane.messages.set(m.id, m);
    if (data.messages.length) pane.oldestId = data.messages[0].id;
    $(".load-older", pane.el).classList.toggle("hidden", data.messages.length < 50);
    renderMessages(pane, false);
    list.scrollTop = list.scrollHeight - prevHeight;
  }

  function roomUrl(room, suffix) {
    return `/api/chat/rooms/${encodeURIComponent(room.platform)}/${encodeURIComponent(room.room_id)}/${suffix}`;
  }

  function stateLabel(m) {
    if (m.direction !== "out") return "";
    return { pending: "보내는 중", sent: "전송됨", delivered: "✓", failed: "실패" }[m.state] || m.state;
  }

  function renderMessage(m) {
    const li = el("li", { cls: `msg ${m.direction}${m.state === "failed" ? " failed" : ""}`, attrs: { "data-id": String(m.id) } });
    if (m.direction === "in" && m.sender_name) li.append(el("span", { cls: "sender", text: m.sender_name }));
    if (m.body) li.append(document.createTextNode(m.body));
    for (const a of m.attachments || []) {
      const url = `/api/chat/media/${m.id}/${a.idx}`;
      if (m.direction === "out" && a.mime && a.mime.startsWith("image/")) {
        li.append(el("img", { cls: "thumb", attrs: { src: url, alt: a.name, loading: "lazy" } }));
      }
      li.append(el("a", { cls: "file-link", text: `📄 ${a.name} (${fmtBytes(a.size)})`, attrs: { href: url, download: a.name } }));
    }
    const meta = el("span", { cls: "meta", text: [fmtTime(m.msg_ms), stateLabel(m)].filter(Boolean).join(" · ") });
    if (m.direction === "out" && m.state === "failed") {
      const btn = el("button", { cls: "retry", text: "재시도", attrs: { type: "button" } });
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          await api("/api/chat/retry", { method: "POST", json: { message_id: m.id } });
        } catch {
          btn.disabled = false;
        }
      });
      meta.append(btn);
    }
    li.append(meta);
    return li;
  }

  function renderMessages(pane, scrollToEnd) {
    const list = $(".messages", pane.el);
    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
    const sorted = [...pane.messages.values()].sort((a, b) => a.msg_ms - b.msg_ms || a.id - b.id);
    list.replaceChildren(...sorted.map(renderMessage));
    if (scrollToEnd || nearBottom) list.scrollTop = list.scrollHeight;
  }

  function flash(pane, text) {
    const box = $(".pii-warning", pane.el);
    $(".pii-text", box).textContent = text;
    $(".pii-force", box).classList.add("hidden");
    box.classList.remove("hidden");
    setTimeout(() => box.classList.add("hidden"), 4000);
  }

  function hidePii(pane) {
    pane.pendingForce = null;
    $(".pii-warning", pane.el).classList.add("hidden");
    $(".pii-force", pane.el).classList.remove("hidden");
  }

  function submitPane(pane) {
    const room = pane.key && state.rooms.get(pane.key);
    if (!room) return;
    const input = $(".input", pane.el);
    const fileInput = $(".file-input", pane.el);
    const body = input.value.trim();
    const files = [...fileInput.files];
    if (!body && !files.length) return;
    const draft = { room, body, files, clientRef: uuid() };
    input.value = "";
    fileInput.value = "";
    $(".file-count", pane.el).textContent = "";
    doSend(pane, draft, false);
  }

  async function doSend(pane, draft, force) {
    const { room, body, files, clientRef } = draft;
    try {
      if (files.length) {
        const form = new FormData();
        form.append("platform", room.platform);
        form.append("room_id", room.room_id);
        form.append("body", body);
        form.append("client_ref", clientRef);
        if (force) form.append("force", "1");
        for (const f of files) form.append("files", f, f.name);
        await api("/api/chat/send", { method: "POST", form });
      } else {
        await api("/api/chat/send", {
          method: "POST",
          json: { platform: room.platform, room_id: room.room_id, body, client_ref: clientRef, force },
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 422) {
        pane.pendingForce = draft;
        const kinds = (err.data.kinds || []).map((k) => PII_LABEL[k] || k).join(", ");
        const box = $(".pii-warning", pane.el);
        $(".pii-text", box).textContent = `개인정보(${kinds})가 들어 있어요. 그래도 보낼까요?`;
        box.classList.remove("hidden");
        $(".input", pane.el).value = body;
      } else {
        $(".input", pane.el).value = body;
        flash(pane, `보내지 못했어요 (${err.message})`);
      }
    }
  }

  // ── 읽음 처리 ────────────────────────────────────────────
  const readTimers = new Map();
  function markRead(room) {
    if (!room || !room.unread_count || document.hidden) return;
    const k = key(room.platform, room.room_id);
    clearTimeout(readTimers.get(k));
    readTimers.set(
      k,
      setTimeout(() => api(roomUrl(room, "read"), { method: "POST", json: {} }).catch(() => {}), 300),
    );
  }

  // ── Zone 4: 자료함·메모·패킷 로그 ────────────────────────
  function focusedRoom() {
    const pane = state.panes[state.focused];
    return pane && pane.key ? state.rooms.get(pane.key) : null;
  }

  function renderDrawer() {
    for (const t of document.querySelectorAll(".tab")) t.classList.toggle("active", t.dataset.tab === state.tab);
    for (const p of document.querySelectorAll(".tab-panel")) p.classList.toggle("hidden", p.dataset.panel !== state.tab);
    const room = focusedRoom();
    const pane = state.panes[state.focused];

    const files = $("#file-list");
    files.replaceChildren();
    if (pane) {
      for (const m of [...pane.messages.values()].reverse()) {
        for (const a of m.attachments || []) {
          files.append(
            el("li", {}, [
              el("a", { text: a.name, attrs: { href: `/api/chat/media/${m.id}/${a.idx}`, download: a.name } }),
              el("span", { cls: "hint", text: ` ${fmtBytes(a.size)} · ${fmtTime(m.msg_ms)}` }),
            ]),
          );
        }
      }
    }
    if (!files.childElementCount) files.append(el("li", { cls: "hint", text: "이 방의 첨부가 없습니다." }));

    const memo = $("#memo-text");
    $("#memo-room").textContent = room ? `${room.name} 메모` : "방을 선택하세요";
    memo.disabled = !room;
    $("#memo-save").disabled = !room;
    if (room && document.activeElement !== memo) memo.value = room.note || "";

    if (state.tab === "packets") loadPackets();
    if (state.tab === "settings") loadSettings();
  }

  // ── 설정 ────────────────────────────────────────────────
  function renderSettings(view) {
    const tg = view.telegram;
    $("#tg-mode").textContent = tg.mode === "live" ? "실제 봇" : "Mock (토큰 없음)";
    $("#tg-status").textContent = STATUS_LABEL[tg.status] || tg.status || "-";
    $("#tg-bot").textContent = tg.bot_username ? `@${tg.bot_username}` : "-";
    const c = tg.connection;
    let conn = "아직 없음 (텔레그램 앱에서 봇을 Business에 연결하세요)";
    if (c.connected) {
      conn = `${c.user_name || "연결됨"} · ${c.enabled ? "켜짐" : "꺼짐"} · 답장 권한 ${c.can_reply ? "있음" : "없음"}`;
    }
    $("#tg-conn").textContent = tg.mode === "live" ? conn : "-";
    $("#tg-clear").disabled = !tg.configured;
  }

  async function loadSettings() {
    try {
      renderSettings(await api("/api/settings"));
    } catch {
      /* 잠김 등은 api()가 처리 */
    }
  }

  async function saveTelegram(ev) {
    ev.preventDefault();
    const input = $("#tg-token");
    const token = input.value.trim();
    if (!token) return;
    $("#tg-error").textContent = "";
    $("#tg-save").disabled = true;
    try {
      renderSettings(await api("/api/settings/telegram", { method: "POST", json: { token } }));
      input.value = "";
    } catch (err) {
      $("#tg-error").textContent = TG_ERRORS[err.message] || `저장하지 못했습니다 (${err.message})`;
    } finally {
      $("#tg-save").disabled = false;
    }
  }

  async function clearTelegram() {
    $("#tg-error").textContent = "";
    try {
      renderSettings(await api("/api/settings/telegram/clear", { method: "POST", json: {} }));
    } catch (err) {
      $("#tg-error").textContent = `해제하지 못했습니다 (${err.message})`;
    }
  }

  // ── 잠금 ────────────────────────────────────────────────
  let lockMode = "unlock";
  function showLock(pinSet) {
    lockMode = pinSet ? "unlock" : "setup";
    if (state.stream) {
      state.stream.close();
      state.stream = null;
    }
    // 잠글 때 화면에 남은 입력(토큰 등)을 지운다.
    $("#tg-token").value = "";
    $("#tg-error").textContent = "";
    $("#lock-title").textContent = pinSet ? "허브 잠금 해제" : "PIN 만들기";
    $("#lock-hint").textContent = pinSet
      ? "PIN을 입력하세요."
      : "처음 실행입니다. 허브를 잠글 숫자 PIN(4~12자리)을 정하세요.";
    $("#lock-pin2").classList.toggle("hidden", pinSet);
    $("#lock-submit").textContent = pinSet ? "열기" : "PIN 저장";
    $("#lock-error").textContent = "";
    $("#lock-overlay").classList.remove("hidden");
    $("#lock-pin").value = "";
    $("#lock-pin2").value = "";
    $("#lock-pin").focus();
  }

  async function submitLock(ev) {
    ev.preventDefault();
    const pin = $("#lock-pin").value;
    if (lockMode === "setup" && pin !== $("#lock-pin2").value) {
      $("#lock-error").textContent = "두 PIN이 다릅니다.";
      return;
    }
    const path = lockMode === "setup" ? "/api/auth/setup" : "/api/auth/unlock";
    try {
      await api(path, { method: "POST", json: { pin }, auth: true });
    } catch (err) {
      let text = LOCK_ERRORS[err.message] || `실패했습니다 (${err.message})`;
      if (err.data && err.data.retry_after) text += ` ${err.data.retry_after}초 뒤에 다시 시도하세요.`;
      $("#lock-error").textContent = text;
      $("#lock-pin").value = "";
      return;
    }
    $("#lock-overlay").classList.add("hidden");
    $("#lock-pin").value = "";
    $("#lock-pin2").value = "";
    await startApp();
  }

  async function lockNow() {
    await api("/api/auth/lock", { method: "POST", json: {}, auth: true }).catch(() => {});
    showLock(true);
  }

  async function loadPackets() {
    const data = await api("/api/chat/packets");
    const list = $("#packet-list");
    list.replaceChildren(
      ...data.packets.map((p) =>
        el("li", {}, [
          el("span", { cls: `code${p.status_code >= 400 ? " err" : ""}`, text: String(p.status_code) }),
          el("span", { text: `${p.direction} ${p.endpoint} · ${p.latency_ms}ms · ${fmtTime(p.created_ms)}` }),
          el("span", { cls: "sum", text: p.summary }),
        ]),
      ),
    );
    if (!data.packets.length) list.append(el("li", { cls: "hint", text: "기록이 없습니다." }));
  }

  // ── SSE ─────────────────────────────────────────────────
  function connectStream(lastEventId) {
    const live = $("#live-state");
    // 첫 연결만 ?last=로 시작점을 알려 주고, 재연결은 브라우저가 Last-Event-ID를 보낸다.
    if (state.stream) state.stream.close();
    const es = new EventSource(`/api/chat/stream?last=${lastEventId}`);
    state.stream = es;
    es.addEventListener("open", () => {
      live.textContent = "실시간";
    });
    es.addEventListener("error", () => {
      live.textContent = "재연결 중…";
    });
    es.addEventListener("message", (ev) => {
      const m = JSON.parse(ev.data);
      const k = key(m.platform, m.room_id);
      for (const pane of state.panes) {
        if (pane.key !== k) continue;
        pane.messages.set(m.id, m);
        renderMessages(pane, false);
        if (m.direction === "in") markRead(state.rooms.get(k));
      }
      renderDrawer();
    });
    es.addEventListener("room", (ev) => {
      const r = JSON.parse(ev.data);
      const k = key(r.platform, r.room_id);
      state.rooms.set(k, r);
      for (const pane of state.panes) {
        if (pane.key !== k) continue;
        $(".pane-title", pane.el).textContent = r.name;
        $(".fav", pane.el).textContent = r.is_favorite ? "★" : "☆";
        if (r.unread_count) markRead(r);
      }
      renderRooms();
    });
    es.addEventListener("room_removed", (ev) => {
      const r = JSON.parse(ev.data);
      const k = key(r.platform, r.room_id);
      state.rooms.delete(k);
      for (const pane of state.panes) if (pane.key === k) clearPane(pane);
      renderRooms();
      renderDrawer();
    });
    es.addEventListener("connector", (ev) => {
      const c = JSON.parse(ev.data);
      const found = state.connectors.find((x) => x.platform === c.platform);
      if (found) Object.assign(found, c);
      else state.connectors.push(c);
      renderStatus();
      if (state.tab === "settings") loadSettings();
    });
    es.addEventListener("reset", () => {
      bootstrap().catch(() => {});
    });
  }

  // ── 시작 ────────────────────────────────────────────────
  function wireStatic() {
    for (const btn of document.querySelectorAll(".rail-btn")) {
      btn.addEventListener("click", () => {
        state.filter = btn.dataset.platform;
        for (const b of document.querySelectorAll(".rail-btn")) b.classList.toggle("active", b === btn);
        renderRooms();
      });
    }
    $("#room-search").addEventListener("input", (ev) => {
      state.search = ev.target.value;
      renderRooms();
    });
    $("#split-toggle").addEventListener("click", () => setSplit(!state.split));
    for (const t of document.querySelectorAll(".tab")) {
      t.addEventListener("click", () => {
        state.tab = t.dataset.tab;
        renderDrawer();
      });
    }
    $("#memo-save").addEventListener("click", async () => {
      const room = focusedRoom();
      if (!room) return;
      await api(roomUrl(room, "note"), { method: "POST", json: { note: $("#memo-text").value } });
    });
    $("#packets-refresh").addEventListener("click", () => loadPackets());
    $("#lock-form").addEventListener("submit", submitLock);
    $("#lock-btn").addEventListener("click", lockNow);
    $("#tg-form").addEventListener("submit", saveTelegram);
    $("#tg-clear").addEventListener("click", clearTelegram);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) for (const p of state.panes) if (p.key) markRead(state.rooms.get(p.key));
    });
  }

  async function startApp() {
    const lastId = await bootstrap();
    connectStream(lastId);
    if (!state.started) {
      state.started = true;
      const first = sortedRooms()[0];
      if (first) loadPane(state.panes[0], key(first.platform, first.room_id));
      refreshHealth();
      setInterval(refreshHealth, 30_000);
    }
  }

  async function main() {
    wireStatic();
    const pane = createPane(0);
    state.panes.push(pane);
    $("#chats").append(pane.el);
    const auth = await api("/api/auth/state", { auth: true });
    state.csrf = auth.csrf;
    if (!auth.authed) {
      showLock(auth.pin_set);
      return;
    }
    await startApp();
  }

  main().catch((err) => {
    $("#live-state").textContent = `시작 실패: ${err.message}`;
  });
})();
