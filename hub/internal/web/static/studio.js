const $ = (id) => document.getElementById(id);
const api = '/api/v1/';
const states = {
  queued: '排队中',
  running: '生成中',
  completed: '已完成',
  cancelled: '已取消',
  failed: '失败',
  idle: '空闲',
  busy: '渲染中',
  offline: '离线',
};
const ratioLabels = { wide: '16:9', tall: '9:16', square: '1:1' };
const esc = (s) =>
  String(s ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
const gb = (n) => (n / 2 ** 30).toFixed(2);

let models = [],
  workers = [],
  currentJobs = [],
  page = 1,
  filter = '',
  count = 1,
  remoteUpload = '',
  file = null;
let stream,
  timer,
  refreshTimer,
  generation = 0,
  updatedAt = 0,
  base = location.origin;

function toast(msg) {
  const el = $('toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (el.hidden = true), 3200);
}

function positionGlider(container, glider, active, immediate = false) {
  if (!container || !glider || !active) return;
  if (immediate) glider.style.transition = 'none';
  glider.style.width = active.offsetWidth + 'px';
  glider.style.transform = 'translateX(' + active.offsetLeft + 'px)';
  if (immediate) {
    void glider.offsetWidth;
    glider.style.transition = '';
  }
}

function syncTabGlider(immediate = false) {
  const nav = $('tabs');
  positionGlider(nav, $('tabGlider'), nav?.querySelector('.selected'), immediate);
}

function syncBatchGlider(immediate = false) {
  const seg = $('count');
  positionGlider(seg, seg?.querySelector('.glider'), seg?.querySelector('.selected'), immediate);
}

function lock() {
  stream?.close();
  clearTimeout(refreshTimer);
  refreshTimer = null;
  generation++;
  $('jobs').replaceChildren();
  $('pool').replaceChildren();
  $('examples').close();
  $('login').showModal();
}

async function request(path, method = 'GET', body, headers = {}) {
  const options = { method, headers };
  if (body instanceof File) options.body = body;
  else if (body != null) {
    options.body = JSON.stringify(body);
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(api + path, options);
  if (res.status === 401) {
    lock();
    throw Error('请检查客户端密钥或重新登录');
  }
  if (res.status === 204) return;
  const data = await res.json();
  if (!res.ok) {
    const message = res.status === 429 ? '鉴权失败次数过多，请等待 60 秒后重试' : data.error;
    throw Object.assign(Error(message || '请求失败'), { status: res.status });
  }
  return data;
}

$('login').oncancel = (e) => e.preventDefault();
$('sign').onsubmit = async (e) => {
  e.preventDefault();
  try {
    await request('auth/session', 'POST', null, {
      Authorization: 'Bearer ' + $('token').value.trim(),
    });
    $('token').value = '';
    $('loginError').textContent = '';
    await init();
  } catch (e) {
    $('loginError').textContent = e.message;
  }
};

$('logout').onclick = async () => {
  try {
    await request('auth/session', 'DELETE');
    location.reload();
  } catch (e) {
    toast(e.message);
  }
};

async function init() {
  models = await request('models');
  $('model').replaceChildren(...models.map((m) => new Option(m.name + '  ·  ' + m.mode, m.id)));
  chooseModel();
  await refresh();
  $('login').close();
  requestAnimationFrame(() => {
    syncTabGlider(true);
    syncBatchGlider(true);
  });
  stream?.close();
  stream = new EventSource(api + 'events');
  let lastEvent = null;
  stream.onopen = () => {
    lastEvent = null;
  };
  stream.onmessage = (e) => {
    if (lastEvent === e.data) return;
    lastEvent = e.data;
    $('live').innerHTML = '<i></i>实时连接';
    $('live').className = 'live-pill online';
    schedule();
  };
  stream.onerror = () => {
    $('live').className = 'live-pill';
    $('live').innerHTML = '<i></i>正在重连';
    if (stream.readyState === EventSource.CLOSED) schedule();
  };
}

function schedule() {
  if (refreshTimer) return;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refresh().catch((e) => toast(e.message));
  }, 800);
}

async function refresh() {
  const ticket = ++generation;
  const [s, ws, jobs] = await Promise.all([
    request('summary'),
    request('workers'),
    request('jobs?page=' + page + '&page_size=12&status=' + filter),
  ]);
  if (generation !== ticket) return;
  if (!jobs.items.length && page > 1) {
    page--;
    return refresh();
  }
  workers = ws;
  updatedAt = Date.now();
  base = s.public_base_url || location.origin;
  renderPool(s);
  const labels = workers.map((w) => w.account_label);
  const selected = $('account').value;
  if (selected && !labels.includes(selected)) labels.push(selected);
  if (
    labels.join('\n') !==
    Array.from($('account').options)
      .slice(1)
      .map((o) => o.value)
      .join('\n')
  ) {
    $('account').replaceChildren(new Option('不限账号', ''), ...labels.map((k) => new Option(k, k)));
    $('account').value = selected;
  }
  $('usage').textContent = s.online_workers + ' 在线 · ' + s.estimated_cu_per_hour.toFixed(1) + ' CU/h';
  $('metrics').innerHTML = ['queued', 'running', 'completed']
    .map((k) => '<span><b>' + s[k] + '</b>' + states[k] + '</span>')
    .join('');
  currentJobs = jobs.items;
  renderJobs();
  $('pages').hidden = jobs.total <= 12;
  $('page').textContent = page + ' / ' + Math.ceil(jobs.total / 12);
  $('prev').disabled = page === 1;
  $('next').disabled = page * 12 >= jobs.total;
}

function renderPool(s) {
  const list = [...workers];
  for (let i = 1; list.length < 4; i++) {
    if (!workers.some((w) => w.account_label === 'acc' + i))
      list.push({ account_label: 'acc' + i, status: 'offline' });
  }
  $('pool').innerHTML =
    list
      .map((w, i) => {
        const off = w.status === 'offline';
        const gpu = off ? '等待 Colab 节点上线' : esc(w.gpu_name) + ' · ' + w.vram_gb + ' GiB';
        const detail = off
          ? '已出片 ' + (w.completed_jobs || 0)
          : (w.active_model ? '已热载 · ' + esc(w.active_model) : '已就绪') +
            ' · <span data-idle="' +
            i +
            '"></span>';
        return (
          '<div class="unit ' +
          w.status +
          '"><div class="line"><svg><use href="#cpu"/></svg><strong>' +
          esc(w.account_label) +
          '</strong><span class="spacer"></span><span class="state-chip"><i></i>' +
          states[w.status] +
          '</span></div><p>' +
          gpu +
          '</p><p class="meta-sub">' +
          detail +
          '</p></div>'
        );
      })
      .join('') +
    '<div class="unit"><div class="line"><svg><use href="#disk"/></svg><strong>东京暂存盘</strong><span class="spacer"></span><span class="state-chip mono">' +
    Math.round(s.storage_ratio * 100) +
    '%</span></div><p class="mono">' +
    gb(s.storage_bytes) +
    ' / ' +
    gb(s.max_storage_bytes) +
    ' GiB</p><progress max="1" value="' +
    s.storage_ratio +
    '"></progress></div>';
  countdown();
}

function countdown() {
  for (const item of document.querySelectorAll('[data-idle]')) {
    const w = workers[+item.dataset.idle];
    if (!w) continue;
    const left = Math.max(
      0,
      w.idle_timeout_sec - w.idle_seconds - Math.floor((Date.now() - updatedAt) / 1000),
    );
    item.textContent =
      w.status === 'busy'
        ? '渲染中'
        : !w.idle_timeout_sec
          ? '常驻'
          : Math.floor(left / 60) + ':' + String(left % 60).padStart(2, '0') + ' 后释放';
  }
}
setInterval(countdown, 1000);

const preset = () => models.find((m) => m.id === $('model').value);

function resolution() {
  const ratio = $('ratio').value;
  const reticle = $('ratioBadge')?.querySelector('.reticle');
  if (reticle) reticle.dataset.ratio = ratio;
  if ($('ratioText')) $('ratioText').textContent = ratioLabels[ratio] || '16:9';
  const pairs =
    ratio === 'square'
      ? [
          [512, 512],
          [640, 640],
          [960, 960],
        ]
      : [
          [640, 352],
          [832, 480],
          [1280, 704],
        ];
  $('size').replaceChildren(
    ...pairs.map((p) => {
      if (ratio === 'tall') p.reverse();
      return new Option(p.join(' × '), p.join('x'));
    }),
  );
  $('size').selectedIndex = 1;
}

function chooseModel() {
  const m = preset(),
    custom = m.mode === 'JSON',
    h3 = m.id.startsWith('minimax');
  $('standard').hidden = $('parameters').hidden = custom;
  $('ratioBadge').hidden = custom;
  for (const e of ['prompt', 'duration', 'fps']) $(e).disabled = custom;
  $('workflow').required = custom;
  $('custom').hidden = !custom;
  $('neg').hidden = h3;
  $('upload').hidden = m.mode === 'T2V';
  $('frameLabel').textContent = m.mode === 'I2V' ? '首帧图片 · 必填' : '首帧图片 · 可选';
  $('fps').value = m.fps || 16;
  $('fps').disabled = custom || h3;
  $('turbo').checked = !!m.turbo_steps;
  $('turbo').disabled = !m.turbo_steps;
  $('spec').innerHTML =
    '<span class="tag warm">' +
    m.mode +
    '</span><span class="tag">' +
    esc(m.recommended_gpu) +
    '</span>' +
    (m.min_vram_gb ? '<span class="tag mono">' + m.min_vram_gb + ' GiB+</span>' : '') +
    '<small>' +
    esc(m.features) +
    '</small>';
  steps();
}

function steps() {
  const m = preset();
  $('steps').textContent =
    ($('turbo').checked ? m.turbo_steps : 20) +
    ' 步 · ' +
    ($('turbo').checked ? (m.turbo_steps === 4 ? 'LightX2V' : 'Turbo LoRA') : '标准质量');
}

$('ratio').onchange = resolution;
$('model').onchange = chooseModel;
$('turbo').onchange = steps;

function setFile(f, id = '') {
  if (f && (f.size > 20 * 2 ** 20 || !['image/png', 'image/jpeg', 'image/webp'].includes(f.type)))
    return toast('请使用 20 MiB 以内的 PNG、JPEG 或 WebP');
  if ($('preview').src) URL.revokeObjectURL($('preview').src);
  file = f;
  remoteUpload = id;
  $('file').value = '';
  $('preview').hidden = !f;
  if (f) $('preview').src = URL.createObjectURL(f);
  $('fileName').textContent = f
    ? f.name
    : id
      ? '复用服务器首帧 ' + id.slice(0, 8) + ' · 原任务删除后可能需要重新选图'
      : '拖入或选择图片 · 最大 20 MiB';
}

$('clear').onclick = () => setFile(null);
$('file').onchange = (e) => setFile(e.target.files[0]);
$('drop').ondragover = (e) => {
  e.preventDefault();
  $('drop').classList.add('drag');
};
$('drop').ondragleave = () => $('drop').classList.remove('drag');
$('drop').ondrop = (e) => {
  e.preventDefault();
  $('drop').classList.remove('drag');
  setFile(e.dataTransfer.files[0]);
};

function batch(n, immediate = false) {
  count = n;
  const seg = $('count');
  if (!seg.querySelector('button')) {
    seg.innerHTML =
      '<span class="glider" aria-hidden="true"></span>' +
      [1, 2, 3, 4]
        .map((i) => '<button type="button" data-count="' + i + '">' + i + '×</button>')
        .join('');
  }
  for (const b of seg.querySelectorAll('button'))
    b.classList.toggle('selected', +b.dataset.count === n);
  syncBatchGlider(immediate);
}

$('count').onclick = (e) => {
  if (e.target.dataset.count) batch(+e.target.dataset.count);
};

function reuse(j) {
  $('model').value = j.model;
  chooseModel();
  $('prompt').value = j.prompt;
  $('negative').value = j.negative_prompt;
  $('neg').open = !!j.negative_prompt;
  $('workflow').value = j.workflow ? JSON.stringify(j.workflow, null, 2) : '';
  $('ratio').value = j.width === j.height ? 'square' : j.width > j.height ? 'wide' : 'tall';
  resolution();
  const size = j.width + 'x' + j.height;
  if (!Array.from($('size').options).some((o) => o.value === size))
    $('size').add(new Option(size, size));
  $('size').value = size;
  $('duration').value = j.duration || 5;
  $('fps').value = j.fps || 16;
  $('turbo').checked = j.turbo;
  $('gpu').value = j.required_gpu_tier || '';
  if (
    j.preferred_worker &&
    !Array.from($('account').options).some((o) => o.value === j.preferred_worker)
  )
    $('account').add(new Option(j.preferred_worker, j.preferred_worker));
  $('account').value = j.preferred_worker || '';
  setFile(null, j.upload_id || '');
  steps();
  $('create').scrollIntoView({ block: 'nearest' });
  toast('已复用参数，提交将生成新种子');
}

$('create').onsubmit = async (e) => {
  e.preventDefault();
  if ($('submit').disabled) return;
  $('submit').disabled = true;
  $('error').textContent = '';
  try {
    const m = preset(),
      body = { model: m.id, preferred_worker: $('account').value, required_gpu_tier: $('gpu').value };
    if (m.mode === 'JSON') body.workflow = JSON.parse($('workflow').value);
    else {
      const [width, height] = $('size').value.split('x').map(Number);
      Object.assign(body, {
        width,
        height,
        prompt: $('prompt').value.trim(),
        negative_prompt: $('neg').hidden ? '' : $('negative').value,
        duration: +$('duration').value,
        fps: +$('fps').value,
        turbo: $('turbo').checked,
      });
      if (!body.prompt) throw Error('请填写画面描述');
    }
    if (m.mode !== 'T2V') {
      const uploaded = file ? (await request('uploads', 'POST', file)).upload_id : remoteUpload;
      if (!uploaded && m.mode === 'I2V') throw Error('请选择首帧图片');
      if (uploaded) body.upload_id = uploaded;
    }
    if (count > 1) body.count = count;
    try {
      await request(count > 1 ? 'jobs/batch' : 'jobs', 'POST', body);
    } catch (err) {
      if (err.status === 404 && body.upload_id) {
        if (remoteUpload === body.upload_id) setFile(null);
        throw Error('服务器上的首帧已失效，请重新选择首帧图片后提交');
      }
      throw err;
    }
    toast('已加入队列 · ' + count + ' 个镜头');
    selectFilter('');
  } catch (e) {
    $('error').textContent = e.message;
  } finally {
    $('submit').disabled = false;
  }
};

$('create').onkeydown = (e) => {
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) $('create').requestSubmit();
};

function renderJobs() {
  const parent = $('jobs');
  const keep = new Set();
  for (const [i, j] of currentJobs.entries()) {
    const path = api + 'jobs/' + j.job_id;
    let card = $('j' + j.job_id);
    if (!card) {
      card = document.createElement('article');
      card.id = 'j' + j.job_id;
      card.dataset.id = j.job_id;
      card.innerHTML = '<div class="info"></div>';
    }
    keep.add(card);
    if (parent.children[i] !== card) parent.insertBefore(card, parent.children[i] || null);
    const video = card.querySelector('video');
    const playable = j.status === 'completed' && !j.artifact_evicted;
    if (!playable) video?.remove();
    if (playable && !video) {
      const v = document.createElement('video');
      v.controls = true;
      v.preload = 'metadata';
      v.playsInline = true;
      v.src = path + '/video';
      card.prepend(v);
    }
    const info = card.querySelector('.info');
    const btn = (op, label) => '<button type="button" data-op="' + op + '">' + label + '</button>';
    const running = j.status === 'running',
      pending = running || j.status === 'queued';
    const time = new Date(j.created_at).toLocaleTimeString('zh-CN', { hour12: false });
    const html =
      '<div class="line"><span class="tag ' +
      j.status +
      (running ? ' busy' : '') +
      '">' +
      (running ? '<i></i>' : '') +
      states[j.status] +
      '</span><small class="mono">' +
      time +
      '</small><span class="spacer"></span><small class="mono">' +
      esc(j.account_label || j.preferred_worker || '自动分配') +
      '</small></div>' +
      '<p class="prompt">' +
      esc(j.prompt || '自定义 ComfyUI 工作流') +
      '</p><p class="spec-line mono">' +
      esc(j.model) +
      (j.width ? ' · ' + j.width + '×' + j.height + ' · ' + j.duration + 's' : '') +
      '</p>' +
      (running
        ? '<progress max="100" value="' +
          j.progress +
          '"></progress><p class="stage-line mono">' +
          Math.round(j.progress) +
          '% · ' +
          esc(j.stage) +
          '</p>'
        : '') +
      (j.error ? '<p class="warning">' + esc(j.error) + '</p>' : '') +
      (j.artifact_evicted ? '<p class="evicted">暂存盘已按 10 GiB 配额自动回收视频</p>' : '') +
      '<div class="actions line">' +
      (playable ? '<a href="' + path + '/video?download=1">下载 MP4</a>' : '') +
      btn('reuse', '复用参数') +
      (pending ? btn('cancel', '取消') : j.status !== 'completed' ? btn('retry', '重试') : '') +
      (!running ? '<span class="spacer"></span>' + btn('delete', '删除') : '') +
      '</div>';
    if (info.dataset.stamp !== html) {
      info.innerHTML = html;
      info.dataset.stamp = html;
    }
  }
  for (const card of Array.from(parent.children)) if (!keep.has(card)) card.remove();
  $('empty').hidden = currentJobs.length > 0;
  $('empty').querySelector('h3').textContent = filter ? '该筛选下暂无镜头' : '暂无镜头任务';
}

$('jobs').onclick = async (e) => {
  const op = e.target.dataset.op;
  if (!op) return;
  const id = e.target.closest('article').dataset.id;
  if (op === 'reuse') return reuse(currentJobs.find((j) => j.job_id === id));
  if (op === 'delete' && !confirm('删除任务及其暂存视频？此操作无法撤销。')) return;
  try {
    await request('jobs/' + id + (op === 'delete' ? '' : '/' + op), op === 'delete' ? 'DELETE' : 'POST');
    await refresh();
  } catch (e) {
    toast(e.message);
  }
};

function selectFilter(f) {
  filter = f;
  page = 1;
  for (const b of $('tabs').querySelectorAll('button'))
    b.classList.toggle('selected', b.dataset.filter === f);
  syncTabGlider();
  refresh().catch((e) => toast(e.message));
}

$('tabs').onclick = (e) => {
  const btn = e.target.closest('button');
  if (btn && btn.dataset.filter !== undefined) selectFilter(btn.dataset.filter);
};

$('prev').onclick = () => {
  page--;
  schedule();
};

$('next').onclick = () => {
  page++;
  schedule();
};

$('api').onclick = () => {
  const endpoint = new URL(api, base).href;
  const samples = {
    curl: `# Bash + jq. 可选：export FRAME=frame.jpg
(
set -euo pipefail
base='${endpoint.slice(0, -1)}'
FRAME="\${FRAME:-}"
call() {
  curl -fsS --connect-timeout 10 --max-time 600 -H @- "$@" <<< "Authorization: Bearer $CLIENT_API_TOKEN"
}
body='{"model":"wan22-14b-t2v","prompt":"A sailboat crossing a quiet bay","turbo":true}'
if [[ -n "$FRAME" ]]; then
  upload=$(call -F "file=@$FRAME" "$base/uploads" | jq -er '.upload_id')
  body=$(jq -c --arg id "$upload" '.model="wan22-14b-i2v" | .upload_id=$id' <<< "$body")
fi
# 1. 提交
id=$(call -H 'Content-Type: application/json' -d "$body" "$base/jobs" | jq -er '.job_id')
job="$base/jobs/$id"
echo "$id"
# 2. 等待完成
while true; do
  info=$(call "$job")
  jq '{status,progress,stage}' <<< "$info"
  case $(jq -er '.status' <<< "$info") in
    queued|running) sleep 5 ;;
    completed) break ;;
    *) echo "$info" >&2; exit 1 ;;
  esac
done
# 3. 下载
call "$job/video?download=1" -o "$id.mp4"
)`,
    Python: `# pip install requests
import os, time, requests

base = "${endpoint}"
session = requests.Session()
session.headers["Authorization"] = "Bearer " + os.environ["CLIENT_API_TOKEN"]

def call(method, path, **kwargs):
    response = session.request(method, base + path, timeout=90, **kwargs)
    response.raise_for_status()
    return response

body = {"model": "wan22-14b-t2v", "prompt": "A sailboat crossing a quiet bay", "turbo": True}
if os.getenv("FRAME"):
    with open(os.environ["FRAME"], "rb") as image:
        upload = call("POST", "uploads", files={"file": image}).json()
    body.update(model="wan22-14b-i2v", upload_id=upload["upload_id"])

# 1. 提交
job_id = call("POST", "jobs", json=body).json()["job_id"]
path = "jobs/" + job_id
print(job_id)
# 2. 等待完成
while True:
    job = call("GET", path).json()
    print(job["status"], job["progress"], job["stage"])
    if job["status"] == "completed":
        break
    if job["status"] not in ("queued", "running"):
        raise RuntimeError(job.get("error") or job["status"])
    time.sleep(5)
# 3. 下载
with call("GET", path + "/video?download=1", stream=True) as video:
    with open(job_id + ".mp4", "wb") as out:
        for chunk in video.iter_content(1 << 20):
            out.write(chunk)`,
  };
  $('snippets').innerHTML = Object.entries(samples)
    .map(
      ([k, s]) =>
        '<div class="line snippet-head"><span>' +
        k +
        '</span><span class="spacer"></span><button type="button" data-copy="' +
        k +
        '">复制代码</button></div><pre>' +
        esc(s) +
        '</pre>',
    )
    .join('');
  $('snippets').onclick = async (e) => {
    const btn = e.target.closest('[data-copy]');
    if (!btn) return;
    const key = btn.dataset.copy;
    try {
      await navigator.clipboard.writeText(samples[key]);
      btn.textContent = '已复制';
      toast('已复制 ' + key + ' 示例');
      setTimeout(() => (btn.textContent = '复制代码'), 1800);
    } catch {
      btn.textContent = '请手动复制';
    }
  };
  $('examples').showModal();
};

$('close').onclick = () => $('examples').close();
window.addEventListener('resize', () => {
  syncTabGlider(true);
  syncBatchGlider(true);
});

resolution();
batch(1, true);
syncTabGlider(true);
init().catch((e) => {
  lock();
  if (!e.message.includes('登录')) $('loginError').textContent = e.message;
});
