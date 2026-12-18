/**
 * CAD Sheet & Component Selector - Trung tâm quản lý Khung bản vẽ cho AI
 * Tự động bóc tách và hiển thị TOÀN BỘ CÁC KHUNG BẢN VẼ chi tiết từ file DWG
 * để người dùng xem trực quan và tích chọn khung cần sửa trước khi gửi cho AI.
 */
(function() {
  'use strict';

  let currentDoc = null;
  let allItems = [];
  let selectedIds = new Set();
  let activeTab = 'sheet'; // Mặc định hiển thị KHUNG BẢN VẼ
  let searchQuery = '';

  function injectStyles() {
    if (document.getElementById('cadSheetSelectorStyles')) return;
    const style = document.createElement('style');
    style.id = 'cadSheetSelectorStyles';
    style.textContent = `
      @keyframes spin {
        from { transform: rotate(0deg); }
        to { transform: rotate(360deg); }
      }
      .sheet-selector-card {
        background: #ffffff;
        border: 2px solid #0284c7;
        border-radius: 12px;
        padding: 20px;
        margin: 16px 0 24px 0;
        box-shadow: 0 4px 18px rgba(2, 132, 199, 0.12);
        animation: fadeIn 0.3s ease-in-out;
      }
      .sheet-selector-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        flex-wrap: wrap;
        gap: 12px;
        margin-bottom: 12px;
        border-bottom: 1px solid #e2e8f0;
        padding-bottom: 12px;
      }
      .sheet-selector-title {
        font-size: 16px;
        font-weight: 800;
        color: #0f172a;
        display: flex;
        align-items: center;
        gap: 8px;
        margin: 0;
      }
      .sheet-selector-badge {
        background: #0284c7;
        color: #ffffff;
        padding: 4px 12px;
        border-radius: 14px;
        font-size: 12px;
        font-weight: 700;
      }
      .sheet-filter-tabs {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin-bottom: 14px;
      }
      .sheet-filter-tab {
        padding: 6px 14px;
        border-radius: 8px;
        font-size: 13px;
        font-weight: 700;
        background: #f1f5f9;
        color: #334155;
        border: 1px solid #cbd5e1;
        cursor: pointer;
        transition: all 0.2s ease;
      }
      .sheet-filter-tab:hover, .sheet-filter-tab.active {
        background: #0284c7;
        color: #ffffff;
        border-color: #0284c7;
      }
      .sheet-search-bar {
        display: flex;
        gap: 10px;
        margin-bottom: 16px;
      }
      .sheet-search-input {
        flex: 1;
        padding: 10px 14px;
        border-radius: 8px;
        border: 1px solid #cbd5e1;
        font-size: 13px;
        outline: none;
      }
      .sheet-search-input:focus {
        border-color: #0284c7;
        box-shadow: 0 0 0 2px rgba(2, 132, 199, 0.2);
      }
      .sheet-grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
        gap: 16px;
        max-height: 560px;
        overflow-y: auto;
        padding-right: 6px;
      }
      .sheet-card-item {
        display: flex;
        flex-direction: column;
        border-radius: 10px;
        border: 1px solid #cbd5e1;
        background: #ffffff;
        transition: all 0.2s ease;
        overflow: hidden;
        cursor: pointer;
        box-shadow: 0 2px 6px rgba(0, 0, 0, 0.04);
      }
      .sheet-card-item:hover {
        border-color: #0284c7;
        box-shadow: 0 4px 14px rgba(2, 132, 199, 0.18);
        transform: translateY(-2px);
      }
      .sheet-card-item.selected {
        border-color: #0284c7;
        box-shadow: 0 0 0 2px #0284c7;
        background: #f0f9ff;
      }
      .sheet-thumb-container {
        width: 100%;
        height: 220px;
        background: #f8fafc;
        border-bottom: 1px solid #e2e8f0;
        position: relative;
        overflow: hidden;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      .sheet-thumb-img {
        width: 100%;
        height: 100%;
        object-fit: contain;
        background: #ffffff;
      }
      .sheet-card-body {
        padding: 12px 14px;
        flex: 1;
        display: flex;
        flex-direction: column;
        justify-content: space-between;
      }
      .sheet-card-title-row {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 8px;
        margin-bottom: 6px;
      }
      .sheet-card-title {
        font-size: 14px;
        font-weight: 700;
        color: #0f172a;
        line-height: 1.4;
      }
      .sheet-card-meta {
        font-size: 12px;
        color: #475569;
        margin-bottom: 4px;
        line-height: 1.4;
      }
      .sheet-card-footer {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-top: 8px;
        padding-top: 8px;
        border-top: 1px dashed #e2e8f0;
      }
      .sheet-card-badge {
        font-size: 11px;
        font-weight: 600;
        color: #0369a1;
        background: #e0f2fe;
        padding: 3px 8px;
        border-radius: 6px;
      }
      .sheet-actions-bar {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-top: 18px;
        padding-top: 14px;
        border-top: 1px solid #e2e8f0;
        flex-wrap: wrap;
        gap: 12px;
      }
      .sheet-selected-count {
        font-size: 14px;
        font-weight: 700;
        color: #0f172a;
      }
      .btn-send-to-ai {
        background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%);
        color: #ffffff !important;
        font-weight: 800;
        font-size: 14px;
        padding: 11px 24px;
        border-radius: 8px;
        border: none;
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        gap: 8px;
        box-shadow: 0 2px 10px rgba(2, 132, 199, 0.4);
        transition: all 0.2s ease;
      }
      .btn-send-to-ai:hover {
        transform: translateY(-1px);
        box-shadow: 0 4px 14px rgba(2, 132, 199, 0.6);
      }
      .btn-send-to-ai:disabled {
        opacity: 0.5;
        cursor: not-allowed;
        transform: none;
      }
      .ai-selected-sheets-banner {
        background: #f0f9ff;
        border: 2px solid #38bdf8;
        border-radius: 8px;
        padding: 12px 16px;
        margin-bottom: 14px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        font-size: 13px;
        animation: fadeIn 0.2s ease;
      }
      .ai-selected-sheets-banner strong {
        color: #0369a1;
      }
    `;
    document.head.appendChild(style);
  }

  function createOrGetContainer() {
    let container = document.getElementById('cadSheetSelectorCard');
    if (!container) {
      container = document.createElement('div');
      container.id = 'cadSheetSelectorCard';
      container.className = 'sheet-selector-card';
      container.hidden = true;
      container.style.display = 'none';

      const workspace = document.getElementById('workspace');
      if (workspace && workspace.parentNode) {
        workspace.parentNode.insertBefore(container, workspace);
      } else {
        const body = document.querySelector('.main') || document.body;
        body.insertBefore(container, body.firstChild);
      }
    }
    return container;
  }

  function getActiveDocumentId() {
    const docSelect = document.getElementById('docSelect');
    if (docSelect && !docSelect.value) {
      // User is on '-- Chọn file bản vẽ để mở --'
      return null;
    }
    if (typeof window !== 'undefined' && window.doc) {
      return window.doc;
    }
    try {
      if (typeof doc !== 'undefined' && doc) {
        return doc;
      }
    } catch (_) {}
    if (docSelect && docSelect.value) {
      return docSelect.value;
    }
    return null;
  }

  function hideSelector() {
    isLoadingDoc = false;
    loadingDocId = null;
    failedDocId = null;
    currentDoc = null;
    allItems = [];
    selectedIds.clear();

    const container = document.getElementById('cadSheetSelectorCard');
    if (container) {
      container.hidden = true;
      container.style.display = 'none';
      container.innerHTML = '';
    }

    const banner = document.getElementById('aiSelectedSheetsNotice');
    if (banner) banner.remove();
  }

  let isLoadingDoc = false;
  let loadingDocId = null;
  let failedDocId = null;

  async function loadSheetsForDocument(docId, forceRetry = false) {
    if (!docId) {
      hideSelector();
      return;
    }
    const activeDoc = getActiveDocumentId();
    if (!activeDoc || activeDoc !== docId) {
      if (!activeDoc) hideSelector();
      return;
    }
    if (isLoadingDoc && loadingDocId === docId) return;
    if (!forceRetry && failedDocId === docId) return;
    isLoadingDoc = true;
    loadingDocId = docId;
    failedDocId = null;

    injectStyles();
    const container = createOrGetContainer();
    container.hidden = false;
    container.style.display = '';
    container.innerHTML = `
      <div style="text-align: center; padding: 36px 0; color: #0284c7;">
        <div style="font-size: 34px; margin-bottom: 12px; display: inline-block; animation: spin 1.5s linear infinite;">⏳</div>
        <div style="font-size: 16px; font-weight: 800; color: #0f172a;">Đang đọc và bóc tách Khung bản vẽ từ file CAD…</div>
        <p style="font-size: 13px; margin: 8px 0 0; color: #64748b;">
          Hệ thống đang trích xuất khung tên, hình chiếu và bảng kê chi tiết. Khung sẽ tự động hiện khi xử lý xong…
        </p>
      </div>
    `;

    let attempts = 0;
    const maxAttempts = 35; // 35 * 1.5s = ~50 seconds max

    try {
      while (attempts < maxAttempts) {
        if (getActiveDocumentId() !== docId) {
          if (!getActiveDocumentId()) hideSelector();
          return;
        }
        try {
          const res = await fetch(`/documents/${docId}/blocks`);
          if (getActiveDocumentId() !== docId) {
            if (!getActiveDocumentId()) hideSelector();
            return;
          }

          if (res.ok) {
            const data = await res.json();
            // Nếu backend trả về is_ready: false (file đang convert), tiếp tục chờ
            if (data.is_ready === false) {
              attempts++;
              await new Promise(r => setTimeout(r, 1500));
              continue;
            }

            currentDoc = docId;
            failedDocId = null;
            selectedIds.clear();
            allItems = data.items || data.blocks || [];
            renderUI(data);
            return;
          }

          if (res.status === 422 || res.status === 404) {
            // File đang được đọc / chuẩn bị, chờ tiếp
            attempts++;
            await new Promise(r => setTimeout(r, 1500));
            continue;
          }

          throw new Error('Lỗi phản hồi máy chủ: HTTP ' + res.status);
        } catch (err) {
          attempts++;
          if (attempts >= maxAttempts) {
            currentDoc = null;
            failedDocId = docId;
            if (getActiveDocumentId() !== docId) {
              hideSelector();
              return;
            }
            container.innerHTML = `
              <div style="color: #ef4444; padding: 14px; background: #fee2e2; border-radius: 8px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;">
                <div>
                  ⚠️ <strong>Lỗi tải khung bản vẽ:</strong> ${err.message || 'File chưa sẵn sàng hoặc không đọc được'}
                </div>
                <button style="padding: 6px 14px; font-size: 12px; font-weight: 700; background: #0284c7; color: #fff; border: none; border-radius: 6px; cursor: pointer;"
                        onclick="window.loadCadSheetSelector('${docId}', true)">Thử lại ngay ⟳</button>
              </div>
            `;
            return;
          }
          await new Promise(r => setTimeout(r, 1500));
        }
      }
      if (attempts >= maxAttempts) {
        failedDocId = docId;
      }
    } finally {
      isLoadingDoc = false;
      if (loadingDocId === docId) loadingDocId = null;
    }
  }

  function renderUI(data) {
    const container = createOrGetContainer();
    const sheetCount = data.total_sheets || allItems.filter(x => x.kind === 'sheet').length;
    const blockCount = data.total_blocks || allItems.filter(x => x.kind === 'block').length;
    const totalCount = allItems.length;

    container.innerHTML = `
      <div class="sheet-selector-header">
        <h3 class="sheet-selector-title">
          <span>📋 TOÀN BỘ KHUNG BẢN VẼ & BLOCK CAD TRONG FILE</span>
          <span class="sheet-selector-badge">${totalCount} Bản vẽ & Block</span>
        </h3>
        <div style="font-size: 13px; color: #64748b;">
          Đã phát hiện <strong>${sheetCount}</strong> khung bản vẽ gia công & <strong>${blockCount}</strong> block chi tiết CAD
        </div>
      </div>

      <p style="font-size: 13px; color: #334155; margin: -4px 0 14px 0; line-height: 1.5;">
        🎯 <strong>Chọn Khung bản vẽ hoặc Block bạn muốn sửa:</strong> Tích chọn một hoặc nhiều khung bản vẽ, chi tiết CAD bên dưới để xem hình chiếu và gửi yêu cầu cho AI sửa đúng mục bạn chỉ định.
      </p>

      <div class="sheet-filter-tabs">
        <span class="sheet-filter-tab ${activeTab === 'sheet' ? 'active' : ''}" data-tab="sheet">
          📄 Khung bản vẽ (${sheetCount})
        </span>
        ${blockCount > 0 ? `
        <span class="sheet-filter-tab ${activeTab === 'block' ? 'active' : ''}" data-tab="block">
          ⚙️ Block & Chi tiết CAD (${blockCount})
        </span>` : ''}
        <span class="sheet-filter-tab ${activeTab === 'all' ? 'active' : ''}" data-tab="all">
          🌐 Tất cả (${totalCount})
        </span>
      </div>

      <div class="sheet-search-bar">
        <input type="text" class="sheet-search-input" id="sheetSearchInput"
               placeholder="🔍 Tìm nhanh khung theo tên chi tiết, số tờ, mã BTP (ví dụ: chân côn, khung sắt, tờ 01, 9.1.00911)…"
               value="${searchQuery}">
        <button type="button" id="btnSelectAllSheets" style="padding: 0 14px; font-size: 13px; font-weight: 600; background: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 8px; cursor: pointer;">
          Chọn tất cả
        </button>
        <button type="button" id="btnClearSheetSelection" style="padding: 0 14px; font-size: 13px; font-weight: 600; background: #f1f5f9; border: 1px solid #cbd5e1; border-radius: 8px; cursor: pointer;">
          Bỏ chọn
        </button>
      </div>

      <div class="sheet-grid" id="sheetGridList"></div>

      <div class="sheet-actions-bar">
        <div class="sheet-selected-count" id="sheetSelectedCountText">
          Đang chọn: <strong>0</strong> Khung bản vẽ để sửa
        </div>
        <button type="button" class="btn-send-to-ai" id="btnSendSheetsToAI" disabled>
          <span>🤖 GỬI KHUNG BẢN VẼ ĐÃ CHỌN CHO AI ĐỂ SỬA</span>
          <span>➔</span>
        </button>
      </div>
    `;

    // Filter tabs
    container.querySelectorAll('.sheet-filter-tab').forEach(tab => {
      tab.onclick = () => {
        activeTab = tab.dataset.tab;
        container.querySelectorAll('.sheet-filter-tab').forEach(t => t.classList.remove('active'));
        tab.classList.add('active');
        renderGrid();
      };
    });

    // Search
    const searchInput = container.querySelector('#sheetSearchInput');
    if (searchInput) {
      searchInput.oninput = (e) => {
        searchQuery = e.target.value.trim().toLowerCase();
        renderGrid();
      };
    }

    // Select all / Clear
    const btnSelectAll = container.querySelector('#btnSelectAllSheets');
    if (btnSelectAll) {
      btnSelectAll.onclick = () => {
        getFiltered().forEach(item => selectedIds.add(item.id));
        renderGrid();
        updateSelectionStatus();
      };
    }

    const btnClear = container.querySelector('#btnClearSheetSelection');
    if (btnClear) {
      btnClear.onclick = () => {
        selectedIds.clear();
        renderGrid();
        updateSelectionStatus();
      };
    }

    // Send to AI
    const btnSend = container.querySelector('#btnSendSheetsToAI');
    if (btnSend) {
      btnSend.onclick = applySelectionToAI;
    }

    renderGrid();
    updateSelectionStatus();
  }

  function getFiltered() {
    return allItems.filter(item => {
      if (activeTab === 'sheet' && item.kind !== 'sheet') return false;
      if (activeTab === 'block' && item.kind !== 'block') return false;
      if (searchQuery) {
        const text = `${item.name} ${item.display_name} ${item.meta_label || ''} ${(item.texts || []).join(' ')}`.toLowerCase();
        if (!text.includes(searchQuery)) return false;
      }
      return true;
    });
  }

  function renderGrid() {
    const grid = document.getElementById('sheetGridList');
    if (!grid) return;

    const filtered = getFiltered();
    if (!filtered.length) {
      grid.innerHTML = `
        <div style="grid-column: 1 / -1; text-align: center; padding: 40px; color: #94a3b8; font-size: 14px;">
          Không tìm thấy Khung bản vẽ nào khớp với tìm kiếm "${searchQuery}".
        </div>
      `;
      return;
    }

    grid.innerHTML = '';
    filtered.forEach(item => {
      const isSelected = selectedIds.has(item.id);
      const card = document.createElement('div');
      card.className = `sheet-card-item ${isSelected ? 'selected' : ''}`;
      card.dataset.id = item.id;

      card.innerHTML = `
        <div class="sheet-thumb-container">
          <img class="sheet-thumb-img" src="${item.preview_url}" alt="${item.name}" loading="lazy"
               onerror="if (!this.dataset.retried) { this.dataset.retried = '1'; setTimeout(() => { this.src = '${item.preview_url}&retry=' + Date.now(); }, 1200); } else { this.src='data:image/svg+xml;utf8,<svg xmlns=\\'http://www.w3.org/2000/svg\\' viewBox=\\'0 0 320 180\\'><rect width=\\'320\\' height=\\'180\\' fill=\\'%23f8fafc\\'/><text x=\\'160\\' y=\\'95\\' text-anchor=\\'middle\\' fill=\\'%2394a3b8\\' font-size=\\'12\\'>Khung bản vẽ</text></svg>'; }">
        </div>
        <div class="sheet-card-body">
          <div class="sheet-card-title-row">
            <div class="sheet-card-title">${item.display_name}</div>
            <input type="checkbox" style="width: 18px; height: 18px; cursor: pointer;" ${isSelected ? 'checked' : ''}>
          </div>
          <div class="sheet-card-meta">
            ${item.meta_label ? `📋 ${item.meta_label}<br>` : ''}
            ${item.bounding_size ? `📐 Kích thước: <strong>${item.bounding_size}</strong>` : ''}
          </div>
          <div class="sheet-card-footer">
            <span class="sheet-card-badge">${item.category_icon || '📄'} ${item.category_label || 'Khung bản vẽ'}</span>
            <span style="font-size: 12px; color: #0284c7; font-weight: 700;">👁️ Bấm để mở xem</span>
          </div>
        </div>
      `;

      card.onclick = (e) => {
        const isCheckbox = e.target.tagName === 'INPUT';
        const chk = card.querySelector('input[type="checkbox"]');
        if (!isCheckbox) {
          chk.checked = !chk.checked;
        }

        if (chk.checked) {
          selectedIds.add(item.id);
          card.classList.add('selected');
        } else {
          selectedIds.delete(item.id);
          card.classList.remove('selected');
        }
        updateSelectionStatus();

        // Mở khung bản vẽ này trên Viewport chính của hệ thống
        if (typeof window.showSource === 'function') {
          try { window.showSource(item.id); } catch (_) {}
        }
      };

      grid.appendChild(card);
    });
  }

  function updateSelectionStatus() {
    const countText = document.getElementById('sheetSelectedCountText');
    const btnSend = document.getElementById('btnSendSheetsToAI');
    const size = selectedIds.size;

    if (countText) {
      countText.innerHTML = `Đang chọn: <strong style="color: #0284c7; font-size: 16px;">${size}</strong> Khung bản vẽ để sửa`;
    }
    if (btnSend) {
      btnSend.disabled = size === 0;
    }

    updateAIBanner();
  }

  function updateAIBanner() {
    let banner = document.getElementById('aiSelectedSheetsNotice');
    const editorPanel = document.getElementById('editorPanel') || document.querySelector('.editor-panel');
    if (!editorPanel) return;

    if (selectedIds.size === 0) {
      if (banner) banner.remove();
      return;
    }

    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'aiSelectedSheetsNotice';
      banner.className = 'ai-selected-sheets-banner';
      const promptTitle = editorPanel.querySelector('h3') || editorPanel.firstChild;
      if (promptTitle && promptTitle.nextSibling) {
        editorPanel.insertBefore(banner, promptTitle.nextSibling);
      } else {
        editorPanel.insertBefore(banner, editorPanel.firstChild);
      }
    }

    const selectedSheets = allItems.filter(item => selectedIds.has(item.id));
    const names = selectedSheets.map(s => s.name).slice(0, 3).join(', ');
    const moreCount = selectedSheets.length > 3 ? ` và ${selectedSheets.length - 3} khung khác` : '';

    banner.innerHTML = `
      <div>
        🎯 <strong>ĐANG CHỌN SỬA ${selectedSheets.length} KHUNG BẢN VẼ:</strong>
        <span style="color: #0f172a; margin-left: 6px; font-weight: 600;">${names}${moreCount}</span>
      </div>
      <button type="button" style="font-size: 12px; font-weight: 700; padding: 4px 10px; border: 1px solid #cbd5e1; border-radius: 6px; background: #ffffff; cursor: pointer; color: #475569;"
              onclick="window.clearSheetSelectionForAI()">
        Chọn lại ✕
      </button>
    `;
  }

  function applySelectionToAI() {
    if (!currentDoc || selectedIds.size === 0) return;

    const ids = Array.from(selectedIds);
    const selectedSheets = allItems.filter(item => selectedIds.has(item.id));

    // 1. Lưu selection lên backend
    fetch(`/documents/${currentDoc}/selection`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: ids })
    }).catch(() => {});

    // 2. Tắt chế độ "Toàn bộ file" không có mục tiêu để AI tập trung đúng vào các khung bản vẽ đã chọn
    const wholeDocChk = document.getElementById('wholeDocumentRequest');
    if (wholeDocChk) {
      wholeDocChk.checked = false;
    }

    // 3. Tự động điền tiền tố vào ô nhập yêu cầu
    const textarea = document.getElementById('changeRequest');
    if (textarea) {
      const sheetNames = selectedSheets.map(s => s.name).slice(0, 2).join('; ');
      if (!textarea.value.trim()) {
        textarea.value = `Sửa khung bản vẽ [${sheetNames}]: `;
      }
      textarea.focus();
      textarea.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }

    const editTarget = document.getElementById('editTarget');
    if (editTarget) {
      editTarget.textContent = `Yêu cầu AI áp dụng trực tiếp cho ${ids.length} Khung bản vẽ đã chọn: ${selectedSheets.map(s => s.name).slice(0, 2).join('; ')}.`;
    }

    updateAIBanner();
  }

  window.loadCadSheetSelector = loadSheetsForDocument;
  window.hideCadSheetSelector = hideSelector;
  window.clearSheetSelectionForAI = () => {
    selectedIds.clear();
    renderGrid();
    updateSelectionStatus();
  };

  function checkAndLoadCurrentDoc() {
    const activeDoc = getActiveDocumentId();
    if (!activeDoc) {
      if (currentDoc !== null || allItems.length > 0 || (document.getElementById('cadSheetSelectorCard') && !document.getElementById('cadSheetSelectorCard').hidden)) {
        hideSelector();
      }
      return;
    }
    if (activeDoc !== currentDoc && !(isLoadingDoc && loadingDocId === activeDoc) && failedDocId !== activeDoc) {
      injectStyles();
      loadSheetsForDocument(activeDoc);
    }
  }

  window.addEventListener('cad-document-changed', checkAndLoadCurrentDoc);
  window.addEventListener('cad-document-ready', checkAndLoadCurrentDoc);
  window.addEventListener('cad-document-cleared', hideSelector);

  document.addEventListener('DOMContentLoaded', () => {
    const activeDoc = getActiveDocumentId();
    if (activeDoc) {
      setTimeout(() => {
        const cur = getActiveDocumentId();
        if (cur === activeDoc) {
          loadSheetsForDocument(activeDoc);
        }
      }, 300);
    } else {
      hideSelector();
    }
  });

  // Tự động kiểm tra định kỳ mỗi 3 giây: ẩn ngay nếu không có file mở, hoặc tải nếu vừa chuyển file
  setInterval(checkAndLoadCurrentDoc, 3000);

})();
