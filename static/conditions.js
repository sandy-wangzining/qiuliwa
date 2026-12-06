function conditionMetric() {
  return catalogMetrics.find(metric => metric.metric === $('conditionMetric').value);
}

function conditionOptions() {
  return (conditionMetric() || {}).filter_options || [];
}

function fillConditionDimensions(selected) {
  const metric = conditionMetric() || {};
  // 目录按卡片真实能力下发 time_grains（只支持逐日就只给「天」）；没下发的沿用完整粒度。
  const grains = metric.time_grains || ['天', '周', '月', '季', '年'];
  const options = [...(metric.dimension_options || []),
    ...grains.map(label => ({name: label, label: '按' + label}))];
  for (const name of selected) {
    if (!options.some(option => option.name === name)) options.push({name, label: name});
  }
  $('conditionDimensions').innerHTML = options.map(option => '<option value="' + esc(option.name) + '"' +
    (selected.includes(option.name) ? ' selected' : '') + '>' + esc(option.label) + '</option>').join('');
}

function addConditionFilter(item = null, aggregate = false) {
  const row = document.createElement('div');
  row.className = 'condition-filter';
  const metric = conditionMetric() || {};
  const options = [...conditionOptions()];
  if (item && item.column && !options.some(option => option.name === item.column)) {
    options.push({name: item.column, label: item.column});
  }
  // 多表产品卡只接受产品等值 / in，且不支持汇总筛选。
  const ops = metric.filter_ops || ['=', '!=', '>', '>=', '<', '<=', 'in', 'not in', 'like', 'is null', 'is not null'];
  const scope = metric.allow_having === false
    ? '<input type="hidden" data-field="scope" value="row">'
    : '<select aria-label="筛选范围" data-field="scope"><option value="row">明细条件</option>' +
      '<option value="aggregate">汇总值条件</option></select>';
  row.innerHTML = scope + '<select aria-label="筛选字段" data-field="column">' +
    options.map(option => '<option value="' + esc(option.name) + '">' + esc(option.label.slice(0, 60)) +
      '</option>').join('') + '</select><select aria-label="比较方式" data-field="op">' +
    ops.map(op => '<option value="' + esc(op) + '">' + esc(op) + '</option>').join('') +
    '</select><input data-field="value" aria-label="筛选值" maxlength="1000" placeholder="多个值用逗号分隔">' +
    '<button type="button" aria-label="移除此筛选">移除</button>';
  const field = key => row.querySelector('[data-field="' + key + '"]');
  const scopeField = field('scope');
  if (scopeField && scopeField.tagName === 'SELECT') scopeField.value = aggregate ? 'aggregate' : 'row';
  if (item) {
    if (item.column) field('column').value = item.column;
    field('op').value = item.op;
    field('value').value = Array.isArray(item.value) ? item.value.join(', ') : (item.value == null ? '' : String(item.value));
  }
  function update() {
    const aggregate = !!scopeField && scopeField.tagName === 'SELECT' && scopeField.value === 'aggregate';
    field('column').hidden = aggregate;
    for (const option of field('op').options) {
      option.disabled = aggregate && !['=', '!=', '>', '>=', '<', '<='].includes(option.value);
    }
    if (field('op').selectedOptions[0] && field('op').selectedOptions[0].disabled) field('op').value = '=';
    field('value').disabled = ['is null', 'is not null'].includes(field('op').value);
  }
  if (scopeField && scopeField.tagName === 'SELECT') scopeField.onchange = update;
  field('op').onchange = update;
  row.querySelector('button').onclick = () => row.remove();
  $('conditionFilters').appendChild(row);
  update();
}

function setConfirmedConditions(conditions) {
  confirmedConditions = conditions ? JSON.parse(JSON.stringify(conditions)) : null;
  const editor = $('conditionEditor');
  const metric = conditions && catalogMetrics.find(item => item.metric === conditions.metric);
  // 目录已就绪却找不到历史指标：当前模式已经没法按原条件复跑，编辑也没有字段可选。
  // 隐藏编辑器，由 refreshHistoryReplayNote 说明「目录不再提供该指标」。
  const metricGone = catalogState === 'ready' && conditions && conditions.metric && !metric;
  editor.hidden = !conditions || metricGone || (!conditions.plan && !(metric && metric.multi_table));
  if (editor.hidden) { editor.open = false; return; }
  $('conditionMetric').innerHTML = catalogMetrics.map(item => '<option value="' + esc(item.metric) + '">' + esc(item.label) + '</option>').join('');
  $('conditionMetric').value = conditions.metric;
  $('conditionTime').value = conditions.time;
  $('conditionEntityType').value = conditions.entity ? conditions.entity.type : 'app';
  const values = conditions.entity ? conditions.entity.value : [];
  $('conditionEntities').value = Array.isArray(values) ? values.join(', ') : values;
  fillConditionDimensions(conditions.dimensions || []);
  const plan = conditions.plan || {};
  $('conditionOrder').value = plan.order_by || 'metric';
  $('conditionDirection').value = plan.descending == null ? 'auto' : plan.descending ? 'desc' : 'asc';
  $('conditionLimit').value = plan.limit || '';
  $('conditionFilters').innerHTML = '';
  (plan.filters || []).forEach(filter => addConditionFilter(filter));
  (plan.having || []).forEach(filter => addConditionFilter(filter, true));
  $('conditionSummary').textContent = [metric ? metric.label : conditions.metric, conditions.time,
    $('conditionEntities').value || '全部对象',
    (conditions.dimensions || []).length
      ? (conditions.dimensions || []).map(name => name === 'app_name' ? '产品' : name).join('、')
      : (metric && metric.multi_table ? '按日' : '汇总'),
    (conditions.filters || []).join('；')].filter(Boolean).join(' · ');
  $('conditionError').hidden = true;
  updateComposer();
}

function readConditionEditor() {
  const plan = {filters: [], having: [], order_by: $('conditionOrder').value,
    descending: $('conditionDirection').value === 'auto' ? null : $('conditionDirection').value === 'desc',
    limit: $('conditionLimit').value ? Number($('conditionLimit').value) : null, unsupported: ''};
  if (plan.limit != null && (!Number.isInteger(plan.limit) || plan.limit < 1 || plan.limit > 10000)) {
    throw Error('前 N 条必须在 1～10000 之间');
  }
  const phrases = [];
  for (const row of $('conditionFilters').children) {
    const field = key => row.querySelector('[data-field="' + key + '"]').value;
    const aggregate = field('scope') === 'aggregate', op = field('op'), column = field('column');
    const option = conditionOptions().find(item => item.name === column);
    const numeric = aggregate || (option && /^(tinyint|smallint|int|bigint|float|double|decimal)/i.test(option.type));
    const literal = text => {
      if (!text.trim()) throw Error('请填写筛选值，或移除这条筛选');
      if (option && /^boolean/i.test(option.type) && !aggregate) {
        if (!/^(true|false|0|1)$/i.test(text.trim())) throw Error('布尔字段请填写 true 或 false');
        return /^(true|1)$/i.test(text.trim());
      }
      if (!numeric) return text.trim();
      if (!aggregate && /^(true|false)$/i.test(text.trim())) return /^true$/i.test(text.trim());
      const number = Number(text);
      if (!Number.isFinite(number) || (Number.isInteger(number) && !Number.isSafeInteger(number))) {
        throw Error('数值格式不正确或超出可精确表示的范围');
      }
      return number;
    };
    const value = ['is null', 'is not null'].includes(op) ? null : ['in', 'not in'].includes(op)
      ? field('value').split(/[,，、]/).map(literal) : literal(field('value'));
    const item = {op, value};
    if (!aggregate) item.column = column;
    (aggregate ? plan.having : plan.filters).push(item);
    phrases.push((aggregate ? '汇总值' : '明细筛选：' + (option ? option.label : column)) + ' ' + op + ' ' + (value == null ? '' : value));
  }
  const values = $('conditionEntities').value.split(/[,，、]/).map(value => value.trim()).filter(Boolean);
  return {metric: $('conditionMetric').value, time: $('conditionTime').value.trim(),
    entity: values.length ? {type: $('conditionEntityType').value, value: values.length === 1 ? values[0] : values} : null,
    dimensions: Array.from($('conditionDimensions').selectedOptions, option => option.value), filters: phrases, plan};
}

function setupConditionEditor() {
  $('conditionMetric').onchange = () => fillConditionDimensions([]);
  $('conditionAddFilter').onclick = () => addConditionFilter();
  $('conditionReset').onclick = () => setConfirmedConditions(confirmedConditions);
  $('conditionRun').onclick = () => {
    try {
      const conditions = readConditionEditor();
      $('conditionEditor').open = false;
      send(conditions);
    } catch (error) { $('conditionError').textContent = error.message; $('conditionError').hidden = false; }
  };
}
