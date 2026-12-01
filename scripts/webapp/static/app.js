/* 銘柄詳細ビュー: click-to-edit + 変更検知 + 四季報追加/削除 */

var MAX_SHIKIHO = 8;

/* --- 決算コメント履歴テーブル: 行クリックで「見通し・反応」セルの折返し表示をトグル (issue #131) --- */
/* デフォルトは1行ellipsis表示。クリックで full-text 折返し表示に展開。 */
function toggleKessanRow(event) {
  var tr = event.target.closest('tr');
  if (!tr) return;
  tr.classList.toggle('kessan-row-expanded');
}

/* --- リッチテキスト表示 → 編集モード切替 (issue #115) --- */
function switchToEdit(displayEl) {
  var editEl = displayEl.nextElementSibling;
  if (!editEl) return;
  displayEl.style.display = 'none';
  editEl.style.display = '';
  editEl.focus();
}

/* --- 編集欄のキー操作 (issue #439 仕様判断 4) ---
   Esc: まだ送っていない編集を取り消して抜ける
   Ctrl+Enter / Cmd+Enter: 編集を終えて保存
   Enter: 複数行の欄では改行、1行の入力欄では確定して保存
   日本語入力の変換中の Esc・Enter は変換の取消・確定なので反応しない。 */
document.addEventListener('keydown', function(e) {
  if (e.isComposing || e.keyCode === 229) return;
  var isEsc = e.key === 'Escape';
  var isEnter = e.key === 'Enter';
  if (!isEsc && !isEnter) return;
  var el = document.activeElement;
  if (!el || !(el.tagName === 'TEXTAREA' || el.tagName === 'INPUT' || el.tagName === 'SELECT')) return;
  var commitKey = isEnter && (e.ctrlKey || e.metaKey);

  /* 画面側で取消・確定を持つ欄 (売買履歴の振り返りメモ) */
  if (el._editKeys) {
    if (isEsc) { e.preventDefault(); el._editKeys.cancel(); }
    else if (commitKey) { e.preventDefault(); el._editKeys.commit(); }
    return;
  }
  /* 決算エディタ: Esc は取り消して閉じる、Ctrl+Enter は保存して閉じる */
  if (el.classList.contains('kessan-field')) {
    var editor = el.closest('.kessan-editor');
    var li = editor ? editor.closest('.kessan-stock') : null;
    if (!li) return;
    if (isEsc) {
      e.preventDefault();
      cancelKessanEdit(li);
    } else if (commitKey) {
      e.preventDefault();
      el.blur();  /* focusout の自動保存に任せる */
      editor.style.display = 'none';
    }
    return;
  }
  /* 自動保存の欄 (詳細画面) */
  if (el.dataset.form && (el.classList.contains('editable-field') || el.classList.contains('editable-select'))) {
    if (isEsc) {
      e.preventDefault();
      cancelFieldEdit(el);
      if (el.id === 'rating-badge-select') document.getElementById('rating-badge-wrap').focus();
    } else if (commitKey || (isEnter && el.tagName === 'INPUT')) {
      e.preventDefault();
      el.blur();
    }
    return;
  }
  /* それ以外の入力欄は従来どおりフォーカスを外すだけ */
  if (isEsc) el.blur();
});

/* 取り消した直後に「元に戻す」を数秒出す (長いメモを誤って消す事故への備え)。
   保存状態の表示 (失敗・再試行) を消さないよう、別の要素にする。 */
function showCancelled(anchor, undo) {
  var el = anchor._cancelEl;
  if (!el || !el.isConnected) {
    el = document.createElement('span');
    el.className = 'save-status cancelled';
    anchor.insertAdjacentElement('afterend', el);
    anchor._cancelEl = el;
  }
  clearTimeout(el._timer);
  el.textContent = '取り消しました ';
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = '元に戻す';
  btn.addEventListener('click', function(ev) {
    ev.stopPropagation();
    clearTimeout(el._timer);
    el.remove();
    undo();
  });
  el.appendChild(btn);
  el._timer = setTimeout(function() { el.remove(); }, 8000);
}

/* 戻す先は「その欄で最後に送信した値」(送信がまだなら画面を開いたときの値)。
   送信済み・通信中の変更まで画面だけ戻すと、後から届いた保存で DB と食い違う。 */
var _lastSent = {};
function cancelFieldEdit(el) {
  var saved = initialValues[el.name] || '';
  var target = (el.name in _lastSent) ? _lastSent[el.name] : saved;
  var discarded = el.value;
  if (discarded !== target) {
    el.value = target;
    el.classList.toggle('dirty', target !== saved);
    showCancelled(el, function() {
      el.value = discarded;
      el.classList.toggle('dirty', discarded !== saved);
      el.focus();
    });
  }
  el.blur();
}

/* --- 初期値を記録（変更検知用、display:none の要素も含む） --- */
var initialValues = {};
document.querySelectorAll('.editable-field, .editable-select').forEach(function(el) {
  initialValues[el.name] = el.value;
});

/* --- 四季報エリアのDOM構造スナップショット（revert用） --- */
var shikihoEditArea = document.getElementById('shikiho-edit-area');
var shikihoInitialHTML = shikihoEditArea ? shikihoEditArea.innerHTML : '';

/* --- 変更検知: 編集すると保存バーを表示 --- */
document.addEventListener('input', function(e) {
  var el = e.target;
  if (!el.classList.contains('editable-field') && !el.classList.contains('editable-select')) return;
  var formName = el.dataset.form;
  if (!formName) return;
  var changed = el.value !== (initialValues[el.name] || '');
  el.classList.toggle('dirty', changed);
  updateSaveBar(formName);
});

function updateSaveBar(formName) {
  var fields = document.querySelectorAll('[data-form="' + formName + '"]');
  var hasDirty = Array.from(fields).some(function(f) { return f.classList.contains('dirty'); });
  var bar = document.getElementById('save-bar-' + formName);
  if (bar) bar.classList.toggle('visible', hasDirty);
}

/* --- 元に戻す --- */
function revertForm(formName) {
  if (formName === 'shikiho') {
    revertShikiho();
    return;
  }
  document.querySelectorAll('[data-form="' + formName + '"]').forEach(function(el) {
    if (initialValues[el.name] !== undefined) {
      el.value = initialValues[el.name];
    }
    el.classList.remove('dirty');
  });
  updateSaveBar(formName);
}

/* --- 四季報: DOM構造ごと復元して初期値を再適用 --- */
function revertShikiho() {
  var area = document.getElementById('shikiho-edit-area');
  if (!area) return;
  /* DOM構造を初期状態に復元（行の追加/削除を巻き戻す） */
  area.innerHTML = shikihoInitialHTML;
  /* 復元されたフィールドに初期値を再適用 */
  area.querySelectorAll('.editable-field').forEach(function(el) {
    if (initialValues[el.name] !== undefined) {
      el.value = initialValues[el.name];
    }
    el.classList.remove('dirty');
  });
  /* overview も初期値に戻す（shikihoフォーム内の非四季報エリアフィールド） */
  document.querySelectorAll('[data-form="shikiho"]').forEach(function(el) {
    if (!area.contains(el)) {
      if (initialValues[el.name] !== undefined) {
        el.value = initialValues[el.name];
      }
      el.classList.remove('dirty');
    }
  });
  updateSaveBar('shikiho');
}

/* --- 保存状態の表示 (issue #439 U4) ---
   自動保存は失敗しても何も言わなかったため、欄のそばに状態を出す。
   state: 'saving' / 'saved' / 'failed' / '' (消す)。失敗時は retry を呼ぶ再試行ボタンを付ける。 */
function setSaveStatus(anchor, state, retry) {
  if (!anchor) return;
  var el = anchor._saveStatusEl;
  if (!el || !el.isConnected) {
    el = document.createElement('span');
    anchor.insertAdjacentElement('afterend', el);
    anchor._saveStatusEl = el;
  }
  clearTimeout(el._timer);
  el.className = 'save-status' + (state ? ' ' + state : '');
  el.textContent = '';
  if (state === 'saving') {
    el.textContent = '保存中…';
  } else if (state === 'saved') {
    el.textContent = '保存済み';
    el._timer = setTimeout(function() { setSaveStatus(anchor, ''); }, 2500);
  } else if (state === 'failed') {
    el.textContent = '保存できませんでした ';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '再試行';
    btn.addEventListener('click', function(ev) {
      ev.stopPropagation();
      if (retry) retry();
    });
    el.appendChild(btn);
  }
}

/* --- 保存の直列化（リクエスト順序を保証）と状態表示 ---
   send は Promise を返す。HTTP 失敗は throw すること。送った値と今の値が違う
   (保存中に書き足した) ときは false を返すと「保存済み」を出さない。 */
var _saveQueue = Promise.resolve();
var _savePending = 0;
function queueSave(anchor, send, retry) {
  _savePending++;
  setSaveStatus(anchor, 'saving');
  _saveQueue = _saveQueue.then(send).then(function(clean) {
    _savePending--;
    setSaveStatus(anchor, clean === false ? '' : 'saved');
  }, function() {
    /* 失敗してもキューは継続する。入力と未保存の印は残す */
    _savePending--;
    setSaveStatus(anchor, 'failed', retry);
  });
  return _saveQueue;
}

/* --- 非同期フォーム送信 --- */
function submitFormAsync(form, anchor) {
  var formData = new FormData(form);
  /* form 属性でひもづくフォーム外のフィールド (ヘッダーの評価・分析日) も含める */
  var fields = Array.from(form.elements).filter(function(el) {
    return el.name && el.classList &&
      (el.classList.contains('editable-field') || el.classList.contains('editable-select'));
  });
  /* フィールド自体が手動編集されたかをサーバに渡す。
     値が送信されるだけでは「未編集の初期値」か区別できないため、
     dirty フラグを hidden 的に追加する。 */
  var sent = {};
  fields.forEach(function(el) {
    formData.set(el.name + '__dirty', el.classList.contains('dirty') ? '1' : '');
    sent[el.name] = el.value;
    _lastSent[el.name] = el.value;
  });
  anchor = anchor || form;
  queueSave(anchor, function() {
    return fetch(form.action, { method: 'POST', body: formData }).then(function(response) {
      if (!response.ok) throw new Error('HTTP ' + response.status);
      /* 保存完了: 送った値を初期値にする。保存中に書き足した欄は dirty のまま残す */
      var clean = true;
      fields.forEach(function(el) {
        initialValues[el.name] = sent[el.name];
        var changed = el.value !== sent[el.name];
        el.classList.toggle('dirty', changed);
        if (changed) clean = false;
      });
      var formName = (form.querySelector('[data-form]') || {}).dataset;
      if (formName && formName.form) updateSaveBar(formName.form);
      return clean;
    });
  }, function() { submitFormAsync(form, anchor); });
}

/* --- フォーカスアウト時の自動保存 --- */
var _autoSaveFormIds = {
  'ir': 'ir-comment-form',
  'memo': 'memo-form',
  'shikiho': 'shikiho-form'
};

document.addEventListener('focusout', function(e) {
  var el = e.target;
  if (!el.classList.contains('editable-field') && !el.classList.contains('editable-select')) return;
  var formName = el.dataset.form;
  if (!formName) return;

  /* フォーカス移動先が同じフォーム内なら保存しない（タブ移動対応） */
  setTimeout(function() {
    var next = document.activeElement;
    if (next && next.dataset && next.dataset.form === formName) return;

    /* dirty なフィールドがあれば自動保存 */
    var fields = document.querySelectorAll('[data-form="' + formName + '"]');
    var hasDirty = Array.from(fields).some(function(f) { return f.classList.contains('dirty'); });
    if (!hasDirty) return;

    var formId = _autoSaveFormIds[formName];
    if (!formId) return;
    var form = document.getElementById(formId);
    if (form) submitFormAsync(form, el);
  }, 100);
});

/* --- 四季報: 時期自動判定 --- */
function currentShikihoPeriod() {
  var now = new Date();
  var yy = now.getFullYear() % 100;
  var m = now.getMonth() + 1;
  /* 発売月の翌月まで: 12-2月→X.12, 3-5月→X.3, 6-8月→X.6, 9-11月→X.9 */
  if (m <= 2) return (yy - 1) + '.12';
  if (m <= 5) return yy + '.3';
  if (m <= 8) return yy + '.6';
  if (m <= 11) return yy + '.9';
  return yy + '.12';
}

/* --- 四季報コメント: 追加/削除 --- */
function updateShikihoState(opts) {
  var save = (opts && opts.save !== undefined) ? opts.save : true;
  var entries = document.querySelectorAll('#shikiho-edit-area .shikiho-entry');
  var count = entries.length;
  var countEl = document.getElementById('shikiho-count');
  if (countEl) countEl.textContent = count;
  entries.forEach(function(entry, i) {
    var hidden = entry.querySelector('input[type=hidden]');
    var span = entry.querySelector('span');
    if (hidden) {
      span.textContent = hidden.value || '-';
      hidden.name = 'shikiho_periods_' + i;
    }
    var ta = entry.querySelector('textarea');
    ta.name = 'shikiho_comments_' + i;
  });
  var btn = document.getElementById('btn-add-shikiho');
  if (btn) {
    btn.style.display = '';
    btn.textContent = '+ 追加';
  }
  /* 件数変更時は非同期で自動保存（save=false で抑制可能） */
  if (save) {
    var form = document.getElementById('shikiho-form');
    if (form) submitFormAsync(form);
  }
}

function addShikiho() {
  var area = document.getElementById('shikiho-edit-area');
  if (!area) return;
  var entries = area.querySelectorAll('.shikiho-entry');
  /* 8件以上なら最古（末尾）を削除してから追加 */
  if (entries.length >= MAX_SHIKIHO) {
    entries[entries.length - 1].remove();
    entries = area.querySelectorAll('.shikiho-entry');
  }
  var idx = entries.length;
  var period = currentShikihoPeriod();
  var div = document.createElement('div');
  div.className = 'shikiho-entry';
  div.style.cssText = 'display:flex;align-items:start;gap:0.3em;margin-bottom:0.3em;';
  div.innerHTML =
    '<span style="font-size:0.8em;color:#888;min-width:3em;padding-top:0.6em;">' + period + '</span>' +
    '<input type="hidden" name="shikiho_periods_' + idx + '" value="' + period + '">' +
    '<textarea class="editable-field" name="shikiho_comments_' + idx + '" rows="4" style="flex:1;" data-form="shikiho" placeholder="四季報コメントを入力..."></textarea>';
  // 一括更新ページと同様に、新しい今号コメントを先頭へ追加する。
  area.prepend(div);
  var ta = div.querySelector('textarea');
  /* UI更新のみ、保存はしない（空のtextareaで保存するとデータロスになる） */
  updateShikihoState({ save: false });
  ta.focus();
}

function removeShikiho(btn) {
  btn.closest('.shikiho-entry').remove();
  updateShikihoState();
}

/* ==========================================================
 * 決算カレンダー (issue #127)
 *   インラインアコーディオン: クリックで入力欄を展開
 *   blur で自動保存 (_saveQueue 経由で直列化)
 * ========================================================== */

/* 銘柄行クリック: リンク・エディタ内クリックは除外して編集UIを展開 */
function handleKessanRowClick(e, li) {
  /* 親要素を辿って、クリック起点が除外対象（リンク・エディタ内）か判定 */
  var target = e.target;
  while (target && target !== li) {
    if (target.tagName === 'A') return;
    if (target.classList && target.classList.contains('kessan-editor')) return;
    if (target.classList && target.classList.contains('kessan-comment-view')) return;
    target = target.parentNode;
  }
  openKessanEditor(li);
}

function openKessanEditor(li) {
  var editor = li.querySelector('.kessan-editor');
  if (!editor) return;

  var isOpen = editor.style.display !== 'none';
  if (isOpen) {
    editor.style.display = 'none';
    return;
  }

  editor.style.display = '';
  if (editor.dataset.loaded === '0') {
    var code = li.dataset.code;
    var kessanbi = li.dataset.kessanbi;
    var url = '/api/kessan_comment/' + encodeURIComponent(code) +
              '?kessanbi=' + encodeURIComponent(kessanbi);
    fetch(url).then(function(res) {
      return res.ok ? res.json() : null;
    }).then(function(data) {
      if (!data) return;
      var preExp = editor.querySelector('.kessan-pre-expectation');
      var preOut = editor.querySelector('.kessan-pre-outlook');
      var postCom = editor.querySelector('.kessan-post-comment');
      var matagi = editor.querySelector('.kessan-matagi');
      if (preExp) preExp.value = data.pre_expectation || '';
      if (preOut) preOut.value = data.pre_outlook || '';
      if (postCom) postCom.value = data.post_comment || '';
      if (matagi) matagi.checked = !!data.kessan_matagi;
      updatePostPriceChangeDisplay(editor, data);
      editor.dataset.loaded = '1';
      rememberKessanInitialValues(editor);
    }).catch(function() { /* ネットワーク失敗時は静かに無視 */ });
  }

  var preOutEl = editor.querySelector('.kessan-pre-outlook');
  if (preOutEl) preOutEl.focus();
}

function kessanFieldValue(el) {
  return el.type === 'checkbox' ? (el.checked ? '1' : '0') : el.value;
}

/* values を渡すとその値 (送信時点のスナップショット) を初期値にする */
function rememberKessanInitialValues(editor, values) {
  editor.querySelectorAll('.kessan-field').forEach(function(el, i) {
    el.dataset.initial = values ? values[i] : kessanFieldValue(el);
  });
}

/* 1d/5d/20d 反応率を editor の post-price-change スパンに反映する。
   API が空文字を返したときは、テンプレ初期描画で入っている値を
   上書きしない（market 側の補完計算結果が消えないようにするため）。
   API の生値 (+3.2) にテンプレと同じ % 単位を付けて表示する。 */
function updatePostPriceChangeDisplay(editor, data) {
  var postPc = editor.querySelector('.kessan-post-price-change');
  if (!postPc) return;
  var changes = data.post_price_changes || {};
  var pc1Span = postPc.querySelector('.kessan-pc-1d');
  var pc5Span = postPc.querySelector('.kessan-pc-5d');
  var pc20Span = postPc.querySelector('.kessan-pc-20d');
  if (pc1Span && changes['1d']) pc1Span.textContent = changes['1d'] + '%';
  if (pc5Span && changes['5d']) pc5Span.textContent = changes['5d'] + '%';
  if (pc20Span && changes['20d']) pc20Span.textContent = changes['20d'] + '%';
}

function setKessanFieldValues(fields, values) {
  fields.forEach(function(el, i) {
    if (el.type === 'checkbox') el.checked = values[i] === '1';
    else el.value = values[i];
  });
}

/* Esc: まだ送っていない編集を取り消してエディタを閉じる */
function cancelKessanEdit(li) {
  var editor = li.querySelector('.kessan-editor');
  if (!editor) return;
  var active = document.activeElement;
  if (editor.dataset.loaded === '1') {
    var fields = Array.from(editor.querySelectorAll('.kessan-field'));
    var target = editor._lastSent || fields.map(function(el) {
      return el.dataset.initial || (el.type === 'checkbox' ? '0' : '');
    });
    var discarded = fields.map(kessanFieldValue);
    setKessanFieldValues(fields, target);
    if (discarded.some(function(v, i) { return v !== target[i]; })) {
      showCancelled(editor, function() {
        editor.style.display = '';
        setKessanFieldValues(fields, discarded);
        if (active && active.focus) active.focus();
      });
    }
  }
  if (active && editor.contains(active)) active.blur();
  editor.style.display = 'none';
}

function isKessanDirty(editor) {
  var dirty = false;
  editor.querySelectorAll('.kessan-field').forEach(function(el) {
    var current = el.type === 'checkbox' ? (el.checked ? '1' : '0') : el.value;
    if (current !== (el.dataset.initial || '')) dirty = true;
  });
  return dirty;
}

function saveKessanFromEditor(li) {
  var editor = li.querySelector('.kessan-editor');
  if (!editor) return;
  if (!isKessanDirty(editor)) return;

  var code = li.dataset.code;
  var kessanbi = li.dataset.kessanbi;
  var quarter = li.dataset.quarter || '0';
  var preExp = editor.querySelector('.kessan-pre-expectation');
  var preOut = editor.querySelector('.kessan-pre-outlook');
  var postCom = editor.querySelector('.kessan-post-comment');
  var matagi = editor.querySelector('.kessan-matagi');

  var formData = new FormData();
  formData.append('kessanbi', kessanbi);
  formData.append('quarter', quarter);
  formData.append('pre_expectation', preExp ? preExp.value : '');
  formData.append('pre_outlook', preOut ? preOut.value : '');
  formData.append('post_comment', postCom ? postCom.value : '');
  /* kessan_matagi は checkbox が初期値と変わった時のみ送信する。
     (未操作で常に送ると save_kessan_comment 側で override 扱いになり、
      held_before && held_after による自動昇格が効かなくなる) */
  if (matagi) {
    var initial = matagi.dataset.initial || '0';
    var current = matagi.checked ? '1' : '0';
    if (current !== initial) {
      formData.append('kessan_matagi', current);
    }
  }

  var url = '/api/kessan_comment/' + encodeURIComponent(code);
  var sent = Array.from(editor.querySelectorAll('.kessan-field')).map(kessanFieldValue);
  editor._lastSent = sent;
  /* エディタを閉じた後も失敗が見えるよう、状態はエディタの外 (直後) に出す */
  queueSave(editor, function() {
    return fetch(url, { method: 'POST', body: formData }).then(function(res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    }).then(function(data) {
      /* 初期値リセット (送った値。保存中に書き足した分は未保存のまま残す) */
      rememberKessanInitialValues(editor, sent);
      updatePostPriceChangeDisplay(editor, data);
      /* 閲覧用 view DOM を再構築（リロード不要で反映） */
      updateKessanViewDOM(li, data);
      /* has-comment クラス付与で左縁に色がつく */
      if (data.pre_outlook || data.post_comment || data.pre_expectation) {
        li.classList.add('has-comment');
      } else {
        li.classList.remove('has-comment');
      }
      return !isKessanDirty(editor);
    });
  }, function() { saveKessanFromEditor(li); });
}

/* 保存成功後、li 内の表示用 DOM（見通し・反応・期待度バッジ・決算またぎ）を更新 */
function updateKessanViewDOM(li, data) {
  var isPast = li.dataset.isPast === '1';

  /* 決算またぎ ◆ マーク */
  var matagiMark = li.querySelector('.kessan-matagi-mark');
  if (data.kessan_matagi) {
    if (!matagiMark) {
      matagiMark = document.createElement('span');
      matagiMark.className = 'kessan-matagi-mark';
      matagiMark.title = '決算またぎ保有';
      matagiMark.textContent = '◆';
      var statusBadge = li.querySelector('.status-badge');
      var refNode = statusBadge ? statusBadge.nextSibling : li.firstChild;
      li.insertBefore(matagiMark, refNode);
    }
  } else if (matagiMark) {
    matagiMark.remove();
  }

  /* 期待度バッジ */
  var badge = li.querySelector('.kessan-expectation-badge');
  if (data.pre_expectation) {
    if (badge) {
      badge.className = 'kessan-expectation-badge exp-' + data.pre_expectation;
      badge.textContent = data.pre_expectation;
    } else {
      badge = document.createElement('span');
      badge.className = 'kessan-expectation-badge exp-' + data.pre_expectation;
      badge.textContent = data.pre_expectation;
      /* 4Q ラベルの後ろ、変動率の前に挿入 */
      var qLabel = li.querySelector('.kessan-q-label');
      var refNode = qLabel ? qLabel.nextSibling : li.querySelector('.kessan-comment-view');
      li.insertBefore(badge, refNode || li.firstChild);
    }
  } else if (badge) {
    badge.remove();
  }

  /* 見通し・反応の view ブロック */
  var view = li.querySelector('.kessan-comment-view');
  var hasPreOut = !!data.pre_outlook;
  var hasPostCom = isPast && !!data.post_comment;

  if (!hasPreOut && !hasPostCom) {
    if (view) view.remove();
    return;
  }

  if (!view) {
    view = document.createElement('div');
    view.className = 'kessan-comment-view';
    /* エディタの直前に挿入 */
    var editor = li.querySelector('.kessan-editor');
    li.insertBefore(view, editor);
  }
  view.innerHTML = '';
  if (hasPreOut) {
    var pre = document.createElement('div');
    pre.className = 'kessan-pre-view';
    var preLabel = document.createElement('span');
    preLabel.className = 'kessan-view-label';
    preLabel.textContent = '見通し:';
    pre.appendChild(preLabel);
    pre.appendChild(document.createTextNode(' ' + data.pre_outlook));
    view.appendChild(pre);
  }
  if (hasPostCom) {
    var post = document.createElement('div');
    post.className = 'kessan-post-view';
    var postLabel = document.createElement('span');
    postLabel.className = 'kessan-view-label';
    postLabel.textContent = '反応:';
    post.appendChild(postLabel);
    post.appendChild(document.createTextNode(' ' + data.post_comment));
    view.appendChild(post);
  }
}

/* フォーカスアウトで保存。kessan-field からのフォーカス遷移先が
   同じエディタ内なら保存しない（タブ移動対応） */
document.addEventListener('focusout', function(e) {
  var el = e.target;
  if (!el.classList || !el.classList.contains('kessan-field')) return;
  var editor = el.closest('.kessan-editor');
  if (!editor) return;

  setTimeout(function() {
    var next = document.activeElement;
    if (next && editor.contains(next)) return;
    var li = editor.closest('.kessan-stock');
    if (li) saveKessanFromEditor(li);
  }, 100);
});

/* Enter 押下でセレクトを確定させた時にもフォーカスアウトを促す（select は change で明示的に） */
document.addEventListener('change', function(e) {
  var el = e.target;
  if (!el.classList || !el.classList.contains('kessan-pre-expectation')) return;
  var li = el.closest('.kessan-stock');
  if (li) saveKessanFromEditor(li);
});

/* --- 離脱確認 (issue #439 U4) ---
   自動保存はフォーカスを外した瞬間に送るので、書いてすぐリンクを押すと通信が
   途中で切れて内容が失われる。未保存・順番待ち・通信中・失敗のどれかがあれば確認する。 */
function hasUnsavedEdits() {
  if (_savePending > 0) return true;
  if (document.querySelector('[data-form].dirty, .save-status.failed')) return true;
  var kessanDirty = Array.from(document.querySelectorAll('.kessan-editor')).some(function(editor) {
    return editor.dataset.loaded === '1' && isKessanDirty(editor);
  });
  if (kessanDirty) return true;
  return Array.from(document.querySelectorAll('.review-memo-ta')).some(function(ta) {
    var cell = ta.closest('.review-memo-cell');
    return cell && ta.value !== cell.dataset.memo;
  });
}

/* 通常のフォーム送信はそれ自体が保存なので確認しない */
var _nativeSubmit = false;
document.addEventListener('submit', function(e) {
  if (!e.defaultPrevented) _nativeSubmit = true;
});
window.addEventListener('beforeunload', function(e) {
  if (_nativeSubmit || !hasUnsavedEdits()) return;
  e.preventDefault();
  e.returnValue = '';
});

/* id 付き details 要素の開閉状態を localStorage に記憶し、ページ再訪時に復元する。
   現状は disclosure ページの「さらに前の決算」(#kessan-older-past) を主対象とする。 */
document.addEventListener('DOMContentLoaded', function() {
  document.querySelectorAll('details[id]').forEach(function(d) {
    var key = 'details-open:' + d.id;
    if (localStorage.getItem(key) === '1') d.open = true;
    d.addEventListener('toggle', function() {
      localStorage.setItem(key, d.open ? '1' : '0');
    });
  });
});


/* data-remember-open の details は、開・閉の両方を localStorage に記憶して戻す (issue #624)。
   値が同じなら銘柄をまたいで同じ状態になる (銘柄詳細の評価台帳)。上の details[id] は「開」だけを戻す。 */
document.addEventListener('DOMContentLoaded', function() {
  document.querySelectorAll('details[data-remember-open]').forEach(function(d) {
    var key = 'details-state:' + d.dataset.rememberOpen;
    var saved = localStorage.getItem(key);
    if (saved === '1') d.open = true;
    if (saved === '0') d.open = false;
    d.addEventListener('toggle', function() {
      localStorage.setItem(key, d.open ? '1' : '0');
    });
  });
});


/* U10: 見た目を増やさず、既存のクリック編集をキーボードでも開く。 */
document.addEventListener('DOMContentLoaded', function() {
  document.querySelectorAll('.portfolio-list td.editable, .portfolio-list td[data-stop]').forEach(function(cell) {
    cell.tabIndex = 0;
    cell.setAttribute('aria-label', cell.title || '編集');
    cell.addEventListener('keydown', function(e) {
      if (e.target !== cell || e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        cell.click();
      }
    });
  });

  /* PC は従来のホバー説明を維持。タッチ主体の端末だけ表示自体を説明の入口にする。
     リンク・編集・逆指値がある箇所には割り当てない。 */
  if (!window.matchMedia('(hover: none) and (pointer: coarse)').matches) return;
  var sources = Array.from(document.querySelectorAll(
    '[data-tap-explain][title], .cr-label[title], .cr-value[title]'
  )).filter(function(el) { return el.title.trim() && !el.querySelector('a, button, input, select, textarea'); });
  if (!sources.length) return;
  var panel = document.createElement('div');
  panel.id = 'metric-explanation';
  panel.setAttribute('popover', 'auto');
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-label', '指標の説明');
  panel.setAttribute('aria-describedby', 'metric-explanation-text');
  var text = document.createElement('div');
  text.id = 'metric-explanation-text';
  panel.appendChild(text);
  var opener;
  var close = document.createElement('button');
  close.type = 'button';
  close.textContent = '閉じる';
  close.addEventListener('click', function() { panel.hidePopover(); opener.focus(); });
  panel.appendChild(close);
  document.body.appendChild(panel);
  panel.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      panel.hidePopover();
      opener.focus();
    }
  });
  panel.addEventListener('toggle', function(e) {
    if (e.newState === 'closed' && opener) opener.setAttribute('aria-expanded', 'false');
  });
  sources.forEach(function(source) {
    source.tabIndex = 0;
    source.setAttribute('aria-label', (source.textContent.trim() || '指標') + 'の説明');
    source.setAttribute('aria-haspopup', 'dialog');
    source.setAttribute('aria-controls', panel.id);
    source.setAttribute('aria-expanded', 'false');
    source.classList.add('tap-explanation');
    source.addEventListener('click', function(e) {
      e.stopPropagation();
      if (panel.matches(':popover-open')) panel.hidePopover();
      if (opener) opener.setAttribute('aria-expanded', 'false');
      opener = source;
      text.textContent = source.title;
      panel.showPopover();
      source.setAttribute('aria-expanded', 'true');
      close.focus();
    });
    source.addEventListener('keydown', function(e) {
      if (e.target === source && (e.key === 'Enter' || e.key === ' ')) {
        e.preventDefault();
        source.click();
      }
    });
  });
});
