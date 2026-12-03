/** P3 · 评测与影子：离线评测阈值、三项零容忍指标、影子命中分布。 */
import { api, ApiError } from '../api.js';
import { icon } from '../icons.js';
import { esc, el, state, toast, refresh } from '../app.js';

function rateText(value) {
  if (value === null || value === undefined) return '—';
  return `${esc((Number(value) * 100).toFixed(1))}%`;
}

function thresholdRow(check) {
  const waived = check.waived;
  const value = check.actual;
  let cls = 'is-ok';
  if (waived) cls = 'is-warn';
  else if (typeof value === 'number') {
    const pct = value * 100;
    const target = parseFloat(String(check.target || '').replace(/[^\d.]/g, '')) || 0;
    cls = pct >= target ? 'is-ok' : 'is-error';
  }
  const width = typeof value === 'number' ? Math.min(100, Math.round(value * 100)) : 0;
  return `<div class="threshold-row">
    <span class="t-name">${esc(check.name)}</span>
    <span class="t-target">${esc(check.target || '')}</span>
    <span class="bar ${esc(cls)}"><span style="width:${esc(width)}%"></span></span>
    <span class="t-actual">${waived ? '未覆盖' : rateText(value)}</span>
  </div>`;
}

export async function renderEvaluation(main) {
  let report = null;
  let shadow = null;
  try {
    report = await api.offlineEvaluation();
  } catch (err) {
    toast(`离线评测失败：${esc(err.message)}`, 'error');
  }
  try {
    shadow = await api.shadowSummary();
  } catch (err) {
    toast(`影子汇总失败：${esc(err.message)}`, 'error');
  }
  state.evaluation = { report, shadow };

  const checks = report?.threshold_checks || [];
  const hard = report?.hard_failures || [];
  const caseLevel = report?.case_level || {};
  const clueLevel = report?.clue_level || {};
  const hardMetrics = report?.hard_metrics || {};
  const passed = report?.passed;

  main.innerHTML = `<div class="page">
    <div class="page-head">
      <div>
        <h1>评测与影子</h1>
        <p class="page-sub">离线评测对四层对照样本跑判定层，逐条比对金标；漏报 / 误报 / 阻断判错 / 未判定判错 / 执行失败 / 空集一律判整批不通过。</p>
      </div>
      <button type="button" class="btn" id="btn-rerun">${icon('refresh', 'icon icon-sm')}重跑离线评测</button>
    </div>

    ${report ? `<div class="metric-grid">
      <div class="stat"><div class="stat-label">批次结论</div>
        <div class="stat-value ${passed ? 'is-ok' : 'is-error'}">${esc(report.verdict || '—')}</div>
        <div class="stat-note">${hard.length ? `${esc(hard.length)} 项硬失败` : '无硬失败'}</div></div>
      <div class="stat"><div class="stat-label">样本数</div><div class="stat-value">${esc(report.sample_count ?? '—')}</div>
        <div class="stat-note">四层对照</div></div>
      <div class="stat"><div class="stat-label">漏报</div><div class="stat-value ${clueLevel.missed_samples ? 'is-error' : 'is-ok'}">${esc(clueLevel.missed_samples ?? 0)}</div>
        <div class="stat-note">应报未报</div></div>
      <div class="stat"><div class="stat-label">误报</div><div class="stat-value ${clueLevel.false_positive_samples ? 'is-error' : 'is-ok'}">${esc(clueLevel.false_positive_samples ?? 0)}</div>
        <div class="stat-note">不该报却报</div></div>
    </div>` : ''}

    ${hard.length ? `<div class="card">
      <div class="panel-head"><h2>硬失败项</h2><span class="sub">任一出现即整批不通过（PRD 12.6.3）</span></div>
      <div class="clue-list">
        ${hard.map((h) => `<div class="conflict"><b>${esc(h)}</b></div>`).join('')}
      </div>
    </div>` : ''}

    ${report ? `<div class="card">
      <div class="panel-head"><h2>阈值型硬指标</h2><span class="sub">分母 = 金标期望数；豁免项按未覆盖计入失败</span></div>
      <div class="threshold-list">${checks.map(thresholdRow).join('')}</div>
    </div>` : ''}

    ${report ? `<div class="card">
      <div class="panel-head"><h2>三项零容忍指标</h2><span class="sub">幻觉 / 越权召回 / 版本错用，均须为 0</span></div>
      <div class="coverage-row">
        <div class="cov"><div class="cov-label">幻觉（无出处）</div>
          <div class="cov-value">${esc(hardMetrics.hallucination ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">越权召回（跨闸门）</div>
          <div class="cov-value">${esc(hardMetrics.cross_gate_recall ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">版本错用</div>
          <div class="cov-value">${esc(hardMetrics.version_misuse ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">依据完备率</div>
          <div class="cov-value">${rateText(clueLevel.evidence_locatable_rate)}</div></div>
      </div>
    </div>` : ''}

    ${shadow ? `<div class="card">
      <div class="panel-head"><h2>影子运行汇总</h2><span class="sub">只记录命中，不干预判定；区分「规则命中」与「人工发现」</span></div>
      <div class="coverage-row">
        <div class="cov"><div class="cov-label">影子命中</div><div class="cov-value">${esc(shadow.shadow_hit_count ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">规则命中</div><div class="cov-value">${esc(shadow.rule_origin_count ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">人工发现</div><div class="cov-value">${esc(shadow.human_origin_count ?? 0)}</div></div>
        <div class="cov"><div class="cov-label">命中规则数</div><div class="cov-value">${esc(Object.keys(shadow.hit_distribution || {}).length)}</div></div>
      </div>
    </div>` : ''}
  </div>`;

  document.getElementById('btn-rerun').addEventListener('click', () => refresh());
}
