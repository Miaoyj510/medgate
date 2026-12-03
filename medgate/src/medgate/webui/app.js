/** MedGate 演示工作台 · 应用外壳（身份、路由、通用组件）。 */
import { api, setIdentity, loadIdentity, getIdentity, ApiError } from './api.js';
import { icon } from './icons.js';
import { renderWorkbench } from './views/workbench.js';
import { renderLedger } from './views/ledger.js';
import { renderEvaluation } from './views/evaluation.js';

/* ---------------------------------------------------------------- 演示账户
 * 令牌是**演示凭据**（示例数据，非真实凭据），来自
 * medgate/seed/api_credentials_sample.csv。真实部署由
 * `medgate register-credential` 逐个签发并轮换。
 * 注意：这组令牌是公开的，因此演示环境只能用于展示，**不得用于真实签核**。
 */
export const DEMO_ACCOUNTS = [
  { actor: '李医保', role: '医保办审核员', token: 'demo-token-li-yibao-01', note: '费用侧' },
  { actor: '张药师', role: '临床药师', token: 'demo-token-zhang-yaoshi', note: '用药侧' },
  { actor: '王维护', role: '规则维护岗', token: 'demo-token-wang-weihu', note: '规则台账' },
  { actor: '赵医保', role: '医保办审核员', token: 'demo-token-zhao-yibao', note: '复议回避' },
  { actor: '孙药师', role: '临床药师', token: 'demo-token-sun-yaoshi', note: '复议回避' },
];

/* ------------------------------------------------------------ HTML 安全 */
const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/** 转义所有来自后端的数据 —— 病例里含患者原文，绝不直接拼进 innerHTML。 */
export function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ESCAPES[c]);
}

export function el(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html.trim();
  return tpl.content.firstElementChild;
}

/** 多根元素：返回 DocumentFragment。
 *
 *  `el()` 只保留**第一个**根节点 —— 传并列的多个根节点时，其余的会被
 *  **静默丢掉**，表现为弹窗里少一个字段。此前「申诉」弹窗的「期望处置」
 *  就是这样消失的：提交时 `querySelector('#appeal-action')` 抛空指针，
 *  整个申诉动作在界面上毫无反应。
 *
 *  用法：多根结构一律用 elAll，并在**append 之前**把要读的元素引用抓出来
 *  （append 后 fragment 被清空，再 query 就找不到了）。
 */
export function elAll(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html.trim();
  return tpl.content;
}

/* ---------------------------------------------------------------- 状态 */
export const state = {
  view: 'workbench',
  cases: [],
  caseFilter: '',
  caseStatus: '',
  selectedId: null,
  detail: null,
  ledger: null,
  evaluation: null,
  busy: false,
};

/* ------------------------------------------------------------ Toast */
export function toast(message, kind = 'info') {
  const stack = document.getElementById('toast-stack');
  const node = el(`<div class="toast ${kind === 'error' ? 'is-error' : kind === 'ok' ? 'is-ok' : ''}">
    ${icon(kind === 'error' ? 'alertTriangle' : kind === 'ok' ? 'checkCircle' : 'info', 'icon icon-sm')}
    <span>${esc(message)}</span>
  </div>`);
  stack.appendChild(node);
  setTimeout(() => node.remove(), kind === 'error' ? 6000 : 3200);
}

/* ------------------------------------------------------------ Modal */
export function openModal({ title, body, actions = [] }) {
  const modal = document.getElementById('modal');
  document.getElementById('modal-title').textContent = title;
  const bodyNode = document.getElementById('modal-body');
  bodyNode.innerHTML = '';
  if (typeof body === 'string') bodyNode.innerHTML = body;
  else if (body) bodyNode.appendChild(body);

  const foot = document.getElementById('modal-foot');
  foot.innerHTML = '';
  actions.forEach((action) => {
    const btn = el(`<button type="button" class="btn ${esc(action.variant || '')}">${esc(action.label)}</button>`);
    btn.addEventListener('click', async () => {
      const keep = await action.onClick?.();
      if (!keep) modal.close();
    });
    foot.appendChild(btn);
  });
  modal.showModal();
  return modal;
}

/* ------------------------------------------------------------ 身份 */
function renderIdentity() {
  const me = getIdentity();
  document.getElementById('identity-name').textContent = me.actor || '未选择身份';
  document.getElementById('identity-role').textContent = me.role || '（点击切换）';
  const avatar = document.getElementById('identity-avatar');
  avatar.textContent = (me.actor || '?').slice(0, 1);
  avatar.style.background = me.actor ? 'var(--color-primary)' : 'var(--st-neutral)';

  const menu = document.getElementById('identity-menu');
  menu.innerHTML = '';
  DEMO_ACCOUNTS.forEach((acc) => {
    const item = el(`<button type="button" class="identity-option" role="option">
      <span class="avatar">${esc(acc.actor.slice(0, 1))}</span>
      <span>
        <span class="opt-name">${esc(acc.actor)}</span>
        <span class="opt-role">${esc(acc.role)}</span>
      </span>
      <span class="opt-note">${esc(acc.note)}</span>
    </button>`);
    item.addEventListener('click', () => {
      setIdentity(acc);
      document.getElementById('identity-btn').setAttribute('aria-expanded', 'false');
      menu.hidden = true;
      renderIdentity();
      toast(`已切换为 ${esc(acc.actor)}（${esc(acc.role)}）`, 'ok');
      refresh();
    });
    menu.appendChild(item);
  });
}

/* ------------------------------------------------------------ 路由 */
const VIEWS = {
  workbench: renderWorkbench,
  ledger: renderLedger,
  evaluation: renderEvaluation,
};

function currentRoute() {
  const hash = (location.hash || '#/workbench').replace('#/', '');
  return VIEWS[hash] ? hash : 'workbench';
}

async function route() {
  state.view = currentRoute();
  document.querySelectorAll('.rail-item[data-view]').forEach((node) => {
    node.classList.toggle('is-active', node.dataset.view === state.view);
  });
  const main = document.getElementById('main');
  main.innerHTML = '<div class="page"><div class="empty">载入中…</div></div>';
  try {
    await VIEWS[state.view](main);
  } catch (err) {
    main.innerHTML = `<div class="page"><div class="empty">${icon('alertTriangle')}<div>${esc(err.message)}</div></div></div>`;
  }
}

/** 重新载入当前视图的数据（签核 / 申诉后调用）。 */
export async function refresh() {
  await route();
}

/* ------------------------------------------------------------ 引擎状态 */
async function probeEngine() {
  const dot = document.getElementById('engine-dot');
  const label = document.getElementById('engine-label');
  try {
    await api.ready();
    dot.className = 'dot dot-ok';
    label.textContent = '引擎就绪';
  } catch (err) {
    dot.className = 'dot dot-error';
    label.textContent = err instanceof ApiError && err.status === 503 ? '结构未就绪' : '服务不可用';
  }
}

/* ------------------------------------------------------------ 启动 */
function init() {
  const saved = loadIdentity();
  if (!saved.actor && DEMO_ACCOUNTS.length) {
    setIdentity(DEMO_ACCOUNTS[0]);
  }
  renderIdentity();

  const btn = document.getElementById('identity-btn');
  const menu = document.getElementById('identity-menu');
  btn.addEventListener('click', () => {
    const open = menu.hidden;
    menu.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
  });
  document.addEventListener('click', (ev) => {
    if (!document.getElementById('identity-switch').contains(ev.target)) {
      menu.hidden = true;
      btn.setAttribute('aria-expanded', 'false');
    }
  });

  document.getElementById('btn-about').addEventListener('click', () => {
    openModal({
      title: '这个演示展示了什么',
      body: `
        <p>本工作台是 MedGate 双闸门前置核查的<strong>可运行演示</strong>：一次受理会同时跑费用侧（核「钱」）与用药侧（核「药」）两道闸门，
        产出带四要素的线索，由双岗签核、申诉回环，全程留痕可回放。</p>
        <ul>
          <li><strong>线索四要素</strong>：规则编号 / 依据原文 / 出处 / 版本三元组，缺一即丢弃并计数（HB-4）。</li>
          <li><strong>覆盖率三栏</strong>：已核完且无线索 / 已核完但有线索 / 未判定 —— 未判定不等于「没问题」。</li>
          <li><strong>双岗互斥</strong>：费用侧由医保办签、用药侧由药师签，同一人不得签两岗；升级不放行。</li>
          <li><strong>身份凭据</strong>：凭据 → 账户 → 资格表 → 角色，服务端解析，不接受自报。</li>
        </ul>
        <p class="helper">本演示<strong>未</strong>展示：真实医保目录与说明书数据、院内统一认证、HIS/EMR 对接、并发容量实测、合规备案动作。
        仓库内全部数据为脱敏或合成示例。结论权始终在医保办与药师，系统只出线索与依据。</p>`,
      actions: [{ label: '知道了', variant: 'btn-primary' }],
    });
  });

  window.addEventListener('hashchange', route);
  route();
  probeEngine();
  setInterval(probeEngine, 30000);
}

document.addEventListener('DOMContentLoaded', init);
