// 最小 markdown 渲染：只做取数回答里真正会出现的那几样。
//
// 为什么不引 marked / markdown-it：内网 CDN 不通，为此打包一个库不值得。
// 为什么值得做：取数回答里最常见的就是字段清单和分组结果——它们都是 markdown 表格，
// 用等宽文本凑合着看和渲染成真表格，观感差得很远。
//
// 安全：**先整体转义，再套标记**。顺序反了就是 XSS。
;(function () {
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
}

/** 表格单元格里的行内标记：**粗体**、`代码` */
function inline(text) {
  return esc(text)
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}

function splitRow(line) {
  return line.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
}

function isDivider(line) {
  return /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(line) && line.includes('-');
}

/** 把一段文本渲染成 HTML。*/
function renderMarkdown(text) {
  const lines = String(text == null ? '' : text).split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    // 表格：当前行以 | 开头，且下一行是分隔行
    if (line.trim().startsWith('|') && i + 1 < lines.length && isDivider(lines[i + 1])) {
      const head = splitRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(splitRow(lines[i]));
        i += 1;
      }
      out.push(
        '<div class="md-table"><table><thead><tr>' +
        head.map(c => '<th>' + inline(c) + '</th>').join('') +
        '</tr></thead><tbody>' +
        rows.map(r => '<tr>' + r.map(c => '<td>' + inline(c) + '</td>').join('') + '</tr>').join('') +
        '</tbody></table></div>'
      );
      continue;
    }

    // 列表
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push('<li>' + inline(lines[i].replace(/^\s*[-*]\s+/, '')) + '</li>');
        i += 1;
      }
      out.push('<ul class="md-list">' + items.join('') + '</ul>');
      continue;
    }

    // 小标题
    if (/^#{1,4}\s+/.test(line)) {
      out.push('<p class="md-h">' + inline(line.replace(/^#{1,4}\s+/, '')) + '</p>');
      i += 1;
      continue;
    }

    // 普通段落：连续非空行合并成一段，段内保留换行
    const para = [];
    while (i < lines.length && lines[i].trim() !== '' &&
           !lines[i].trim().startsWith('|') && !/^\s*[-*]\s+/.test(lines[i]) &&
           !/^#{1,4}\s+/.test(lines[i])) {
      para.push(lines[i]);
      i += 1;
    }
    if (para.length) out.push('<p class="answer">' + inline(para.join('\n')) + '</p>');
    else i += 1;  // 空行
  }
  return out.join('');
}

window.renderMarkdown = renderMarkdown;
})();
