// 自前の週足チャート (issue #585) の凡例とホバー。チャート一覧と銘柄詳細 (issue #624) で使う。
// 中身はサーバーが返す断片 (/portfolio/charts/weekly/<code>) の SVG と埋め込みの JSON。
(function () {
  var WEEKDAYS = '日月火水木金土';
  function fmtNum(v) { return v == null ? '—' : Math.round(v).toLocaleString('ja-JP'); }
  function fmtShares(v) {
    if (v == null) return '—';
    return v >= 1e8 ? (v / 1e8).toFixed(1) + '億株' : Math.round(v / 1e4).toLocaleString('ja-JP') + '万株';
  }
  function fmtRate(v) { return v == null ? '—' : (v >= 0 ? '+' : '') + (v * 100).toFixed(1) + '%'; }
  function mdOf(iso, addDays, withDow) {
    var p = iso.split('-');
    var d = new Date(+p[0], +p[1] - 1, +p[2] + addDays);
    return (d.getMonth() + 1) + '/' + d.getDate() + (withDow ? '(' + WEEKDAYS[d.getDay()] + ')' : '');
  }
  function swatch(color, dashed) {
    return '<span class="wk-sw" style="border-top:2px ' + (dashed ? 'dashed' : 'solid') + ' ' + color + '"></span>';
  }
  // 日足から補った週は実際の最終営業日を出す。
  function weekLegend(w) {
    var label = w.through ? mdOf(w.through, 0, true) + 'まで' : '週末 ' + mdOf(w.date, 4, false);
    var creditDate = w.credit_date ? '<span class="wk-k">信用 ' + mdOf(w.credit_date, 0, true) + '</span>' : '';
    return '<div><span class="wk-k">' + label + '</span> 終値 <b>' + fmtNum(w.c) + '</b>'
      + swatch('#e90') + '10週 ' + fmtNum(w.ma10) + swatch('#090') + '30週 ' + fmtNum(w.ma30)
      + swatch('#909') + '40週 ' + fmtNum(w.ma40) + swatch('#333', true) + '買い方の平均建値 ' + fmtNum(w.avg_cost)
      + (w.rs_high ? ' <span class="wk-rs-high" title="RSライン (対TOPIX) が52週の新高値">● RS新高値</span>' : '') + '</div>'
      + '<div>' + creditDate + swatch('#c0392b') + '買残 ' + fmtShares(w.buy) + swatch('#2c6fa0') + '売残 ' + fmtShares(w.sell)
      + ' 倍率 ' + (w.ratio == null ? '—' : w.ratio.toFixed(1))
      + swatch('#b8860b') + '評価損益率 <b>' + fmtRate(w.eval_rate) + '</b></div>';
  }
  // 週の途中の最新値は、週末の凡例と分けて日付を付けて出す
  function latestLegend(data) {
    var x = data.latest, parts = [];
    if (x && x.credit_date) {
      parts.push('信用 ' + mdOf(x.credit_date, 0, true) + ' 買残 ' + fmtShares(x.buy) + ' 売残 '
        + fmtShares(x.sell) + ' 評価損益率 ' + fmtRate(x.eval_rate));
    }
    var html = parts.length ? '<span class="wk-k">最新</span> ' + parts.join(' / ') : '';
    if (!data.splits_known) {
      html += ' <span class="wk-warn" title="週足キャッシュに分割の記録がないため、信用残の株数は分割未調整です">分割未確認</span>';
    }
    return html ? '<div class="wk-latest">' + html + '</div>' : '';
  }
  function setupWeeklyChart(box) {
    var dataEl = box.querySelector('.wk-data');
    var svg = box.querySelector('.wk-svg');
    if (!dataEl || !svg) return;
    var data = JSON.parse(dataEl.textContent);
    var weeks = data.weeks, last = weeks.length - 1;
    var legend = box.querySelector('.wk-legend');
    var cursor = svg.querySelector('.wk-cursor');
    var hover = svg.querySelector('.wk-hover');
    var left = parseFloat(svg.dataset.left), step = parseFloat(svg.dataset.step);
    var tail = latestLegend(data);
    function show(i) { legend.innerHTML = weekLegend(weeks[i]) + tail; }
    show(last);
    hover.addEventListener('mousemove', function (e) {
      var pt = svg.createSVGPoint();
      pt.x = e.clientX; pt.y = e.clientY;
      var p = pt.matrixTransform(svg.getScreenCTM().inverse());
      var i = Math.max(0, Math.min(last, Math.floor((p.x - left) / step)));
      var x = left + (i + 0.5) * step;
      cursor.setAttribute('x1', x);
      cursor.setAttribute('x2', x);
      cursor.setAttribute('visibility', 'visible');
      show(i);
    });
    hover.addEventListener('mouseleave', function () {
      cursor.setAttribute('visibility', 'hidden');
      show(last);
    });
  }
  // box に週足の断片を読み込む。isCurrent() が false になったら (ページを送った後に届いた古い応答) 捨てる
  function load(box, code, isCurrent) {
    isCurrent = isCurrent || function () { return true; };
    box.innerHTML = '<div class="wk-note">読み込み中…</div>';
    fetch('/portfolio/charts/weekly/' + encodeURIComponent(code))
      .then(function (r) { return r.text(); })
      .then(function (text) {
        if (!isCurrent()) return;
        box.innerHTML = text;
        setupWeeklyChart(box);
      })
      .catch(function () {
        if (isCurrent()) box.innerHTML = '<div class="wk-note">週足を読み込めませんでした。</div>';
      });
  }

  window.WeeklyChart = { load: load };
})();
