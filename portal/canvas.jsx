import { memo, useEffect, useMemo, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  Background, BackgroundVariant, Controls, Handle, MarkerType, MiniMap,
  Position, ReactFlow, useNodesState, useUpdateNodeInternals,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';

const definitions = [
  {title:'对标原片', icon:'◇', color:'violet', agent:'原片接入 Sub Agent', output:'链接或本地视频'},
  {title:'原片拆解', icon:'≡', color:'blue', agent:'拆解 Sub Agent', output:'带时间戳的八要素叙述'},
  {title:'带货改稿', icon:'✦', color:'violet', agent:'改稿 Sub Agent', output:'剧情与对白'},
  {title:'角色与场景', icon:'▦', color:'teal', agent:'资产 Sub Agent', output:'纯背景与角色三视图'},
  {title:'分镜编排', icon:'▤', color:'blue', agent:'分镜 Sub Agent', output:'分镜脚本与时间轴'},
  {title:'逐镜生成', icon:'▷', color:'teal', agent:'Seedance Sub Agent', output:'每个分镜独立生成'},
  {title:'配音与合成', icon:'≋', color:'amber', agent:'配音合成 Sub Agent', output:'对白、字幕与成片'},
  {title:'人工验收与导出', icon:'◉', color:'violet', agent:'人工', output:'预览、通过或退回'},
];
const defaultPositions = [[0, 0], [275, 0], [550, 0], [275, 180], [550, 180], [550, 360], [275, 360], [0, 360]];
const compactPositions = [[0, 0], [258, 0], [258, 172], [0, 172], [258, 344], [258, 516], [0, 516], [0, 688]];
const dependencies = [
  [0,1,'E','W','E','W'],
  [1,2,'E','W','S','N'],
  [1,3,'S','N','S','N'],
  [2,4,'S','N','S','N'],
  [3,4,'E','W','E','W'],
  [4,5,'S','N','S','N'],
  [5,6,'W','E','W','E'],
  [6,7,'W','E','S','N'],
];
const audioDependencies = [
  ...dependencies.slice(0, 5),
  [4,6,'S','N','W','N'],
  [6,5,'E','W','E','W'],
  [5,7,'S','S','S','E'],
];
const sides = {W:Position.Left, E:Position.Right, N:Position.Top, S:Position.Bottom};
const stateLabels = {
  ready:'已就绪', idle:'待处理', current:'运行中', complete:'已完成',
  failed:'需要处理', review:'待人工质检', rejected:'已退回',
};

function getStoredPositions(layoutKey) {
  try {
    return JSON.parse(localStorage.getItem(layoutKey)) ?? {};
  } catch {
    return {};
  }
}

function ports(index, compact, links) {
  return {
    inbound:[...new Set(links.filter((link) => link[1] === index).map((link) => link[compact ? 5 : 3]))],
    outbound:[...new Set(links.filter((link) => link[0] === index).map((link) => link[compact ? 4 : 2]))],
  };
}

function makeNodes(positions, compact) {
  return definitions.map((data, index) => {
    const id = String(index);
    const saved = positions[id];
    const [x, y] = (compact ? compactPositions : defaultPositions)[index];
    return {
      id, type:'sop', data:{...data, index, ...ports(index, compact, dependencies)}, ariaLabel:data.title,
      position:Number.isFinite(saved?.x) && Number.isFinite(saved?.y) ? saved : {x,y},
    };
  });
}

function makeEdges(compact, links) {
  return links.map(([from, to, source, target, narrowSource, narrowTarget]) => ({
    id:`${from}-${to}`, source:String(from), target:String(to), type:'smoothstep',
    sourceHandle:compact ? narrowSource : source, targetHandle:compact ? narrowTarget : target,
    markerEnd:{type:MarkerType.ArrowClosed, width:16, height:16, color:'#7770a4'},
    style:{stroke:'#8380aa', strokeWidth:2}, pathOptions:{borderRadius:14},
    selectable:false, deletable:false, reconnectable:false,
  }));
}

function inspectNode(index) {
  window.dispatchEvent(new CustomEvent('sop:inspect', {detail:index}));
}

const SopNode = memo(function SopNode({ id, data }) {
  const state = data.state ?? 'idle';
  const updatePorts = useUpdateNodeInternals();
  useEffect(() => { updatePorts(id); }, [id, data.inbound.join(''), data.outbound.join(''), updatePorts]);
  return <article className={`flow-node ${data.color} ${state}${data.inspecting ? ' inspecting' : ''}`}
    role="button" tabIndex={0} aria-label={data.title}
    onKeyDown={(event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        inspectNode(data.index);
      }
    }}>
    {data.inbound.map((side) => <Handle key={side} type="target" position={sides[side]} id={side} isConnectable={false} />)}
    <div className="flow-node-head"><span className="flow-symbol" aria-hidden="true">{data.icon}</span>
      <span className="flow-state">{stateLabels[state]}</span></div>
    <div className="flow-stage"><strong>{data.title}</strong></div>
    <p className="flow-agent">{data.agent}</p>
    <p className="flow-output">{data.summary || data.output}</p>
    {data.outbound.map((side) => <Handle key={side} type="source" position={sides[side]} id={side} isConnectable={false} />)}
  </article>;
});
const nodeTypes = {sop:SopNode};
const ariaLabels = {
  'controls.ariaLabel':'画布缩放控件', 'controls.zoomIn.ariaLabel':'放大画布',
  'controls.zoomOut.ariaLabel':'缩小画布', 'controls.fitView.ariaLabel':'适应画布',
  'minimap.ariaLabel':'流程小地图',
};
const fit = {padding:0.19, maxZoom:1.12};
const miniColors = {violet:'#9980eb', blue:'#7b9ed9', teal:'#6bb6ab', amber:'#d9aa6e'};

function Canvas({compact}) {
  const layoutKey = `lingshu.creative-sop.layout.${compact ? 'compact' : 'wide'}.v1`;
  const [nodes, setNodes, onNodesChange] = useNodesState(makeNodes(getStoredPositions(layoutKey), compact));
  const [runtime, setRuntime] = useState({selected:null, steps:[]});
  const [instance, setInstance] = useState(null);
  const links = runtime.audioDriven ? audioDependencies : dependencies;
  const edges = useMemo(() => makeEdges(compact, links), [compact, links]);
  const displayNodes = useMemo(() => nodes.map((node) => {
    const step = runtime.steps[node.data.index];
    return {...node, data:{...node.data, ...ports(node.data.index, compact, links),
      ...step, inspecting:runtime.selected === node.data.index}};
  }), [nodes, runtime, compact, links]);

  useEffect(() => {
    function update(event) { setRuntime(event.detail); }
    window.addEventListener('sop:status', update);
    window.dispatchEvent(new Event('sop:canvas-ready'));
    return () => window.removeEventListener('sop:status', update);
  }, []);

  function savePosition(_event, node) {
    const positions = getStoredPositions(layoutKey);
    try { localStorage.setItem(layoutKey, JSON.stringify({...positions,[node.id]:node.position})); } catch {}
  }
  function resetLayout() {
    try { localStorage.removeItem(layoutKey); } catch {}
    setNodes(makeNodes({}, compact));
    requestAnimationFrame(() => requestAnimationFrame(() => instance?.fitView({...fit,duration:230})));
  }

  return <ReactFlow nodes={displayNodes} edges={edges} nodeTypes={nodeTypes}
    onInit={setInstance} onNodesChange={onNodesChange} onNodeDragStop={savePosition}
    onNodeClick={(_event,node) => inspectNode(Number(node.id))}
    onPaneClick={() => inspectNode(null)}
    fitView fitViewOptions={fit} minZoom={0.18} maxZoom={2.4} deleteKeyCode={null}
    nodesConnectable={false} nodesFocusable={false} edgesReconnectable={false} edgesFocusable={false}
    elementsSelectable={false} panOnDrag selectionOnDrag={false} ariaLabelConfig={ariaLabels}>
    <Background variant={BackgroundVariant.Dots} color="#c7c9db" gap={20} size={1.25} />
    <Controls showInteractive={false} position="bottom-left" />
    <MiniMap pannable zoomable nodeColor={(node) => miniColors[node.data.color]} maskColor="#edeefa99"
      nodeBorderRadius={5} ariaLabel="流程小地图" />
    <button type="button" className="canvas-reset button secondary compact" onClick={resetLayout}>重置布局</button>
  </ReactFlow>;
}

function ResponsiveCanvas() {
  const [compact, setCompact] = useState(() => window.matchMedia('(max-width: 720px)').matches);
  useEffect(() => {
    const query = window.matchMedia('(max-width: 720px)');
    const change = (event) => setCompact(event.matches);
    query.addEventListener('change', change);
    return () => query.removeEventListener('change', change);
  }, []);
  return <Canvas key={String(compact)} compact={compact} />;
}

createRoot(document.getElementById('graph')).render(<ResponsiveCanvas />);
