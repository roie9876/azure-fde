import '/fde-layout.js';

const engine=new window.ELK();
const metrics=document.createElement('canvas').getContext('2d');
const readableScale=0.9;

function lines(text,width,size=14) {
  metrics.font=`600 ${size}px "Segoe UI",Arial,sans-serif`;
  const rows=[];
  let line='';
  for(const word of text.split(/\s+/)) {
    if(line&&metrics.measureText(line+' '+word).width>width) { rows.push(line); line=''; }
    if(line)line+=' ';
    for(const character of word) {
      if(metrics.measureText(line+character).width>width) { rows.push(line); line=''; }
      line+=character;
    }
  }
  if(line)rows.push(line);
  return rows;
}

function widest(rows) {
  return Math.ceil(Math.max(...rows.map(row=>metrics.measureText(row).width)));
}

const vendors={aws:['AWS','#B35900'],google:['GCP','#1A67D2'],oracle:['OCI','#A33B26'],github:['GitHub','#24292F'],anthropic:['Claude','#A4502F']};

export async function layout(topology,vertical=false) {
  const root={id:'root',children:[],edges:[],layoutOptions:{'elk.algorithm':'layered',
    'elk.direction':vertical?'DOWN':'RIGHT','elk.hierarchyHandling':'INCLUDE_CHILDREN',
    'elk.edgeRouting':'ORTHOGONAL','elk.spacing.nodeNode':22,'elk.spacing.edgeNode':12,
    'elk.layered.spacing.nodeNodeBetweenLayers':24,'elk.layered.spacing.edgeNodeBetweenLayers':10,
    'elk.padding':'[top=14,left=14,bottom=14,right=14]'}};
  const nodes=new Map(), groups=new Map();
  function boundary(parent,type,label) {
    const key=JSON.stringify([parent.id,type,label]);
    if(!groups.has(key)) {
      const rows=lines(label,168,14);
      const group={id:'g'+groups.size,type,label,rows,children:[],
        minChildWidth:Math.max(widest(rows)-4,(parent.minChildWidth||0)-24),
        layoutOptions:{'elk.padding':`[top=${18+rows.length*18},left=12,bottom=12,right=12]`}};
      groups.set(key,group); parent.children.push(group);
    }
    return groups.get(key);
  }
  for(const node of topology.nodes) {
    let parent=root;
    if(node.vnet)parent=boundary(root,'vnet',node.vnet);
    if(node.subnet)parent=boundary(parent,'subnet',node.subnet);
    const rows=lines(node.label,156,16);
    const width=Math.max(parent.minChildWidth||0,vertical?190:124,widest(rows)+(vertical?72:16));
    const item={id:'n'+nodes.size,kind:node.kind,vendor:node.vendor,label:node.label,rows,stacked:!vertical,width,
      height:vertical?Math.max(64,rows.length*20+16):rows.length*20+72};
    nodes.set(node.id,item); parent.children.push(item);
  }
  for(const edge of topology.edges) {
    const rows=lines(edge.label,vertical?120:108,14);
    const label={text:edge.label,width:widest(rows)+12,height:rows.length*18+6};
    root.edges.push({id:'e'+root.edges.length,sources:[nodes.get(edge.source).id],targets:[nodes.get(edge.target).id],
      kind:edge.kind,bidirectional:edge.bidirectional,labels:edge.kind==='contains'?[]:[label],rows});
  }
  const graph=await engine.layout(root);
  const positions=new Map();
  function place(item,parent) {
    item.parentId=parent?.id;
    item.left=(parent?.left||0)+item.x;
    item.top=(parent?.top||0)+item.y;
    positions.set(item.id,item);
    for(const child of item.children||[])place(child,item);
  }
  place(graph,null);
  graph.positions=positions;
  return graph;
}

const flows={traffic:['Traffic','--cp-action'],data:['Data','--cp-data'],control:['Control','--cp-control'],
  blocked:['Blocked','--cp-danger'],contains:['Contains','--cp-text-muted']};
const namespace='http://www.w3.org/2000/svg';

function shape(parent,tag,attributes={},text) {
  const element=document.createElementNS(namespace,tag);
  for(const [name,value] of Object.entries(attributes))element.setAttribute(name,String(value));
  if(text!==undefined)element.textContent=text;
  parent.append(element);
  return element;
}

function label(parent,rows,left,center,size,fill,anchor='start') {
  const block=shape(parent,'text',{x:left,y:center,fill,'font-size':size,'font-weight':600,'text-anchor':anchor});
  const spacing=size+4;
  rows.forEach((line,index)=>shape(block,'tspan',{x:left,y:center+(index-(rows.length-1)/2)*spacing+size*0.34},line));
}

function connector(edge,graph) {
  const origin=graph.positions.get(edge.container)||graph;
  const segment=edge.sections[0];
  const points=[segment.startPoint,...(segment.bendPoints||[]),segment.endPoint];
  return points.map(point=>({x:point.x+origin.left,y:point.y+origin.top}));
}

function paint(graph,title,assets) {
  const picture=document.createElementNS(namespace,'svg');
  picture.setAttribute('viewBox',`0 0 ${graph.width} ${graph.height}`);
  picture.setAttribute('role','img'); picture.setAttribute('aria-label',title);
  const identifier='graph-'+crypto.randomUUID();
  const defs=shape(picture,'defs');
  for(const [kind,[,color]] of Object.entries(flows)) {
    const marker=shape(defs,'marker',{id:`${identifier}-${kind}`,viewBox:'0 0 12 12',refX:11,refY:6,
      markerWidth:6,markerHeight:6,orient:'auto-start-reverse'});
    shape(marker,'path',{d:'M1 1 L11 6 L1 11 Z',fill:`var(${color})`});
  }
  const items=[...graph.positions.values()].slice(1);
  const boundaries=items.filter(item=>item.children);
  for(const item of boundaries) {
    const network=item.type==='vnet';
    const group=shape(picture,'g',{transform:`translate(${item.left},${item.top})`,class:item.type});
    shape(group,'rect',{width:item.width,height:item.height,rx:8,fill:network?'var(--cp-selection)':'var(--cp-surface)',
      stroke:network?'var(--cp-link)':'var(--cp-border-strong)','stroke-width':network?2.5:1.5,'stroke-dasharray':network?'none':'6 4'});
  }
  for(const edge of graph.edges) {
    const points=connector(edge,graph);
    const kind=edge.kind||'traffic';
    const marker=`url(#${identifier}-${kind})`;
    shape(picture,'polyline',{points:points.map(point=>`${point.x},${point.y}`).join(' '),fill:'none',
      stroke:`var(${flows[kind][1]})`,'stroke-width':2.2,'stroke-linejoin':'round',
      'stroke-dasharray':kind==='blocked'||kind==='control'?'6 4':'none',
      'marker-end':marker,'marker-start':edge.bidirectional?marker:'none'});
  }
  for(const item of boundaries) {
    const network=item.type==='vnet';
    const heading=shape(picture,'g',{'paint-order':'stroke','stroke-width':4,'stroke-linejoin':'round',
      stroke:network?'var(--cp-selection)':'var(--cp-surface)'});
    label(heading,item.rows,item.left+10,item.top+9+item.rows.length*9,14,network?'var(--cp-action)':'var(--cp-text-muted)');
  }
  for(const edge of graph.edges) {
    const origin=graph.positions.get(edge.container)||graph;
    const box=edge.labels?.[0];
    if(!box)continue;
    const group=shape(picture,'g',{transform:`translate(${origin.left+box.x},${origin.top+box.y})`,class:'flow-label'});
    shape(group,'rect',{width:box.width,height:box.height,rx:4,fill:'var(--cp-surface)'});
    label(group,edge.rows,box.width/2,box.height/2,14,'var(--cp-text)','middle');
  }
  for(const item of items.filter(item=>!item.children)) {
    const node=shape(picture,'g',{transform:`translate(${item.left},${item.top})`,class:'component'});
    shape(node,'rect',{width:item.width,height:item.height,rx:7,fill:'var(--cp-surface)',stroke:'var(--cp-border-strong)'});
    const badge=Object.hasOwn(vendors,item.vendor||'')?vendors[item.vendor]:null;
    const known=badge||Object.hasOwn(assets,item.kind);
    if(badge) {
      const x=item.stacked?item.width/2-24:8,y=item.stacked?14:item.height/2-14;
      shape(node,'rect',{x,y,width:48,height:28,rx:5,fill:badge[1],class:'vendor-badge'});
      label(node,[badge[0]],x+24,y+14,12,'#FFFFFF','middle');
    } else if(known) {
      shape(node,'image',{href:`/fde-azure2/${encodeURIComponent(item.kind)}.svg`,width:48,height:48,
        x:item.stacked?item.width/2-24:8,y:item.stacked?8:item.height/2-24,preserveAspectRatio:'xMidYMid meet'});
    }
    const beside=known&&!item.stacked;
    label(node,item.rows,beside?64:item.width/2,item.height/2+(known&&item.stacked?26:0),16,'var(--cp-text)',beside?'start':'middle');
  }
  return picture;
}

function control(parent,icon,name,title,action) {
  const button=document.createElement('button');
  button.type='button'; button.className='icon'; button.title=title;
  button.setAttribute('aria-label',title); button.append(icon(name));
  button.onclick=action; parent.append(button);
  return button;
}

function drawio(views,assets) {
  const xml=document.implementation.createDocument(null,'mxfile');
  const file=xml.documentElement;
  file.setAttribute('host','app.diagrams.net'); file.setAttribute('compressed','false');
  views.forEach(({graph,title},index)=>drawPage(xml,graph,title,assets,index));
  return new XMLSerializer().serializeToString(xml);
}

function drawPage(xml,graph,title,assets,index) {
  function element(parent,name,attrs) {
    const part=xml.createElement(name);
    for(const [key,value] of Object.entries(attrs))part.setAttribute(key,String(value));
    parent.append(part);
    return part;
  }
  const diagram=element(xml.documentElement,'diagram',{name:title,id:index?`architecture-${index}`:'architecture'});
  const model=element(diagram,'mxGraphModel',{dx:1422,dy:762,grid:1,gridSize:10,guides:1,tooltips:1,connect:1,arrows:1,
    fold:1,page:1,pageScale:1,pageWidth:Math.ceil(graph.width),pageHeight:Math.ceil(graph.height),math:0,shadow:0});
  const root=element(model,'root',{});
  element(root,'mxCell',{id:0}); element(root,'mxCell',{id:1,parent:0});
  for(const item of [...graph.positions.values()].slice(1)) {
    const group=item.type==='vnet'||item.type==='subnet';
    const badge=Object.hasOwn(vendors,item.vendor||'')?vendors[item.vendor]:null;
    const image=!badge&&Object.hasOwn(assets,item.kind)?assets[item.kind]:null;
    let style='html=0;whiteSpace=wrap;rounded=1;arcSize=8;fontSize=13;fontStyle=1;';
    if(group) {
      style+='align=left;verticalAlign=top;spacing=10;connectable=0;';
      style+=item.type==='vnet'?'fillColor=#EAF4FE;strokeColor=#0078D4;strokeWidth=4;':'fillColor=#FFFFFF;strokeColor=#628399;strokeWidth=2;dashed=1;dashPattern=8 8;';
    } else {
      style+='fillColor=#FFFFFF;strokeColor=#8299AB;';
      if(image) {
        style+=`shape=label;image=img/lib/azure2/${image}.svg;imageWidth=48;imageHeight=48;imageAspect=1;spacing=6;`;
        style+=item.stacked?'imageAlign=center;imageVerticalAlign=top;spacingTop=54;':'imageAlign=left;align=left;spacingLeft=56;';
      } else if(badge)style+=item.stacked?'verticalAlign=middle;spacingTop=54;':'align=left;spacingLeft=56;';
    }
    const cell=element(root,'mxCell',{id:item.id,parent:item.parentId==='root'?'1':item.parentId,vertex:1,value:item.label,style});
    element(cell,'mxGeometry',{as:'geometry',x:item.x,y:item.y,width:item.width,height:item.height});
    if(badge) {
      const icon=assets[item.kind]?.startsWith('mxgraph.')?assets[item.kind]:null;
      const mark=element(root,'mxCell',{id:item.id+'-vendor',parent:item.id,vertex:1,value:icon?'':badge[0],
        style:icon?`sketch=0;outlineConnect=0;fillColor=${badge[1]};strokeColor=#FFFFFF;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=${icon};`:
          `rounded=1;fillColor=${badge[1]};strokeColor=none;fontColor=#FFFFFF;fontStyle=1;fontSize=11;`});
      const size=icon?40:28;
      element(mark,'mxGeometry',{as:'geometry',x:item.stacked?item.width/2-(icon?20:24):8,y:item.stacked?8:item.height/2-size/2,width:icon?40:48,height:size});
    }
  }
  const colors={traffic:'#0078D4',data:'#00897B',control:'#F57C00',blocked:'#C62828',contains:'#52616B'};
  for(const edge of graph.edges) {
    const points=connector(edge,graph);
    const start=graph.positions.get(edge.sources[0]), end=graph.positions.get(edge.targets[0]);
    const port=(key,point,node)=>`${key}X=${(point.x-node.left)/node.width};${key}Y=${(point.y-node.top)/node.height};`;
    const style='html=0;rounded=1;noEdgeStyle=1;strokeWidth=2;endArrow=block;labelBackgroundColor=#FFFFFF;'+
      `strokeColor=${colors[edge.kind]||colors.traffic};startArrow=${edge.bidirectional?'block':'none'};`+
      (['control','blocked'].includes(edge.kind)?'dashed=1;':'')+port('exit',points[0],start)+port('entry',points.at(-1),end);
    const cell=element(root,'mxCell',{id:edge.id,edge:1,parent:1,source:start.id,target:end.id,value:edge.labels?.[0]?.text??'',style});
    const geometry=element(cell,'mxGeometry',{relative:1,as:'geometry'});
    const bends=element(geometry,'Array',{as:'points'});
    for(const point of points.slice(1,-1))element(bends,'mxPoint',point);
  }
}

export async function render(figure,topology,icon,assets,download,pages) {
  const width=figure.clientWidth;
  const vertical=width<640;
  let graph=await layout(topology,vertical);
  if(!vertical&&graph.width*readableScale>width) {
    const alternate=await layout(topology,true);
    if(alternate.width<graph.width)graph=alternate;
  }
  const picture=paint(graph,topology.title,assets);
  const bar=document.createElement('figcaption'); bar.className='row wrap';
  const title=document.createElement('strong'); title.className='grow'; title.textContent=topology.title;
  bar.append(icon('topology'),title);
  const controls=document.createElement('div'); controls.className='row chart-controls'; bar.append(controls);
  const scene=document.createElement('div'); scene.className='chart-scene'; scene.tabIndex=0;
  scene.style.setProperty('--graph-width',`${Math.ceil(graph.width)}px`);
  scene.style.setProperty('--graph-min',`${Math.ceil(graph.width*readableScale)}px`);
  scene.setAttribute('aria-label',topology.title); scene.append(picture);
  const legend=document.createElement('div'); legend.className='chart-key row wrap';
  for(const kind of new Set(graph.edges.map(edge=>edge.kind||'traffic'))) {
    const entry=document.createElement('span'); entry.textContent=flows[kind][0];
    entry.dataset.kind=kind; entry.style.setProperty('--cp-line',`var(${flows[kind][1]})`); legend.append(entry);
  }
  for(const [type,name] of [['vnet','Virtual network'],['subnet','Subnet']]) {
    if(!picture.querySelector('.'+type))continue;
    const entry=document.createElement('span'); entry.textContent=name; entry.dataset.kind=type; legend.append(entry);
  }
  const detail=document.createElement('details');
  const summary=document.createElement('summary'); summary.textContent=`Connections (${topology.edges.length})`;
  const list=document.createElement('ol');
  const names=new Map(topology.nodes.map(node=>[node.id,node.label]));
  for(const edge of topology.edges) {
    const item=document.createElement('li');
    item.textContent=`${names.get(edge.source)} ${edge.bidirectional?'\u2194':'\u2192'} ${names.get(edge.target)}: ${edge.label} (${flows[edge.kind||'traffic'][0]})`;
    list.append(item);
  }
  detail.append(summary,list);
  figure.replaceChildren(bar,scene,legend,detail);
  let scale=1;
  function zoom(value) {
    scale=Math.min(3,Math.max(0.08,value));
    picture.style.width=`${Math.round(graph.width*scale)}px`;
    picture.style.height=`${Math.round(graph.height*scale)}px`;
    smaller.disabled=scale<=0.08; larger.disabled=scale>=3;
  }
  function fit(minimum=readableScale) {
    const height=parseFloat(getComputedStyle(scene).maxHeight)||graph.height;
    zoom(Math.max(minimum,Math.min(1,scene.clientWidth/graph.width,height/graph.height)));
    scene.scrollTo(0,0);
  }
  const smaller=control(controls,icon,'zoom-out','Zoom out',()=>zoom(scale/1.25));
  const larger=control(controls,icon,'zoom-in','Zoom in',()=>zoom(scale*1.25));
  control(controls,icon,'fit','Fit diagram',()=>fit(0));
  const exportFile=control(controls,icon,'download','Download editable Draw.io diagram',async ()=>{
    const views=pages?await pages():[{graph,title:topology.title}];
    if(views.some(page=>!page.graph)) {
      exportFile.textContent='View unavailable';
      return;
    }
    download('fde-architecture.drawio','application/xml',drawio(views,assets));
  });
  exportFile.classList.remove('icon'); exportFile.append('Draw.io');
  const expand=control(controls,icon,'expand','Expand diagram',()=>{
    const dialog=document.createElement('dialog'); dialog.className='chart-dialog';
    const anchor=document.createComment('diagram'); figure.before(anchor);
    document.body.append(dialog); dialog.append(figure);
    const open=expand.onclick;
    expand.title='Close diagram'; expand.setAttribute('aria-label',expand.title);
    expand.replaceChildren(icon('collapse')); expand.onclick=()=>dialog.close();
    dialog.onclose=()=>{
      anchor.replaceWith(figure); dialog.remove(); expand.onclick=open;
      expand.title='Expand diagram'; expand.setAttribute('aria-label',expand.title);
      expand.replaceChildren(icon('expand')); expand.focus(); fit();
    };
    dialog.showModal(); expand.focus(); fit();
  });
  fit();
  return graph;
}