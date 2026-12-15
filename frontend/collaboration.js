/**
 * CAD Studio - Real-Time Multi-User Collaboration Client
 * Enables multiple engineers to work on the same CAD DWG drawing concurrently:
 * - Live presence & active collaborator badges in header
 * - Shared live cursors across CAD viewports
 * - Synchronized sheet view tracking
 * - Real-time notification when an engineer edits or exports DWG
 * - Instant review chat & technical discussion drawer (with HTTP sync fallback)
 */

(function () {
  'use strict';

  // State
  let ws = null;
  let activeDocId = null;
  let currentSelf = null;
  let collaborators = new Map(); // user_id -> user data
  let cursorThrottleTimer = null;
  let pingInterval = null;
  const seenMessageIds = new Set();

  function getCurrentDocId() {
    return window.doc || document.getElementById('docSelect')?.value || 'general';
  }

  // Local user profile from storage
  function getLocalUser() {
    try {
      const saved = localStorage.getItem('cad_collab_profile');
      if (saved) return JSON.parse(saved);
    } catch (e) {}
    const randId = 'eng_' + Math.random().toString(36).substring(2, 8);
    const randNum = Math.floor(100 + Math.random() * 900);
    const profile = {
      user_id: randId,
      user_name: 'Kỹ sư CAD #' + randNum,
      user_role: 'Kỹ sư cơ khí',
      user_color: '',
    };
    saveLocalUser(profile);
    return profile;
  }

  function saveLocalUser(profile) {
    try {
      localStorage.setItem('cad_collab_profile', JSON.stringify(profile));
    } catch (e) {}
  }

  // Inject UI Styles
  function injectStyles() {
    if (document.getElementById('collabStyles')) return;
    const style = document.createElement('style');
    style.id = 'collabStyles';
    style.textContent = `
      /* Collaboration Bar in Header */
      .collab-header-widget {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        background: #ffffff;
        border: 1px solid #cbd5e1;
        border-radius: 20px;
        padding: 3px 12px 3px 6px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.06);
        font-size: 13px;
        margin-right: 8px;
      }
      .collab-avatar-stack {
        display: inline-flex;
        align-items: center;
        margin-right: 4px;
      }
      .collab-avatar {
        width: 26px;
        height: 26px;
        border-radius: 50%;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        color: #ffffff;
        font-weight: 700;
        font-size: 11px;
        border: 2px solid #ffffff;
        margin-left: -6px;
        cursor: pointer;
        transition: transform 0.15s ease, z-index 0.15s ease;
        position: relative;
        box-shadow: 0 1px 2px rgba(0,0,0,0.15);
      }
      .collab-avatar:first-child { margin-left: 0; }
      .collab-avatar:hover { transform: scale(1.18); z-index: 10; }
      .collab-status-dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background: #10b981;
        display: inline-block;
        box-shadow: 0 0 0 2px rgba(16,185,129,0.25);
      }
      .collab-label {
        color: #334155;
        font-weight: 600;
        cursor: pointer;
      }
      .collab-label:hover { color: #2563eb; }

      /* Live Cursors on CAD Viewport */
      .collab-cursor-layer {
        position: absolute;
        top: 0;
        left: 0;
        width: 100%;
        height: 100%;
        pointer-events: none;
        z-index: 50;
        overflow: hidden;
      }
      .collab-remote-cursor {
        position: absolute;
        pointer-events: none;
        transform: translate(0, 0);
        transition: left 0.08s linear, top 0.08s linear;
        z-index: 60;
        display: flex;
        flex-direction: column;
        align-items: flex-start;
      }
      .collab-cursor-pointer {
        width: 18px;
        height: 18px;
        filter: drop-shadow(0 2px 4px rgba(0,0,0,0.3));
      }
      .collab-cursor-tag {
        font-size: 11px;
        font-weight: 700;
        color: #ffffff;
        padding: 2px 7px;
        border-radius: 4px;
        white-space: nowrap;
        margin-top: -2px;
        margin-left: 12px;
        box-shadow: 0 2px 6px rgba(0,0,0,0.2);
        line-height: 1.2;
      }

      /* Live Activity Toast */
      .collab-toast-container {
        position: fixed;
        bottom: 24px;
        left: 24px;
        z-index: 9999;
        display: flex;
        flex-direction: column;
        gap: 8px;
        max-width: 420px;
        pointer-events: none;
      }
      .collab-toast {
        background: #ffffff;
        border-left: 4px solid #2563eb;
        border-radius: 8px;
        padding: 12px 16px;
        box-shadow: 0 4px 16px rgba(0,0,0,0.12), 0 1px 3px rgba(0,0,0,0.06);
        pointer-events: auto;
        display: flex;
        align-items: flex-start;
        gap: 12px;
        animation: collabToastSlideIn 0.25s ease-out;
        font-size: 13px;
        color: #1e293b;
      }
      @keyframes collabToastSlideIn {
        from { opacity: 0; transform: translateY(12px); }
        to { opacity: 1; transform: translateY(0); }
      }
      .collab-toast.success { border-left-color: #16a34a; }
      .collab-toast.editing { border-left-color: #f59e0b; }
      .collab-toast-btn {
        background: #2563eb;
        color: #ffffff;
        border: none;
        padding: 5px 12px;
        border-radius: 6px;
        font-weight: 700;
        font-size: 12px;
        cursor: pointer;
        margin-top: 6px;
      }

      /* Chat / Notes Floating Drawer */
      .collab-chat-toggle-btn {
        position: fixed;
        bottom: 24px;
        right: 24px;
        z-index: 99999;
        background: #2563eb;
        color: #ffffff;
        border: none;
        border-radius: 28px;
        padding: 11px 20px;
        font-weight: 700;
        font-size: 13.5px;
        box-shadow: 0 6px 18px rgba(37,99,235,0.4);
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        gap: 8px;
        transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1);
      }
      .collab-chat-toggle-btn:hover {
        background: #1d4ed8;
        transform: translateY(-2px);
        box-shadow: 0 8px 22px rgba(37,99,235,0.5);
      }
      .collab-chat-badge {
        background: #ef4444;
        color: #ffffff;
        font-size: 11px;
        padding: 1px 7px;
        border-radius: 999px;
        font-weight: 800;
        animation: collabPulse 1.5s infinite;
      }
      @keyframes collabPulse {
        0%, 100% { transform: scale(1); }
        50% { transform: scale(1.15); }
      }
      .collab-drawer {
        position: fixed;
        bottom: 80px;
        right: 24px;
        width: 380px;
        height: 520px;
        max-width: calc(100vw - 32px);
        max-height: calc(100vh - 100px);
        background: #ffffff;
        border: 1px solid #cbd5e1;
        border-radius: 14px;
        box-shadow: 0 16px 36px rgba(0,0,0,0.22);
        z-index: 99999;
        display: flex;
        flex-direction: column;
        overflow: hidden;
        animation: collabDrawerOpen 0.2s cubic-bezier(0.16, 1, 0.3, 1);
      }
      @keyframes collabDrawerOpen {
        from { opacity: 0; transform: translateY(12px) scale(0.98); }
        to { opacity: 1; transform: translateY(0) scale(1); }
      }
      .collab-drawer-header {
        background: #0f172a;
        color: #ffffff;
        padding: 12px 16px;
        display: flex;
        justify-content: space-between;
        align-items: center;
        border-bottom: 1px solid #1e293b;
      }
      .collab-drawer-title { font-weight: 700; font-size: 13.5px; }
      .collab-drawer-close { background: none; border: none; color: #94a3b8; font-size: 18px; cursor: pointer; padding: 2px 6px; }
      .collab-drawer-close:hover { color: #ffffff; }
      
      .collab-room-bar {
        background: #f8fafc;
        border-bottom: 1px solid #e2e8f0;
        padding: 6px 14px;
        font-size: 11.5px;
        color: #475569;
        display: flex;
        justify-content: space-between;
        align-items: center;
      }
      .collab-conn-pill {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        font-size: 10.5px;
        font-weight: 700;
        padding: 2px 7px;
        border-radius: 999px;
      }
      .collab-conn-pill.online {
        background: #dcfce7;
        color: #15803d;
      }
      .collab-conn-pill.offline {
        background: #f1f5f9;
        color: #64748b;
      }
      .collab-conn-pill.connecting {
        background: #fef3c7;
        color: #b45309;
      }
      .collab-user-btn {
        background: rgba(255,255,255,0.12);
        color: #f1f5f9;
        border: 1px solid rgba(255,255,255,0.22);
        border-radius: 5px;
        padding: 2px 8px;
        font-size: 11px;
        cursor: pointer;
        font-weight: 600;
        display: inline-flex;
        align-items: center;
        gap: 4px;
      }
      .collab-user-btn:hover {
        background: rgba(255,255,255,0.25);
      }

      .collab-drawer-messages {
        flex: 1;
        padding: 12px;
        overflow-y: auto;
        display: flex;
        flex-direction: column;
        gap: 10px;
        background: #f8fafc;
      }
      .collab-msg-bubble {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 9px;
        padding: 8px 11px;
        font-size: 12.5px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.03);
      }
      .collab-msg-header {
        display: flex;
        justify-content: space-between;
        font-size: 11px;
        margin-bottom: 4px;
      }
      .collab-msg-author { font-weight: 700; }
      .collab-msg-time { color: #94a3b8; }
      .collab-msg-text { color: #1e293b; line-height: 1.45; word-break: break-word; }
      .collab-msg-system {
        background: #f1f5f9;
        color: #64748b;
        font-size: 11px;
        padding: 6px 10px;
        border-radius: 6px;
        text-align: center;
        font-style: italic;
      }
      .collab-drawer-footer {
        padding: 10px 12px;
        border-top: 1px solid #e2e8f0;
        display: flex;
        gap: 8px;
        background: #ffffff;
      }
      .collab-input {
        flex: 1;
        padding: 8px 12px;
        border: 1px solid #cbd5e1;
        border-radius: 7px;
        font-size: 12.5px;
        outline: none;
      }
      .collab-input:focus {
        border-color: #2563eb;
        box-shadow: 0 0 0 2px rgba(37,99,235,0.15);
      }
      .collab-send-btn {
        background: #2563eb;
        color: #ffffff;
        border: none;
        border-radius: 7px;
        padding: 0 16px;
        font-weight: 700;
        font-size: 12.5px;
        cursor: pointer;
        transition: background 0.15s;
      }
      .collab-send-btn:hover {
        background: #1d4ed8;
      }
    `;
    document.head.appendChild(style);
  }

  // Create Toast
  function showToast(contentHtml, type = 'info', actionBtn = null) {
    let container = document.getElementById('collabToastContainer');
    if (!container) {
      container = document.createElement('div');
      container.id = 'collabToastContainer';
      container.className = 'collab-toast-container';
      document.body.appendChild(container);
    }
    const toast = document.createElement('div');
    toast.className = `collab-toast ${type}`;
    const body = document.createElement('div');
    body.style.flex = '1';
    body.innerHTML = contentHtml;
    if (actionBtn) {
      body.appendChild(actionBtn);
    }
    toast.appendChild(body);
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transition = 'opacity 0.3s';
      setTimeout(() => toast.remove(), 300);
    }, 7000);
  }

  // Ensure Viewport Layer for Remote Cursors
  function ensureCursorLayer() {
    const vp = document.getElementById('viewport');
    if (!vp) return null;
    vp.style.position = 'relative';
    let layer = document.getElementById('collabCursorLayer');
    if (!layer) {
      layer = document.createElement('div');
      layer.id = 'collabCursorLayer';
      layer.className = 'collab-cursor-layer';
      vp.appendChild(layer);

      // Track local mouse movement over viewport
      vp.addEventListener('mousemove', (e) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) return;
        if (cursorThrottleTimer) return;
        cursorThrottleTimer = setTimeout(() => {
          cursorThrottleTimer = null;
        }, 50);

        const rect = vp.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        const xPercent = ((e.clientX - rect.left) / rect.width) * 100;
        const yPercent = ((e.clientY - rect.top) / rect.height) * 100;

        ws.send(JSON.stringify({
          type: 'cursor_move',
          x: Math.round(xPercent * 10) / 10,
          y: Math.round(yPercent * 10) / 10,
        }));
      });

      // Hide cursor when leaving
      vp.addEventListener('mouseleave', () => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'cursor_move', x: -1, y: -1 }));
        }
      });
    }
    return layer;
  }

  // Render Remote Cursor
  function updateRemoteCursor(data) {
    const layer = ensureCursorLayer();
    if (!layer) return;
    const cursorId = 'collab_cur_' + data.user_id;
    let el = document.getElementById(cursorId);

    if (data.x < 0 || data.y < 0) {
      if (el) el.remove();
      return;
    }

    if (!el) {
      el = document.createElement('div');
      el.id = cursorId;
      el.className = 'collab-remote-cursor';
      el.innerHTML = `
        <svg class="collab-cursor-pointer" viewBox="0 0 24 24" fill="${data.user_color || '#2563eb'}" stroke="#ffffff" stroke-width="1.5">
          <path d="M5.5 3.21V20.8c0 .45.54.67.85.35l4.86-4.86a.5.5 0 0 1 .35-.15h6.87a.5.5 0 0 0 .35-.85L6.35 2.85a.5.5 0 0 0-.85.36z"/>
        </svg>
        <span class="collab-cursor-tag" style="background:${data.user_color || '#2563eb'}">${data.user_name}</span>
      `;
      layer.appendChild(el);
    }

    el.style.left = `${data.x}%`;
    el.style.top = `${data.y}%`;
  }

  // Render Top Header Widget
  function renderHeaderWidget() {
    const actions = document.querySelector('.header-actions');
    if (!actions) return;

    let widget = document.getElementById('collabHeaderWidget');
    if (!widget) {
      widget = document.createElement('div');
      widget.id = 'collabHeaderWidget';
      widget.className = 'collab-header-widget';
      actions.prepend(widget);
    }

    const count = collaborators.size + 1; // others + self
    const stack = document.createElement('div');
    stack.className = 'collab-avatar-stack';

    // Add self
    if (currentSelf) {
      const selfAv = document.createElement('div');
      selfAv.className = 'collab-avatar';
      selfAv.style.background = currentSelf.user_color || '#2563eb';
      selfAv.textContent = (currentSelf.user_name || 'B').trim()[0].toUpperCase();
      selfAv.title = `Bạn: ${currentSelf.user_name} (${currentSelf.user_role}) - Bấm để đổi tên`;
      selfAv.onclick = promptRenameUser;
      stack.appendChild(selfAv);
    }

    // Add others
    collaborators.forEach((user) => {
      const av = document.createElement('div');
      av.className = 'collab-avatar';
      av.style.background = user.user_color || '#16a34a';
      av.textContent = (user.user_name || 'K').trim()[0].toUpperCase();
      const sheetInfo = user.active_sheet_title ? ` · Đang xem: ${user.active_sheet_title}` : '';
      av.title = `${user.user_name} (${user.user_role})${sheetInfo}`;
      stack.appendChild(av);
    });

    const label = document.createElement('span');
    label.className = 'collab-label';
    label.innerHTML = `<span class="collab-status-dot"></span> 👥 <strong>${count}</strong> Kỹ sư online`;
    label.onclick = promptRenameUser;

    widget.replaceChildren(stack, label);
  }

  // Prompt user to customize name and role
  function promptRenameUser() {
    const current = currentSelf || getLocalUser();
    const name = prompt('Nhập tên hiển thị của bạn để các kỹ sư khác cùng nhận diện:', current.user_name);
    if (!name || !name.trim()) return;
    const role = prompt('Nhập vai trò của bạn (ví dụ: Kỹ sư thiết kế, Trưởng nhóm thẩm tra, Giám đốc kỹ thuật):', current.user_role || 'Kỹ sư cơ khí');

    current.user_name = name.trim();
    if (role && role.trim()) current.user_role = role.trim();
    saveLocalUser(current);

    if (currentSelf) {
      currentSelf.user_name = current.user_name;
      currentSelf.user_role = current.user_role;
    }

    const nameEl = document.getElementById('collabUserName');
    if (nameEl) nameEl.textContent = current.user_name;

    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({
        type: 'update_profile',
        user_name: current.user_name,
        user_role: current.user_role,
      }));
    }
    renderHeaderWidget();
  }

  // Chat / Discussion Drawer
  let drawerEl = null;
  let chatToggleBtn = null;
  let unreadCount = 0;

  function updateConnectionStatus(isOnline, isConnecting = false) {
    const pill = document.getElementById('collabConnStatus');
    const roomEl = document.getElementById('collabRoomName');
    if (roomEl) {
      roomEl.textContent = (!activeDocId || activeDocId === 'general') ? 'Sảnh chung CAD' : `Bản vẽ #${activeDocId.slice(0, 8)}`;
    }
    if (!pill) return;
    if (isConnecting) {
      pill.className = 'collab-conn-pill connecting';
      pill.textContent = '🟡 Đang kết nối…';
    } else if (isOnline) {
      pill.className = 'collab-conn-pill online';
      pill.textContent = '🟢 Trực tuyến';
    } else {
      pill.className = 'collab-conn-pill offline';
      pill.textContent = '⚪ Đồng bộ HTTP';
    }
  }

  function ensureChatDrawer() {
    if (document.getElementById('collabChatDrawer')) return;

    // Toggle button
    chatToggleBtn = document.createElement('button');
    chatToggleBtn.id = 'collabChatToggleBtn';
    chatToggleBtn.className = 'collab-chat-toggle-btn';
    chatToggleBtn.innerHTML = `💬 <span>Thảo luận kỹ thuật</span> <span id="collabChatBadge" class="collab-chat-badge" style="display:none;">0</span>`;
    chatToggleBtn.title = 'Mở khung Thảo luận kỹ thuật & Ghi chú phối hợp nhóm';
    chatToggleBtn.onclick = toggleDrawer;
    document.body.appendChild(chatToggleBtn);

    // Drawer container
    drawerEl = document.createElement('div');
    drawerEl.id = 'collabChatDrawer';
    drawerEl.className = 'collab-drawer';
    drawerEl.style.display = 'none';
    const profile = getLocalUser();
    drawerEl.innerHTML = `
      <div class="collab-drawer-header">
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="collab-drawer-title">💬 Thảo luận kỹ thuật</span>
          <span id="collabConnStatus" class="collab-conn-pill offline">⚪ Đồng bộ HTTP</span>
        </div>
        <div style="display:flex;align-items:center;gap:6px;">
          <button class="collab-user-btn" id="collabUserBtn" title="Bấm để đổi tên hiển thị">👤 <span id="collabUserName">${escapeHtml(profile.user_name)}</span></button>
          <button class="collab-drawer-close" id="collabDrawerClose" title="Đóng">✕</button>
        </div>
      </div>
      <div class="collab-room-bar">
        <span>📁 Phòng: <strong id="collabRoomName">Sảnh chung CAD</strong></span>
        <button id="collabRefreshHistory" style="background:none;border:none;color:#64748b;font-size:11px;cursor:pointer;font-weight:600;" title="Tải lại tin nhắn">🔄 Tải lại</button>
      </div>
      <div class="collab-drawer-messages" id="collabMessages">
        <div class="collab-empty-chat" id="collabEmptyNotice" style="text-align:center;color:#94a3b8;padding:28px 14px;font-size:12.5px;line-height:1.5;">
          💬 Chưa có tin nhắn thảo luận nào trong phòng này.<br>Hãy nhập ghi chú kỹ thuật bên dưới để gửi cho đồng nghiệp!
        </div>
      </div>
      <div class="collab-drawer-footer">
        <input type="text" class="collab-input" id="collabInput" placeholder="Nhập ghi chú kỹ thuật hoặc ý kiến… (Enter để gửi)">
        <button class="collab-send-btn" id="collabSend">Gửi</button>
      </div>
    `;
    document.body.appendChild(drawerEl);

    document.getElementById('collabDrawerClose').onclick = toggleDrawer;
    document.getElementById('collabUserBtn').onclick = promptRenameUser;
    document.getElementById('collabRefreshHistory').onclick = () => loadChatHistory(getCurrentDocId());

    const sendBtn = document.getElementById('collabSend');
    const input = document.getElementById('collabInput');

    const handleSend = async () => {
      const text = input.value.trim();
      if (!text) return;
      const currentDoc = getCurrentDocId();
      const profile = getLocalUser();
      const chatMsg = {
        id: `msg_${Date.now()}_${Math.random().toString(36).substr(2, 5)}`,
        type: 'chat',
        user_id: profile.user_id,
        user_name: profile.user_name,
        user_color: profile.user_color,
        user_role: profile.user_role,
        content: text,
        timestamp: Date.now() / 1000,
      };

      input.value = '';
      input.focus();

      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({
          type: 'chat_message',
          content: text,
        }));
      } else {
        // Fallback: show immediately locally and broadcast via HTTP
        appendChatMessage(chatMsg);
        try {
          await fetch(`/documents/${encodeURIComponent(currentDoc)}/collaboration-broadcast`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(chatMsg),
          });
        } catch (e) {
          console.warn('[Collaboration] HTTP broadcast fallback error:', e);
        }
      }
    };

    sendBtn.onclick = handleSend;
    input.onkeydown = (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        handleSend();
      }
    };
  }

  function toggleDrawer() {
    if (!drawerEl) return;
    const isHidden = drawerEl.style.display === 'none';
    drawerEl.style.display = isHidden ? 'flex' : 'none';
    if (isHidden) {
      unreadCount = 0;
      updateBadge();
      updateConnectionStatus(ws && ws.readyState === WebSocket.OPEN);
      const input = document.getElementById('collabInput');
      if (input) input.focus();
      const msgs = document.getElementById('collabMessages');
      if (msgs) msgs.scrollTop = msgs.scrollHeight;
      // Load history if container is empty
      const emptyNotice = document.getElementById('collabEmptyNotice');
      if (emptyNotice && emptyNotice.style.display !== 'none') {
        loadChatHistory(getCurrentDocId());
      }
    }
  }

  function updateBadge() {
    const badge = document.getElementById('collabChatBadge');
    if (!badge) return;
    if (unreadCount > 0 && drawerEl.style.display === 'none') {
      badge.textContent = unreadCount;
      badge.style.display = 'inline-block';
    } else {
      badge.style.display = 'none';
    }
  }

  function appendChatMessage(msg) {
    const container = document.getElementById('collabMessages');
    if (!container || !msg) return;

    if (msg.id && seenMessageIds.has(msg.id)) return;
    if (msg.id) seenMessageIds.add(msg.id);

    const emptyNotice = document.getElementById('collabEmptyNotice');
    if (emptyNotice) emptyNotice.style.display = 'none';

    if (msg.type === 'system') {
      const el = document.createElement('div');
      el.className = 'collab-msg-system';
      el.textContent = msg.content;
      container.appendChild(el);
    } else {
      const el = document.createElement('div');
      el.className = 'collab-msg-bubble';
      const timeStr = msg.timestamp ? new Date(msg.timestamp * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
      el.innerHTML = `
        <div class="collab-msg-header">
          <span class="collab-msg-author" style="color:${msg.user_color || '#2563eb'}">${escapeHtml(msg.user_name || 'Kỹ sư')} <small style="color:#64748b;font-weight:normal">(${escapeHtml(msg.user_role || '')})</small></span>
          <span class="collab-msg-time">${timeStr}</span>
        </div>
        <div class="collab-msg-text">${escapeHtml(msg.content)}</div>
      `;
      container.appendChild(el);
    }

    container.scrollTop = container.scrollHeight;
    if (drawerEl && drawerEl.style.display === 'none' && msg.type !== 'system') {
      unreadCount++;
      updateBadge();
    }
  }

  function escapeHtml(str) {
    return String(str || '').replace(/[&<>"']/g, (m) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[m]));
  }

  // Load chat history via REST API
  async function loadChatHistory(docId) {
    if (!docId) docId = getCurrentDocId();
    try {
      const res = await fetch(`/documents/${encodeURIComponent(docId)}/collaboration-history`);
      if (res.ok) {
        const data = await res.json();
        if (data && data.history && data.history.length > 0) {
          data.history.forEach((h) => appendChatMessage(h));
        }
      }
    } catch (e) {
      console.warn('[Collaboration] Could not load chat history:', e);
    }
  }

  // Connect WebSocket to Collaboration Room
  function connect(docId) {
    docId = docId || getCurrentDocId();
    if (!docId) return;
    if (ws && activeDocId === docId && ws.readyState === WebSocket.OPEN) {
      updateConnectionStatus(true);
      return;
    }

    if (ws) {
      try { ws.close(); } catch (e) {}
      ws = null;
    }

    activeDocId = docId;
    collaborators.clear();
    const profile = getLocalUser();
    updateConnectionStatus(false, true);

    const loc = window.location;
    const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
    const params = new URLSearchParams({
      user_id: profile.user_id,
      user_name: profile.user_name,
      user_color: profile.user_color,
      user_role: profile.user_role,
    });
    const wsUrl = `${proto}//${loc.host}/ws/collaboration/${encodeURIComponent(docId)}?${params.toString()}`;

    try {
      ws = new WebSocket(wsUrl);
    } catch (e) {
      console.warn('[Collaboration] Cannot connect WebSocket, falling back to HTTP:', e);
      updateConnectionStatus(false);
      loadChatHistory(docId);
      return;
    }

    ws.onopen = () => {
      console.log(`[Collaboration] Connected to real-time room for document ${docId}`);
      updateConnectionStatus(true);
      if (pingInterval) clearInterval(pingInterval);
      pingInterval = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'ping' }));
        }
      }, 25000);
    };

    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        handleIncomingMessage(data);
      } catch (e) {
        console.error('[Collaboration] Error parsing message:', e);
      }
    };

    ws.onclose = () => {
      console.log('[Collaboration] WebSocket disconnected, reconnecting in 3s...');
      updateConnectionStatus(false);
      if (pingInterval) clearInterval(pingInterval);
      setTimeout(() => {
        if (getCurrentDocId() === activeDocId) {
          connect(activeDocId);
        }
      }, 3000);
    };

    ws.onerror = (err) => {
      console.warn('[Collaboration] WebSocket error, using HTTP fallback:', err);
      updateConnectionStatus(false);
      loadChatHistory(docId);
    };
  }

  // Handle incoming WebSocket messages
  function handleIncomingMessage(data) {
    switch (data.type) {
      case 'welcome':
        currentSelf = data.self;
        collaborators.clear();
        (data.collaborators || []).forEach((c) => {
          if (c.user_id !== currentSelf.user_id) {
            collaborators.set(c.user_id, c);
          }
        });
        renderHeaderWidget();
        (data.history || []).forEach((h) => appendChatMessage(h));
        break;

      case 'presence_update':
        collaborators.clear();
        (data.collaborators || []).forEach((c) => {
          if (!currentSelf || c.user_id !== currentSelf.user_id) {
            collaborators.set(c.user_id, c);
          }
        });
        renderHeaderWidget();
        break;

      case 'user_joined':
        if (!currentSelf || data.user.user_id !== currentSelf.user_id) {
          collaborators.set(data.user.user_id, data.user);
          renderHeaderWidget();
          showToast(`👋 <strong>${escapeHtml(data.user.user_name)}</strong> vừa tham gia cộng tác trên bản vẽ này.`);
        }
        break;

      case 'user_left':
        collaborators.delete(data.user_id);
        const curEl = document.getElementById('collab_cur_' + data.user_id);
        if (curEl) curEl.remove();
        renderHeaderWidget();
        showToast(`🚪 <strong>${escapeHtml(data.user_name)}</strong> đã rời khỏi phiên làm việc.`);
        break;

      case 'cursor_update':
        updateRemoteCursor(data);
        break;

      case 'sheet_focused':
        if (collaborators.has(data.user_id)) {
          const c = collaborators.get(data.user_id);
          c.active_sheet_id = data.sheet_id;
          c.active_sheet_title = data.sheet_title;
        }
        renderHeaderWidget();
        break;

      case 'editing_in_progress':
        showToast(
          `🛠️ <strong>${escapeHtml(data.user_name)}</strong> đang thực hiện chỉnh sửa:<br><em>"${escapeHtml(data.request)}"</em>`,
          'editing'
        );
        break;

      case 'revision_created':
        const reloadBtn = document.createElement('button');
        reloadBtn.className = 'collab-toast-btn';
        reloadBtn.textContent = '🔄 Tải & Mở bản sửa mới';
        reloadBtn.onclick = () => {
          if (window.api && window.displayRevision) {
            window.api(`/documents/${activeDocId}/revisions/${data.revision_id}?summary=true`)
              .then((rev) => {
                window.displayRevision(rev);
                showToast(`✓ Đã nạp Bản sửa #${data.revision_id.slice(0, 8)} vào màn hình của bạn!`, 'success');
              });
          }
        };
        showToast(
          `🎉 <strong>${escapeHtml(data.user_name)}</strong> vừa chỉnh sửa và xuất thành công <strong>Bản sửa #${data.revision_id.slice(0, 8)}</strong>!<br>Yêu cầu: "${escapeHtml(data.user_request)}"`,
          'success',
          reloadBtn
        );
        break;

      case 'chat':
        appendChatMessage(data);
        break;

      case 'pong':
        break;
    }
  }

  // Hook into document switching & CAD Studio events
  function init() {
    injectStyles();
    ensureCursorLayer();
    ensureChatDrawer();

    const initialDoc = getCurrentDocId();
    connect(initialDoc);
    loadChatHistory(initialDoc);

    // Intercept show() to broadcast sheet focus
    const origShow = window.show;
    if (typeof origShow === 'function') {
      window.show = function (item, focus) {
        const ret = origShow.apply(this, arguments);
        if (ws && ws.readyState === WebSocket.OPEN && item) {
          ws.send(JSON.stringify({
            type: 'sheet_focus',
            sheet_id: item.id || '',
            sheet_title: item.name || item.id || '',
          }));
        }
        return ret;
      };
    }

    // Intercept analyze button to notify collaborators
    const analyzeBtn = document.getElementById('analyze');
    if (analyzeBtn) {
      analyzeBtn.addEventListener('click', () => {
        const req = document.getElementById('changeRequest')?.value;
        if (req && ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({
            type: 'edit_started',
            request: req,
          }));
        }
      });
    }

    // Listen to document ready & change events
    window.addEventListener('cad-document-ready', () => {
      const cur = getCurrentDocId();
      if (cur) connect(cur);
    });
    window.addEventListener('cad-document-changed', () => {
      const cur = getCurrentDocId();
      if (cur) connect(cur);
    });
    const docSelect = document.getElementById('docSelect');
    if (docSelect) {
      docSelect.addEventListener('change', () => {
        setTimeout(() => connect(getCurrentDocId()), 300);
      });
    }

    // Observer for doc changes
    setInterval(() => {
      const cur = getCurrentDocId();
      if (cur && cur !== activeDocId) {
        connect(cur);
      }
    }, 2000);
  }

  // Export to global scope
  window.cadCollaboration = {
    connect,
    getLocalUser,
    promptRenameUser,
    broadcastRevisionCreated: function (revId, userReq, dlUrl) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({
          type: 'revision_created',
          revision_id: revId,
          user_request: userReq,
          download_url: dlUrl,
        }));
      }
    },
  };

  // Start when DOM is ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
