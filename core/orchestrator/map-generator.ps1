<#
.SYNOPSIS
    Generates an interactive vis-network file/folder map (DOSYA_HARITASI.html) driven by config.yaml + workspace.json.
#>
param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

. (Join-Path $PSScriptRoot "config-loader.ps1")
$Cfg = Get-AkeConfig -ConfigPath $ConfigPath
$Ws  = $Cfg.Workspace

$RootPath = $Cfg.WorkspaceRoot
if (-not (Test-Path -LiteralPath $RootPath)) {
    throw "Workspace root directory does not exist: $RootPath"
}

$OutHtml = Join-Path $RootPath "DOSYA_HARITASI.html"
$WorkspaceName = if ($Ws.workspace_name) { [string]$Ws.workspace_name } else { (Split-Path -Path $RootPath -Leaf) }
$PageTitle = if ($Cfg.Dashboard.Title) { "$WorkspaceName — $($Cfg.Dashboard.Title)" } else { "$WorkspaceName — Dinamik Dosya Haritasi" }

$Palette = @(
    "#4E79A7", "#F28E2B", "#E15759", "#76B7B2", "#59A14F",
    "#EDC948", "#B07AA1", "#FF9DA7", "#9C755F", "#BAB0AC"
)

# Build case-insensitive lookup tables from workspace.json (safe against case collisions)
$Descriptions = New-Object 'System.Collections.Generic.Dictionary[string,string]' ([System.StringComparer]::OrdinalIgnoreCase)
if ($Ws.descriptions) {
    $Ws.descriptions.PSObject.Properties | ForEach-Object {
        $Descriptions[$_.Name] = [string]$_.Value
    }
}

$CommunityMap = New-Object 'System.Collections.Generic.Dictionary[string,int]' ([System.StringComparer]::OrdinalIgnoreCase)
if ($Ws.community_map) {
    $Ws.community_map.PSObject.Properties | ForEach-Object {
        $CommunityMap[$_.Name] = [int]$_.Value
    }
}

$GroupNamesObj = [ordered]@{ "0" = "Root & General" }
if ($Ws.group_names) {
    $Ws.group_names.PSObject.Properties | ForEach-Object {
        $GroupNamesObj[[string]$_.Name] = [string]$_.Value
    }
} elseif ($Ws.courses) {
    $idx = 1
    foreach ($c in $Ws.courses) {
        if ($CommunityMap.ContainsKey($c)) {
            $GroupNamesObj[[string]$CommunityMap[$c]] = [string]$c
        } else {
            $GroupNamesObj[[string]$idx] = [string]$c
        }
        $idx++
    }
}
$jsonGroupNames = $GroupNamesObj | ConvertTo-Json -Compress

$SkipNames = @(".git", "__pycache__", "node_modules", ".agents", ".netlify", "wiki", ".tmp.driveupload", "md-cache", "Sinav_Paketleri")
if ($Ws.skip_names -and ($Ws.skip_names.Count -gt 0)) {
    $SkipNames = @($Ws.skip_names)
}
$ShallowDirs = @("graphify-out", "_Eski_Versiyonlar", "qa_pngs", "extracted")

function Format-Size([long]$bytes) {
    if ($bytes -ge 1MB) { return ("{0:N1} MB" -f ($bytes / 1MB)) }
    if ($bytes -ge 1KB) { return ("{0:N1} KB" -f ($bytes / 1KB)) }
    return "$bytes B"
}

$script:NextId = 0
function Build-TreeNode {
    param([string]$Path, [int]$Depth = 0, [int]$MaxDepth = 4, [int]$Cid = 0)

    $item = Get-Item -LiteralPath $Path -Force
    $name = $item.Name
    if ($Depth -eq 0) {
        $name = $WorkspaceName
        if ($CommunityMap.ContainsKey($name)) { $Cid = $CommunityMap[$name] }
    } elseif ($Depth -eq 1 -and $CommunityMap.ContainsKey($name)) {
        $Cid = $CommunityMap[$name]
    }

    $id = "n_" + ($script:NextId++)
    $uri = "file:///" + ($Path -replace "\\", "/")
    $desc = if ($Descriptions.ContainsKey($name)) { $Descriptions[$name] } else { "" }

    if (-not $item.PSIsContainer) {
        return [ordered]@{
            id    = $id
            name  = $name
            isDir = $false
            cid   = $Cid
            ext   = $item.Extension.ToLower()
            size  = Format-Size $item.Length
            date  = $item.LastWriteTime.ToString("dd.MM.yyyy HH:mm")
            path  = $Path
            uri   = $uri
            desc  = $desc
        }
    }

    $gUri = ""
    $gCandidate = Join-Path $Path "graphify-out\graph.html"
    if ($Depth -ge 1 -and (Test-Path -LiteralPath $gCandidate)) {
        $gUri = "file:///" + ($gCandidate -replace "\\", "/")
    }

    $children = @()
    $nextMax = $MaxDepth
    if (($ShallowDirs -contains $item.Name) -and ($Depth -ge 1)) {
        $nextMax = $Depth + 1
    }

    if ($Depth -lt $nextMax) {
        $subItems = Get-ChildItem -LiteralPath $Path -Force -ErrorAction SilentlyContinue |
            Where-Object {
                ($SkipNames -notcontains $_.Name) -and
                ($_.Name -ne "DOSYA_HARITASI.html") -and
                ($_.Name -notmatch '\.(aux|log|out|gz|synctex)$')
            } |
            Sort-Object @{Expression={$_.PSIsContainer}; Descending=$true}, Name

        foreach ($sub in $subItems) {
            $children += Build-TreeNode -Path $sub.FullName -Depth ($Depth + 1) -MaxDepth $nextMax -Cid $Cid
        }
    }

    return [ordered]@{
        id       = $id
        name     = $name
        isDir    = $true
        cid      = $Cid
        path     = $Path
        uri      = $uri
        desc     = $desc
        graphUri = $gUri
        children = $children
    }
}

$tree = Build-TreeNode -Path $RootPath -Depth 0 -MaxDepth 4 -Cid 0
$jsonTree = $tree | ConvertTo-Json -Depth 18 -Compress
$updatedAt = Get-Date -Format "yyyy-MM-dd HH:mm"
$rootPrefixJson = ($RootPath.TrimEnd('\') + '\') | ConvertTo-Json -Compress
$safeTitleHtml = [System.Net.WebUtility]::HtmlEncode($PageTitle)

$htmlTemplate = @'
<!DOCTYPE html>
<html lang="tr" data-theme="light">
<head>
<meta charset="UTF-8">
<title>__PAGE_TITLE__</title>
<script src="https://unpkg.com/vis-network@9.1.6/standalone/umd/vis-network.min.js"
        integrity="sha384-Ux6phic9PEHJ38YtrijhkzyJ8yQlH8i/+buBR8s3mAZOJrP1gwyvAcIYl3GWtpX1"
        crossorigin="anonymous"></script>
<style>
  :root {
    --bg: #0f0f1a; --panel: #1a1a2e; --border: #2a2a4e; --input-border: #3a3a5e;
    --text: #e0e0e0; --text-2: #aaa; --text-3: #ccc; --muted: #555; --count: #666;
    --neighbor-border: #333; --crumb-bg: rgba(26,26,46,0.92);
  }
  [data-theme="light"] {
    --bg: #ffffff; --panel: #f8f9fa; --border: #d9dee5; --input-border: #c3cad4;
    --text: #222222; --text-2: #666666; --text-3: #333333; --muted: #888888; --count: #777777;
    --neighbor-border: #ccc; --crumb-bg: rgba(248,249,250,0.94);
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; display: flex; height: 100vh; overflow: hidden; }
  #stage { flex: 1; position: relative; height: 100vh; min-width: 0; min-height: 0; }
  #graph { width: 100%; height: 100%; }
  #breadcrumb-bar {
    position: absolute; top: 12px; left: 12px; z-index: 10;
    background: var(--crumb-bg); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
    box-shadow: 0 2px 8px rgba(0,0,0,0.08); font-size: 12.5px; max-width: calc(100% - 24px);
  }
  .crumb { color: #4E79A7; cursor: pointer; font-weight: 600; padding: 2px 6px; border-radius: 4px; }
  .crumb:hover { background: var(--border); }
  .crumb.current { color: var(--text); cursor: default; }
  .crumb.current:hover { background: transparent; }
  .crumb-sep { color: var(--muted); }
  .up-btn {
    background: #4E79A7; color: #fff; border: none; border-radius: 5px;
    padding: 3px 8px; font-size: 11.5px; font-weight: 600; cursor: pointer; margin-right: 4px;
  }
  .up-btn:disabled { opacity: 0.4; cursor: default; }

  #sidebar { width: 330px; background: var(--panel); border-left: 1px solid var(--border); display: flex; flex-direction: column; overflow: hidden; }
  #theme-wrap { display: flex; gap: 4px; padding: 8px 12px; border-bottom: 1px solid var(--border); }
  #theme-wrap button { flex: 1; background: var(--bg); color: var(--text-2); border: 1px solid var(--input-border); border-radius: 4px; padding: 4px 0; font-size: 11px; cursor: pointer; }
  #theme-wrap button[aria-pressed="true"] { background: #4E79A7; border-color: #4E79A7; color: #fff; }
  #search-wrap { padding: 12px; border-bottom: 1px solid var(--border); }
  #search { width: 100%; background: var(--bg); border: 1px solid var(--input-border); color: var(--text); padding: 7px 10px; border-radius: 6px; font-size: 13px; outline: none; }
  #search:focus { border-color: #4E79A7; }
  #search-results { max-height: 180px; overflow-y: auto; padding: 4px 12px; border-bottom: 1px solid var(--border); display: none; }
  .search-item { padding: 5px 6px; cursor: pointer; border-radius: 4px; font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .search-item:hover { background: var(--border); }

  #info-panel { padding: 14px; border-bottom: 1px solid var(--border); min-height: 170px; max-height: 360px; overflow-y: auto; }
  #info-panel h3 { font-size: 12px; color: var(--text-2); margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.05em; }
  #info-content { font-size: 12.5px; color: var(--text-3); line-height: 1.55; }
  #info-content .field { margin-bottom: 5px; word-break: break-word; }
  #info-content .field b { color: var(--text); }
  #info-content .empty { color: var(--muted); font-style: italic; }
  .open-btn { display: inline-block; margin: 6px 6px 4px 0; padding: 5px 10px; background: #4E79A7; color: #fff; text-decoration: none; border-radius: 5px; font-size: 12px; font-weight: 600; border: none; cursor: pointer; }
  .open-btn.graph { background: #6366f1; }
  .open-btn.copy { background: #0f766e; }

  #legend-wrap { flex: 1; overflow-y: auto; padding: 12px; }
  #legend-wrap h3 { font-size: 12px; color: var(--text-2); margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.05em; }
  .legend-item { display: flex; align-items: center; gap: 8px; padding: 4px 0; cursor: pointer; border-radius: 4px; font-size: 12px; }
  .legend-item:hover { background: var(--border); padding-left: 4px; }
  .legend-item.dimmed { opacity: 0.35; }
  .legend-dot { width: 12px; height: 12px; border-radius: 50%; flex-shrink: 0; }
  .legend-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .legend-count { color: var(--count); font-size: 11px; }
  #legend-controls { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; padding: 4px 0; }
  #legend-controls label { display: flex; align-items: center; gap: 6px; cursor: pointer; font-size: 12px; color: var(--text-2); user-select: none; }
  .legend-cb, #select-all-cb { appearance: none; -webkit-appearance: none; width: 14px; height: 14px; border: 1.5px solid var(--input-border); border-radius: 3px; background: var(--bg); cursor: pointer; position: relative; flex-shrink: 0; }
  .legend-cb:checked, #select-all-cb:checked { background: #4E79A7; border-color: #4E79A7; }
  .legend-cb:checked::after, #select-all-cb:checked::after { content: ''; position: absolute; left: 3.5px; top: 1px; width: 4px; height: 7px; border: solid #fff; border-width: 0 2px 2px 0; transform: rotate(45deg); }
  #stats { padding: 10px 14px; border-top: 1px solid var(--border); font-size: 11px; color: var(--muted); }
</style>
</head>
<body>
<div id="stage">
  <div id="breadcrumb-bar"></div>
  <div id="graph"></div>
</div>
<div id="sidebar">
  <div id="theme-wrap">
    <button data-t="light" aria-pressed="true" onclick="setTheme('light')">Açık</button>
    <button data-t="dark" aria-pressed="false" onclick="setTheme('dark')">Koyu</button>
  </div>
  <div id="search-wrap">
    <input id="search" type="search" placeholder="Tüm klasör ve dosyalarda ara..." />
  </div>
  <div id="search-results"></div>
  <div id="info-panel">
    <h3>Seçili Öğe</h3>
    <div id="info-content"><span class="empty">Bir ders veya klasöre tıkla → grafiği o klasörün tüm alt klasör ve dosyalarına göre günceller.</span></div>
  </div>
  <div id="legend-wrap">
    <h3 id="legend-title">Kümeler</h3>
    <div id="legend-controls">
      <label><input type="checkbox" id="select-all-cb" checked /> Tümünü Göster</label>
    </div>
    <div id="legend"></div>
  </div>
  <div id="stats">Güncelleme: __UPDATED_AT__</div>
</div>

<script>
const TREE = __JSON_TREE__;
const PALETTE = ["#4E79A7", "#F28E2B", "#E15759", "#76B7B2", "#59A14F", "#EDC948", "#B07AA1", "#FF9DA7", "#9C755F", "#BAB0AC"];
const GROUP_NAMES = __GROUP_NAMES__;
const ROOT_PREFIX = __ROOT_PREFIX__;

const byId = {};
const parentOf = {};
const allFlat = [];
function indexTree(node, parentId) {
  byId[node.id] = node;
  if (parentId) parentOf[node.id] = parentId;
  allFlat.push(node);
  if (node.children) node.children.forEach(c => indexTree(c, node.id));
}
indexTree(TREE, null);

function escHtml(s) {
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function extGroup(ext) {
  if (!ext) return { gid: 1, label: "Klasörler", color: "#F28E2B" };
  if (ext === '.pdf') return { gid: 2, label: "PDF Belgeleri", color: "#E15759" };
  if (['.xlsx', '.xlsm', '.csv', '.ees'].indexOf(ext) !== -1) return { gid: 3, label: "Excel / Veri", color: "#59A14F" };
  if (['.md', '.tex', '.py', '.ps1', '.m'].indexOf(ext) !== -1) return { gid: 4, label: "Not / Kod / LaTeX", color: "#4E79A7" };
  if (['.pptx', '.ppt', '.docx', '.doc'].indexOf(ext) !== -1) return { gid: 5, label: "Sunum / Word", color: "#B07AA1" };
  if (['.png', '.jpg', '.jpeg', '.webp', '.html'].indexOf(ext) !== -1) return { gid: 6, label: "Görsel / HTML", color: "#76B7B2" };
  return { gid: 7, label: "Diğer Dosyalar", color: "#9C755F" };
}

let currentFocusId = TREE.id;
let currentNodes = [];
let currentEdges = [];
let currentLegend = [];
const hiddenGroups = new Set();

const nodesDS = new vis.DataSet();
const edgesDS = new vis.DataSet();
const network = new vis.Network(document.getElementById('graph'), { nodes: nodesDS, edges: edgesDS }, {
  nodes: { shape: 'dot', borderWidth: 1.5, font: { color: '#222222', face: 'Segoe UI, sans-serif' } },
  edges: { width: 1.2, color: { opacity: 0.45 }, smooth: { type: 'curvedCW', roundness: 0.14 }, arrows: { to: { enabled: true, scaleFactor: 0.55 } } },
  physics: {
    solver: 'forceAtlas2Based',
    forceAtlas2Based: { gravitationalConstant: -60, centralGravity: 0.01, springLength: 105, springConstant: 0.08, damping: 0.48 },
    stabilization: { iterations: 180 }
  },
  interaction: { hover: true, tooltipDelay: 120 }
});

function buildViewForFolder(folderId, highlightNodeId) {
  const rootNode = byId[folderId] || TREE;
  currentFocusId = rootNode.id;
  const isRootView = (rootNode.id === TREE.id);

  const nodes = [];
  const edges = [];
  const legendMap = {};

  function pushNode(tn, gid, gLabel, gColor, degHint) {
    const sz = Math.min(34, Math.max(10, 9 + (degHint || 1) * 2));
    nodes.push({
      id: tn.id,
      label: tn.name.length > 32 ? tn.name.slice(0, 29) + '...' : tn.name,
      groupId: gid,
      size: sz,
      color: { background: gColor, border: gColor, highlight: { background: '#ffffff', border: gColor } },
      font: { size: tn.isDir ? 12.5 : 10.5, color: document.documentElement.getAttribute('data-theme') === 'dark' ? '#ffffff' : '#222222' }
    });
    if (!legendMap[gid]) legendMap[gid] = { gid: gid, label: gLabel, color: gColor, count: 0 };
    legendMap[gid].count++;
  }

  if (isRootView) {
    pushNode(TREE, 0, GROUP_NAMES['0'] || TREE.name, PALETTE[0], (TREE.children || []).length);
    (TREE.children || []).forEach(c1 => {
      if (!c1.isDir) return;
      const gid = c1.cid || 0;
      const gColor = PALETTE[gid % PALETTE.length];
      const gLabel = GROUP_NAMES[String(gid)] || c1.name;
      const subDirs = (c1.children || []).filter(x => x.isDir);
      pushNode(c1, gid, gLabel, gColor, subDirs.length + 2);
      edges.push({ from: TREE.id, to: c1.id });
      subDirs.forEach(c2 => {
        pushNode(c2, gid, gLabel, gColor, 2);
        edges.push({ from: c1.id, to: c2.id });
      });
    });
  } else {
    const rootChildren = rootNode.children || [];
    pushNode(rootNode, 0, rootNode.name, '#4E79A7', Math.min(12, rootChildren.length + 3));

    rootChildren.forEach(ch => {
      if (ch.isDir) {
        const subChildren = ch.children || [];
        pushNode(ch, 1, 'Alt Klasörler', '#F28E2B', Math.min(8, subChildren.length + 2));
        edges.push({ from: rootNode.id, to: ch.id });
        subChildren.slice(0, 25).forEach(sub => {
          if (sub.isDir) {
            pushNode(sub, 1, 'Alt Klasörler', '#F28E2B', 1);
          } else {
            const eg = extGroup(sub.ext);
            pushNode(sub, eg.gid, eg.label, eg.color, 1);
          }
          edges.push({ from: ch.id, to: sub.id });
        });
      } else {
        const eg = extGroup(ch.ext);
        pushNode(ch, eg.gid, eg.label, eg.color, 1);
        edges.push({ from: rootNode.id, to: ch.id });
      }
    });
  }

  currentNodes = nodes;
  currentEdges = edges;
  currentLegend = Object.values(legendMap).sort((a, b) => a.gid - b.gid);

  hiddenGroups.clear();
  nodesDS.clear();
  edgesDS.clear();
  nodesDS.add(currentNodes);
  edgesDS.add(currentEdges);

  renderBreadcrumbs(rootNode);
  renderLegend(isRootView);
  document.getElementById('stats').textContent = nodes.length + ' öğe · ' + edges.length + ' bağ · __UPDATED_AT__';

  network.stabilize(120);
  setTimeout(() => {
    if (highlightNodeId && byId[highlightNodeId]) {
      network.selectNodes([highlightNodeId]);
      network.focus(highlightNodeId, { scale: 1.1, animation: { duration: 300 } });
      showInfo(highlightNodeId);
    } else {
      network.fit({ animation: { duration: 300 } });
      showInfo(rootNode.id);
    }
  }, 180);
}

function renderBreadcrumbs(node) {
  const chain = [];
  let cur = node;
  while (cur) {
    chain.unshift(cur);
    cur = parentOf[cur.id] ? byId[parentOf[cur.id]] : null;
  }
  const bar = document.getElementById('breadcrumb-bar');
  const parentId = parentOf[node.id];
  let html = '<button class="up-btn" ' + (parentId ? '' : 'disabled') + ' id="btn-up">⬅ Üst Klasör</button>';
  chain.forEach((c, idx) => {
    if (idx > 0) html += '<span class="crumb-sep">›</span>';
    const isLast = idx === chain.length - 1;
    html += '<span class="crumb' + (isLast ? ' current' : '') + '" data-id="' + c.id + '">' + (idx === 0 ? '🏠 ' : '📁 ') + escHtml(c.name) + '</span>';
  });
  bar.innerHTML = html;
  const upBtn = document.getElementById('btn-up');
  if (upBtn && parentId) upBtn.addEventListener('click', () => buildViewForFolder(parentId));
  bar.querySelectorAll('.crumb:not(.current)').forEach(el => {
    el.addEventListener('click', () => buildViewForFolder(el.dataset.id));
  });
}

function renderLegend(isRootView) {
  document.getElementById('legend-title').textContent = isRootView ? 'Ders & Klasör Kümeleri' : 'Bu Klasördeki Türler';
  const selectAllCb = document.getElementById('select-all-cb');
  selectAllCb.checked = true;
  selectAllCb.onchange = () => {
    const hide = !selectAllCb.checked;
    document.querySelectorAll('.legend-item').forEach(el => hide ? el.classList.add('dimmed') : el.classList.remove('dimmed'));
    document.querySelectorAll('.legend-cb').forEach(cb => { cb.checked = !hide; });
    currentLegend.forEach(c => hide ? hiddenGroups.add(c.gid) : hiddenGroups.delete(c.gid));
    nodesDS.update(currentNodes.map(n => ({ id: n.id, hidden: hide })));
  };

  const legendEl = document.getElementById('legend');
  legendEl.innerHTML = '';
  currentLegend.forEach(c => {
    const item = document.createElement('div');
    item.className = 'legend-item';
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.className = 'legend-cb'; cb.checked = true;
    cb.addEventListener('change', e => {
      e.stopPropagation();
      if (cb.checked) { hiddenGroups.delete(c.gid); item.classList.remove('dimmed'); }
      else { hiddenGroups.add(c.gid); item.classList.add('dimmed'); }
      nodesDS.update(currentNodes.filter(n => n.groupId === c.gid).map(n => ({ id: n.id, hidden: !cb.checked })));
      selectAllCb.checked = hiddenGroups.size === 0;
    });
    item.innerHTML = '<div class="legend-dot" style="background:' + c.color + '"></div><span class="legend-label">' + escHtml(c.label) + '</span><span class="legend-count">' + c.count + '</span>';
    item.prepend(cb);
    item.onclick = e => { if (e.target !== cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event('change')); } };
    legendEl.appendChild(item);
  });
}

function showInfo(nid) {
  const n = byId[nid];
  if (!n) return;
  let html = '<div class="field"><b>Ad:</b> ' + escHtml(n.name) + '</div>';
  html += '<div class="field"><b>Tür:</b> ' + (n.isDir ? 'Klasör' : ('Dosya (' + (n.ext || '-') + ')')) + '</div>';
  if (!n.isDir) html += '<div class="field"><b>Boyut / Tarih:</b> ' + escHtml(n.size) + ' · ' + escHtml(n.date) + '</div>';
  if (n.desc) html += '<div class="field"><b>Açıklama:</b> ' + escHtml(n.desc) + '</div>';
  html += '<div class="field"><b>Yol:</b> <span style="font-size:11px">' + escHtml(n.path) + '</span></div>';
  html += '<div><button class="open-btn copy" id="copy-path-btn">Yolu Kopyala</button>';
  if (!n.isDir) html += '<a class="open-btn" href="' + n.uri + '" target="_blank">Dosyayı Aç</a>';
  if (n.graphUri) html += '<a class="open-btn graph" href="' + n.graphUri + '" target="_blank">Graphify Ders Grafiği</a>';
  html += '</div>';

  const infoEl = document.getElementById('info-content');
  infoEl.innerHTML = html;
  const cbtn = document.getElementById('copy-path-btn');
  if (cbtn) cbtn.addEventListener('click', () => {
    navigator.clipboard.writeText(n.path).then(() => {
      cbtn.textContent = 'Kopyalandı!';
      setTimeout(() => { cbtn.textContent = 'Yolu Kopyala'; }, 1200);
    });
  });
}

network.on('click', params => {
  if (!params.nodes.length) return;
  const nid = params.nodes[0];
  const node = byId[nid];
  if (!node) return;
  if (node.isDir) {
    if (nid !== currentFocusId) {
      buildViewForFolder(nid);
    } else {
      showInfo(nid);
    }
  } else {
    showInfo(nid);
  }
});

network.on('doubleClick', params => {
  if (!params.nodes.length) return;
  const node = byId[params.nodes[0]];
  if (node && !node.isDir) window.open(node.uri, '_blank');
});

function setTheme(t) {
  document.documentElement.setAttribute('data-theme', t);
  document.querySelectorAll('#theme-wrap button').forEach(b => b.setAttribute('aria-pressed', b.dataset.t === t));
  network.setOptions({ nodes: { font: { color: t === 'light' ? '#222222' : '#ffffff' } } });
}

const searchEl = document.getElementById('search');
const resEl = document.getElementById('search-results');
searchEl.addEventListener('input', () => {
  const q = searchEl.value.trim().toLowerCase();
  if (!q) { resEl.style.display = 'none'; return; }
  const hits = allFlat.filter(n => n.id !== TREE.id && (n.name.toLowerCase().includes(q) || n.path.toLowerCase().includes(q))).slice(0, 30);
  resEl.style.display = 'block';
  if (!hits.length) {
    resEl.innerHTML = '<div class="search-item">Sonuç yok</div>';
    return;
  }
  resEl.innerHTML = hits.map(h => '<div class="search-item" data-nid="' + h.id + '">' + (h.isDir ? '📁 ' : '📄 ') + escHtml(h.name) + ' <span style="color:var(--muted)">' + escHtml(h.path.replace(ROOT_PREFIX, '')) + '</span></div>').join('');
  resEl.querySelectorAll('.search-item').forEach(el => {
    el.addEventListener('click', () => {
      const target = byId[el.dataset.nid];
      if (!target) return;
      if (target.isDir) {
        buildViewForFolder(target.id);
      } else {
        const pId = parentOf[target.id] || TREE.id;
        buildViewForFolder(pId, target.id);
      }
    });
  });
});

buildViewForFolder(TREE.id);
</script>
</body>
</html>
'@

$html = $htmlTemplate.
    Replace("__PAGE_TITLE__", $safeTitleHtml).
    Replace("__UPDATED_AT__", $updatedAt).
    Replace("__JSON_TREE__", $jsonTree).
    Replace("__GROUP_NAMES__", $jsonGroupNames).
    Replace("__ROOT_PREFIX__", $rootPrefixJson)

[System.IO.File]::WriteAllText($OutHtml, $html, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Dinamik DOSYA_HARITASI.html olusturuldu: $OutHtml"
