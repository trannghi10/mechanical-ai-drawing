/**
 * Smart Target Selector - Bộ Điều Hướng & Chọn Nhanh Chi Tiết / Khung Bản Vẽ
 * Giúp người dùng bấm chọn đúng chi tiết hoặc bản vẽ cần sửa từ BOM & Sheets
 * và tự động điền mẫu câu lệnh chuẩn xác 100%, không bao giờ bị nhầm chi tiết.
 */
(function() {
  'use strict';

  let currentDocId = null;
  let cachedDocId = null;
  let cachedAssemblyData = null;
  let cachedSheetsData = null;
  let activeTarget = null; // { type: 'part'|'sheet', data: ... }

  window.activeSmartTarget = null;

  function $(id) {
    return document.getElementById(id);
  }

  // Khởi tạo và gắn sự kiện
  function init() {
    const select = $('smartTargetSelect');
    if (select) {
      select.addEventListener('change', onTargetChange);
    }

    const btnRefresh = $('btnRefreshSmartTargets');
    if (btnRefresh) {
      btnRefresh.addEventListener('click', () => {
        if (currentDocId) {
          loadTargetsForDocument(currentDocId, true);
        }
      });
    }

    const btnClear = $('smartTargetClear');
    if (btnClear) {
      btnClear.addEventListener('click', clearTargetSelection);
    }

    // Lắng nghe các sự kiện đổi tài liệu từ hệ thống CAD Studio
    window.addEventListener('cad-document-changed', (e) => {
      const doc = e.detail?.documentId || window.doc;
      if (!doc) {
        resetTargets();
        return;
      }
      if (doc !== currentDocId) {
        cachedDocId = null;
        cachedAssemblyData = null;
        cachedSheetsData = null;
        activeTarget = null;
        window.activeSmartTarget = null;
        loadTargetsForDocument(doc, true);
      }
    });

    window.addEventListener('cad-document-ready', (e) => {
      const doc = e.detail?.documentId || window.doc;
      if (doc) {
        loadTargetsForDocument(doc, cachedDocId !== doc);
      }
    });

    window.addEventListener('cad-document-cleared', () => {
      resetTargets();
    });

    // Định kỳ kiểm tra nếu window.doc thay đổi
    setInterval(() => {
      const curDoc = window.doc;
      if (curDoc && curDoc !== currentDocId) {
        loadTargetsForDocument(curDoc);
      } else if (!curDoc && currentDocId) {
        resetTargets();
      }
    }, 1200);
  }

  function resetTargets() {
    currentDocId = null;
    cachedDocId = null;
    cachedAssemblyData = null;
    cachedSheetsData = null;
    activeTarget = null;
    window.activeSmartTarget = null;

    const select = $('smartTargetSelect');
    if (select) {
      select.innerHTML = '<option value="__ALL__">🌐 [Tất cả] AI tự động nhận diện và đồng bộ toàn bộ file (Mặc định)</option>';
    }

    const chips = $('smartTargetQuickChips');
    if (chips) chips.innerHTML = '';

    const card = $('smartTargetDetailCard');
    if (card) card.style.display = 'none';

    const badge = $('targetScopeBadge');
    if (badge) {
      badge.textContent = '🌐 Tự động toàn file';
      badge.style.background = '#e0f2fe';
      badge.style.color = '#0369a1';
    }
  }

  async function loadTargetsForDocument(docId, force = false) {
    if (!docId) return;
    currentDocId = docId;

    const select = $('smartTargetSelect');
    if (!select) return;

    if (!force && cachedDocId === docId && cachedAssemblyData && cachedSheetsData) {
      renderTargetDropdown();
      return;
    }

    try {
      select.innerHTML = '<option value="__ALL__">⏳ Đang đọc danh sách chi tiết từ BOM & Khung bản vẽ...</option>';
      const chips = $('smartTargetQuickChips');
      if (chips) chips.innerHTML = '';

      // Tải song song BOM Assembly và Sheets
      const [assemblyRes, sheetsRes] = await Promise.all([
        fetch(`/documents/${encodeURIComponent(docId)}/block-assembly`).then(r => r.ok ? r.json() : null).catch(() => null),
        fetch(`/documents/${encodeURIComponent(docId)}/sheets`).then(r => r.ok ? r.json() : null).catch(() => null)
      ]);
      if (currentDocId !== docId) return;

      cachedDocId = docId;
      cachedAssemblyData = assemblyRes;
      cachedSheetsData = sheetsRes;

      renderTargetDropdown();
    } catch (e) {
      console.warn('Không thể nạp danh sách chi tiết:', e);
      select.innerHTML = '<option value="__ALL__">🌐 [Tất cả] AI tự động nhận diện và đồng bộ toàn bộ file</option>';
    }
  }

  function parseDimensionsFromText(desc) {
    if (!desc) return [];
    const dims = [];

    // Tìm dạng Ø1067 hoặc D1067
    const diaMatch = /(?:[ØøDd]|phi)\s*(\d+(?:\.\d+)?)/i.exec(desc);
    if (diaMatch) {
      dims.push({ type: 'dia', label: `Đường kính Ø${diaMatch[1]} mm`, value: diaMatch[1] });
    }

    // Tìm dạng 2x15x25x463mm hoặc 2*15*25*463
    const multiMatch = /(\d+(?:\.\d+)?)\s*[xX*]\s*(\d+(?:\.\d+)?)(?:\s*[xX*]\s*(\d+(?:\.\d+)?))?(?:\s*[xX*]\s*(\d+(?:\.\d+)?))?/.exec(desc);
    if (multiMatch) {
      const nums = [multiMatch[1], multiMatch[2], multiMatch[3], multiMatch[4]].filter(Boolean);
      if (nums.length >= 2) {
        if (nums.length === 4) {
          dims.push({ type: 'thick', label: `Độ dày t=${nums[0]} mm`, value: nums[0] });
          dims.push({ type: 'width', label: `Bản rộng ${nums[2]} mm`, value: nums[2] });
          dims.push({ type: 'length', label: `Chiều dài ${nums[3]} mm`, value: nums[3] });
        } else if (nums.length === 3) {
          dims.push({ type: 'thick', label: `Độ dày t=${nums[0]} mm`, value: nums[0] });
          dims.push({ type: 'width', label: `Rộng ${nums[1]} mm`, value: nums[1] });
          dims.push({ type: 'length', label: `Dài ${nums[2]} mm`, value: nums[2] });
        } else if (nums.length === 2) {
          dims.push({ type: 'width', label: `Rộng ${nums[0]} mm`, value: nums[0] });
          dims.push({ type: 'length', label: `Dài ${nums[1]} mm`, value: nums[1] });
        }
      }
    }

    return dims;
  }

  function renderTargetDropdown() {
    const select = $('smartTargetSelect');
    if (!select) return;

    select.innerHTML = '';

    // Lựa chọn mặc định: Toàn bộ file
    const optAll = document.createElement('option');
    optAll.value = '__ALL__';
    optAll.textContent = '🌐 [Tất cả] AI tự động nhận diện và đồng bộ toàn bộ file (Mặc định)';
    select.appendChild(optAll);

    const parts = cachedAssemblyData?.parts || [];
    const sheets = cachedSheetsData?.items || [];

    // Nhóm 1: Các chi tiết BOM
    if (parts.length > 0) {
      const grpParts = document.createElement('optgroup');
      grpParts.label = `📦 CÁC CHI TIẾT TRONG BẢNG KÊ BOM (${parts.length} chi tiết)`;

      parts.forEach(p => {
        const opt = document.createElement('option');
        opt.value = `part:${p.part_code}`;
        const pNum = p.part_number ? `STT ${p.part_number} · ` : '';
        const shortDesc = (p.description || p.part_code).split('(')[0].trim();
        opt.textContent = `${p.role_icon || '⚙️'} ${pNum}${shortDesc} [Mã: ${p.part_code}]`;
        grpParts.appendChild(opt);
      });

      select.appendChild(grpParts);
    }

    // Nhóm 2: Các khung bản vẽ (Sheets)
    if (sheets.length > 0) {
      const grpSheets = document.createElement('optgroup');
      grpSheets.label = `📑 CÁC KHUNG BẢN VẼ TRONG DWG (${sheets.length} khung)`;

      sheets.forEach(s => {
        const opt = document.createElement('option');
        opt.value = `sheet:${s.id}`;
        const isMaster = s.is_master ? '⭐ Bản vẽ tổng: ' : '';
        opt.textContent = `📐 ${isMaster}${s.name || 'Bản vẽ chi tiết'}`;
        grpSheets.appendChild(opt);
      });

      select.appendChild(grpSheets);
    }

    renderQuickChips(parts, sheets);
  }

  function renderQuickChips(parts, sheets) {
    const chipsContainer = $('smartTargetQuickChips');
    if (!chipsContainer) return;
    chipsContainer.innerHTML = '';

    // 1. Chip bản vẽ tổng (Master Sheet)
    const masterSheet = sheets.find(s => s.is_master) || sheets[0];
    if (masterSheet) {
      const chip = createChip(`⭐ Bản vẽ tổng${masterSheet.name ? ` (${String(masterSheet.name).split('·').map(x => x.trim()).filter(Boolean).slice(0, 2).join(' · ')})` : ''}`, () => {
        selectTargetValue(`sheet:${masterSheet.id}`);
      }, '#ecfdf5', '#065f46', '#a7f3d0');
      chipsContainer.appendChild(chip);
    }

    // 2. Chip các chi tiết BOM tiêu biểu (top 4-5)
    parts.slice(0, 4).forEach(p => {
      const pNum = p.part_number ? `STT ${p.part_number}: ` : '';
      const shortTitle = (p.description || '').split('-')[0].trim().split(' ')[0] || 'Chi tiết';
      const chip = createChip(`${p.role_icon || '⚙️'} ${pNum}${shortTitle}`, () => {
        selectTargetValue(`part:${p.part_code}`);
      }, '#f0fdf4', '#166534', '#bbf7d0');
      chipsContainer.appendChild(chip);
    });

    // 3. Chip xóa lựa chọn
    const chipAll = createChip('🌐 Toàn file', () => {
      selectTargetValue('__ALL__');
    }, '#f8fafc', '#475569', '#e2e8f0');
    chipsContainer.appendChild(chipAll);
  }

  function createChip(text, onClick, bg, color, border) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = text;
    btn.style.cssText = `padding: 3px 8px; font-size: 11px; font-weight: 700; border-radius: 6px; border: 1px solid ${border}; background: ${bg}; color: ${color}; cursor: pointer; white-space: nowrap; transition: transform 0.1s ease;`;
    btn.addEventListener('click', onClick);
    btn.addEventListener('mouseenter', () => btn.style.transform = 'scale(1.04)');
    btn.addEventListener('mouseleave', () => btn.style.transform = 'scale(1)');
    return btn;
  }

  function selectTargetValue(val) {
    const select = $('smartTargetSelect');
    if (select) {
      select.value = val;
      onTargetChange();
    }
  }

  function onTargetChange() {
    const select = $('smartTargetSelect');
    if (!select) return;

    const val = select.value;
    if (val === '__ALL__' || !val) {
      clearTargetSelection();
      return;
    }

    const [prefix, id] = val.split(':');
    if (prefix === 'part') {
      const part = (cachedAssemblyData?.parts || []).find(p => p.part_code === id);
      if (part) {
        showPartDetailCard(part);
      }
    } else if (prefix === 'sheet') {
      const sheet = (cachedSheetsData?.items || []).find(s => s.id === id);
      if (sheet) {
        showSheetDetailCard(sheet);
      }
    }
  }

  function showPartDetailCard(part) {
    activeTarget = { type: 'part', data: part };
    window.activeSmartTarget = activeTarget;

    const card = $('smartTargetDetailCard');
    if (!card) return;

    card.style.display = 'block';

    $('smartTargetRoleIcon').textContent = part.role_icon || '⚙️';
    const pNum = part.part_number ? `Chi tiết STT ${part.part_number}` : 'Chi tiết';
    $('smartTargetTitle').textContent = `${pNum} · ${part.description || 'Chi tiết cơ khí'}`;
    $('smartTargetCode').textContent = `(Mã: ${part.part_code})`;

    const sheetBadge = $('smartTargetSheetBadge');
    if (sheetBadge) {
      const relatedCount = (part.detail_sheet_ids || []).length;
      sheetBadge.textContent = relatedCount > 0 ? `📑 Liên kết ${relatedCount} bản vẽ gia công` : `🏛️ Thuộc bản vẽ chính`;
    }

    // Hiển thị kích thước hiện tại
    const dimsRow = $('smartTargetDimsRow');
    dimsRow.innerHTML = '';

    const parsedDims = parseDimensionsFromText(part.description);
    if (parsedDims.length > 0) {
      dimsRow.innerHTML = '<span style="font-size:11px; font-weight:700; color:#0369a1;">📐 Kích thước hiện tại:</span>';
      parsedDims.forEach(d => {
        const span = document.createElement('span');
        span.style.cssText = 'padding: 2px 7px; background: #e0f2fe; color: #0284c7; border-radius: 4px; font-size: 11px; font-weight: 700; border: 1px solid #bae6fd;';
        span.textContent = d.label;
        dimsRow.appendChild(span);
      });
    }

    // Tạo các nút mẫu lệnh nhanh
    const actionRow = $('smartTargetActionChips');
    actionRow.innerHTML = '';

    const shortName = (part.description || '').split('-')[0].trim();
    const partRefText = part.part_number ? `Chi tiết ${part.part_number}` : `Chi tiết mã ${part.part_code}`;

    // Nút 1: Sửa chiều dài / chiều cao nếu có
    const lenDim = parsedDims.find(d => d.type === 'length');
    if (lenDim) {
      const btn = createActionBtn(`📏 Sửa chiều dài (từ ${lenDim.value} thành...)`, () => {
        insertPromptTemplate(`${partRefText} (${shortName}): Sửa chiều dài từ ${lenDim.value} thành [___] mm`);
      });
      actionRow.appendChild(btn);
    }

    // Nút 2: Sửa độ dày nếu có
    const thickDim = parsedDims.find(d => d.type === 'thick');
    if (thickDim) {
      const btn = createActionBtn(`🧱 Sửa độ dày (từ ${thickDim.value} thành...)`, () => {
        insertPromptTemplate(`${partRefText} (${shortName}): Sửa độ dày từ ${thickDim.value} thành [___] mm`);
      });
      actionRow.appendChild(btn);
    }

    // Nút 3: Sửa đường kính nếu có
    const diaDim = parsedDims.find(d => d.type === 'dia');
    if (diaDim) {
      const btn = createActionBtn(`🔘 Sửa đường kính (từ Ø${diaDim.value} thành...)`, () => {
        insertPromptTemplate(`${partRefText} (${shortName}): Sửa đường kính từ Ø${diaDim.value} thành [___] mm`);
      });
      actionRow.appendChild(btn);
    }

    // Nút mặc định: Sửa kích thước tự do
    const btnGeneric = createActionBtn(`✏️ Sửa kích thước chi tiết này`, () => {
      insertPromptTemplate(`${partRefText} (${shortName}): Sửa kích thước từ [cũ] thành [mới]`);
    });
    actionRow.appendChild(btnGeneric);

    // Cập nhật huy hiệu phạm vi
    const badge = $('targetScopeBadge');
    if (badge) {
      badge.textContent = `🎯 Phạm vi: ${pNum}`;
      badge.style.background = '#dcfce7';
      badge.style.color = '#15803d';
    }

    // Đưa khung nhìn CAD tới bản vẽ chi tiết nếu có
    if (part.placement?.sheet_id && typeof window.showSource === 'function') {
      try { window.showSource(part.placement.sheet_id); } catch (_) {}
    }
  }

  function showSheetDetailCard(sheet) {
    activeTarget = { type: 'sheet', data: sheet };
    window.activeSmartTarget = activeTarget;

    const card = $('smartTargetDetailCard');
    if (!card) return;

    card.style.display = 'block';

    $('smartTargetRoleIcon').textContent = sheet.is_master ? '⭐' : '📑';
    $('smartTargetTitle').textContent = `Khung bản vẽ: ${sheet.name || 'Bản vẽ'}`;
    $('smartTargetCode').textContent = `(Layout: ${sheet.layout || 'Model'})`;

    const sheetBadge = $('smartTargetSheetBadge');
    if (sheetBadge) {
      sheetBadge.textContent = sheet.is_master ? 'Bản vẽ tổng thể (Master)' : 'Bản vẽ gia công chi tiết';
    }

    // Kích thước khung
    const dimsRow = $('smartTargetDimsRow');
    dimsRow.innerHTML = '';
    dimsRow.innerHTML = `<span style="font-size:11px; font-weight:700; color:#0369a1;">📐 Mục tiêu:</span> <span style="padding: 2px 7px; background: #f1f5f9; color: #475569; border-radius: 4px; font-size: 11px; font-weight: 600;">Khung #${sheet.id}</span>`;

    // Nút mẫu lệnh nhanh cho khung bản vẽ
    const actionRow = $('smartTargetActionChips');
    actionRow.innerHTML = '';

    const btn1 = createActionBtn(`📐 Sửa kích thước trên khung này`, () => {
      insertPromptTemplate(`Khung bản vẽ #${sheet.id}: Sửa kích thước từ [cũ] thành [mới]`);
    });
    actionRow.appendChild(btn1);

    if (sheet.is_master) {
      const btnAssembly = createActionBtn(`🌐 Sửa đường kính & chiều cao khung tổng`, () => {
        insertPromptTemplate(`Khung bản vẽ #${sheet.id}: Sửa đường kính từ 988 thành [800] mm, sửa chiều cao từ 471 thành [480] mm`);
      });
      actionRow.appendChild(btnAssembly);
    }

    // Cập nhật huy hiệu phạm vi
    const badge = $('targetScopeBadge');
    if (badge) {
      badge.textContent = `🎯 Phạm vi: ${sheet.name || 'khung đang chọn'}`;
      badge.style.background = '#e0f2fe';
      badge.style.color = '#0369a1';
    }

    // Xem trước khung bản vẽ này trên CAD Viewer
    if (typeof window.showSource === 'function') {
      try { window.showSource(sheet.id); } catch (_) {}
    }
  }

  function createActionBtn(text, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = text;
    btn.style.cssText = 'padding: 5px 11px; font-size: 11.5px; font-weight: 700; border-radius: 6px; border: 1px solid #7dd3fc; background: #f0f9ff; color: #0284c7; cursor: pointer; transition: all 0.15s ease; box-shadow: 0 1px 2px rgba(2,132,199,0.08);';
    btn.addEventListener('click', onClick);
    btn.addEventListener('mouseenter', () => {
      btn.style.background = '#0284c7';
      btn.style.color = '#ffffff';
    });
    btn.addEventListener('mouseleave', () => {
      btn.style.background = '#f0f9ff';
      btn.style.color = '#0284c7';
    });
    return btn;
  }

  function insertPromptTemplate(text) {
    const textarea = $('changeRequest');
    if (!textarea) return;

    textarea.value = text;
    textarea.focus();

    // Bôi đen phần giữ chỗ [___] hoặc [mới] để người dùng gõ số ngay lập tức
    const placeholderMatch = /\[([^\]]+)\]/.exec(text);
    if (placeholderMatch) {
      const start = placeholderMatch.index;
      const end = start + placeholderMatch[0].length;
      textarea.setSelectionRange(start, end);
    } else {
      textarea.setSelectionRange(text.length, text.length);
    }

    // Cuộn nhẹ tới textarea nếu cần
    textarea.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  function clearTargetSelection() {
    activeTarget = null;
    window.activeSmartTarget = null;

    const select = $('smartTargetSelect');
    if (select) select.value = '__ALL__';

    const card = $('smartTargetDetailCard');
    if (card) card.style.display = 'none';

    const badge = $('targetScopeBadge');
    if (badge) {
      badge.textContent = '🌐 Tự động toàn file';
      badge.style.background = '#e0f2fe';
      badge.style.color = '#0369a1';
    }
  }

  window.loadSmartTargetSelector = loadTargetsForDocument;
  window.clearSmartTargetSelection = clearTargetSelection;

  // Tự động khởi chạy khi DOM sẵn sàng
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
