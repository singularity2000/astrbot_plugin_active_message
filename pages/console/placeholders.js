/* Shared ordering and focus-aware insertion; preferences are saved by the Pages client. */
(() => {
  'use strict';
  const {t}=window.ActiveMessageI18n;
  const {node:el,help}=window.ActiveMessageUI;
  const text=(key,args)=>t('pages.console.ui.placeholder_'+key,args);
  const modes=['recommended','category','name','manual'];
  const categories=['time','session','messages','activity','proactive','schedule'];

  window.createPlaceholderOrder = ({catalog,preferences,persist}) => {
    const views=new Map();
    let dragged=null;
    const mode=()=>modes.includes(preferences().placeholder_sort)?preferences().placeholder_sort:'recommended';
    function names(){
      const available=catalog().map(p=>p.name),allowed=new Set(available);
      const saved=Array.isArray(preferences().placeholder_order)?preferences().placeholder_order:[];
      // Keep saved positions, ignore retired tokens and append newly added ones.
      return [...new Set([...saved.filter(name=>allowed.has(name)),...available])];
    }
    function watch(host,draw){
      for(const node of views.keys())if(!node.isConnected)views.delete(node);
      views.set(host,draw);
    }
    function notify(){
      for(const [host,draw] of views){if(host.isConnected)draw();else views.delete(host);}
    }
    function save(patch){persist(patch);notify();}
    function rows(phases,query=''){
      const q=query.trim().toLowerCase(),order=new Map(names().map((name,index)=>[name,index]));
      const result=catalog().filter(p=>p.phases.some(phase=>phases.includes(phase))&&
        (!q||(p.token+' '+p.name+' '+p.description+' '+text('category_'+p.category)).toLowerCase().includes(q)));
      if(mode()==='name')result.sort((a,b)=>a.name.localeCompare(b.name,'en'));
      if(mode()==='category')result.sort((a,b)=>categories.indexOf(a.category)-categories.indexOf(b.category));
      if(mode()==='manual')result.sort((a,b)=>order.get(a.name)-order.get(b.name));
      return result;
    }
    function move(name,anchor,after){
      if(mode()!=='manual'||name===anchor)return;
      const order=names();if(!order.includes(name)||!order.includes(anchor))return;
      // Move against the full catalog so phase-hidden entries are never lost.
      order.splice(order.indexOf(name),1);order.splice(order.indexOf(anchor)+(after?1:0),0,name);
      save({placeholder_order:order});
    }
    function toolbar(search){
      const root=el('div',undefined,'placeholder-toolbar'),label=el('label',undefined,'placeholder-sort-label');
      const caption=el('span'),select=el('select'),reset=el('button'),hint=el('small',undefined,'placeholder-sort-hint');
      select.setAttribute('data-placeholder-sort','');reset.type='button';reset.className='placeholder-reset';
      label.append(caption,select);root.append(search,label,reset,hint);
      select.onchange=()=>save({placeholder_sort:select.value});
      reset.onclick=()=>save({placeholder_sort:'recommended',placeholder_order:[]});
      function update(){
        caption.textContent=text('sort');select.setAttribute('aria-label',text('sort'));
        select.replaceChildren(...modes.map(value=>new Option(text('sort_'+value),value)));select.value=mode();
        reset.textContent=text('reset');reset.title=text('reset_help');
        reset.disabled=mode()==='recommended'&&!(Array.isArray(preferences().placeholder_order)&&preferences().placeholder_order.length);
        hint.textContent=mode()==='manual'?(search.value.trim()?text('search_locked'):text('manual_help')):text('sort_help');
      }
      update();return {root,update};
    }
    function controls(p,visible,query){
      const bar=el('div',undefined,'placeholder-move-controls'),handle=el('button','⠿','placeholder-drag');
      const blocked=Boolean(query.trim()),index=visible.findIndex(row=>row.name===p.name);
      handle.type='button';handle.disabled=blocked;handle.draggable=!blocked;
      handle.title=text('drag',{token:p.token});handle.setAttribute('aria-label',handle.title);
      handle.ondragstart=event=>{
        if(blocked||mode()!=='manual'){event.preventDefault();return;}
        dragged=p.name;event.dataTransfer.effectAllowed='move';event.dataTransfer.setData('text/plain',p.name);
        handle.closest('[data-placeholder-name]').classList.add('dragging');
      };
      handle.ondragend=()=>{
        dragged=null;document.querySelectorAll('[data-placeholder-name]').forEach(node=>node.classList.remove('dragging','drop-target'));
      };
      bar.append(handle);
      for(const [key,delta] of [['earlier',-1],['later',1]]){
        const button=el('button',text(key));button.type='button';button.dataset.move=key;
        button.setAttribute('aria-label',text('move_'+key,{token:p.token}));
        button.disabled=blocked||index+delta<0||index+delta>=visible.length;
        button.onclick=()=>{
          const surface=bar.closest('[data-placeholder-surface]');
          move(p.name,visible[index+delta].name,delta>0);
          const replacement=surface?.querySelector('[data-placeholder-name="'+p.name+'"] [data-move="'+key+'"]');
          const focus=replacement?.disabled?surface.querySelector('[data-placeholder-name="'+p.name+'"] .placeholder-drag'):replacement;
          focus?.focus({preventScroll:true});
        };
        bar.append(button);
      }
      return bar;
    }
    function dropTarget(node,p,query){
      node.dataset.placeholderName=p.name;
      const accepts=()=>mode()==='manual'&&!query.trim()&&dragged&&dragged!==p.name;
      node.ondragover=event=>{if(accepts()){event.preventDefault();event.dataTransfer.dropEffect='move';node.classList.add('drop-target');}};
      node.ondragleave=event=>{if(!node.contains(event.relatedTarget))node.classList.remove('drop-target');};
      node.ondrop=event=>{
        if(!accepts())return;
        event.preventDefault();const name=dragged;dragged=null;
        const rect=node.getBoundingClientRect();move(name,p.name,event.clientY>rect.top+rect.height/2);
      };
    }
    function heading(list,p,previous){
      if(mode()==='category'&&p.category!==previous)list.append(el('h3',text('category_'+p.category),'placeholder-category'));
    }
    return {mode,rows,watch,toolbar,controls,dropTarget,heading};
  };

  window.createPlaceholderDock = ({order, report}) => {
    let target=null, start=0, end=0;
    const dock=el('aside',undefined,'placeholder-dock');dock.hidden=true;dock.setAttribute('aria-label',t("pages.console.ui.s329137b800"));
    dock.dataset.placeholderSurface='dock';
    const header=el('div',undefined,'dock-head'),title=el('strong'),search=el('input'),close=el('button',t("pages.console.ui.s5d5815647c"));
    search.type='search';search.placeholder=t("pages.console.ui.sbc554ef139");search.setAttribute('aria-label',t("pages.console.ui.sb0828f98af"));
    const items=el('div',undefined,'dock-items'),toolbar=order.toolbar(search);close.type='button';
    header.append(title,close);dock.append(header,toolbar.root,items);document.body.append(dock);
    function measure(){const height=dock.hidden?0:dock.getBoundingClientRect().height+18;document.documentElement.style.setProperty('--dock-height',height+'px');document.body.style.paddingBottom=height+'px';}
    function hide(){dock.hidden=true;target=null;measure();}
    document.addEventListener('active-message-language',()=>{
      hide();dock.setAttribute('aria-label',t("pages.console.ui.s329137b800"));
      close.textContent=t("pages.console.ui.s5d5815647c");search.placeholder=t("pages.console.ui.sbc554ef139");search.setAttribute('aria-label',t("pages.console.ui.sb0828f98af"));
    });
    function remember(){if(target&&document.activeElement===target.input){start=target.input.selectionStart??target.input.value.length;end=target.input.selectionEnd??start;}}
    function insert(p){
      if(!target||!target.input.isConnected||!p.phases.includes(target.phase))return hide();
      const input=target.input;input.setRangeText(p.token,start,end,'end');input.dispatchEvent(new Event('input',{bubbles:true}));
      input.focus({preventScroll:true});start=end=input.selectionEnd;report(t("pages.console.ui.s7d3408fba6")+p.token+t("pages.console.ui.s81163075af"));
    }
    function draw(){
      toolbar.update();const scroll=items.scrollTop;items.replaceChildren();const rows=order.rows(target?[target.phase]:[],search.value);
      let previous=null;
      for(const p of rows){
        order.heading(items,p,previous);previous=p.category;
        const button=el('button',undefined,'dock-token');button.append(el('code',p.token),el('span',p.description));
        button.type='button';button.title=p.token;
        button.setAttribute('aria-label',t("pages.console.ui.s1f21e94af2")+p.token+'：'+p.description);button.onpointerdown=e=>e.preventDefault();button.onclick=()=>insert(p);
        const item=el('div',undefined,'dock-item');item.append(button,help(p.token,p.description+'\n'+text('example')+p.example));order.dropTarget(item,p,search.value);
        if(order.mode()==='manual')item.append(order.controls(p,rows,search.value));items.append(item);
      }
      if(!items.childElementCount)items.append(el('p',t("pages.console.ui.s495f93d511"),'muted'));
      items.scrollTop=scroll;measure();
    }
    function show(input,phase,label){
      const changed=target?.input!==input;target={input,phase,label};remember();title.textContent=t("pages.console.ui.se890a1bd59")+label;
      if(changed)search.value='';dock.hidden=false;draw();
      requestAnimationFrame(()=>{const r=input.getBoundingClientRect(),top=dock.getBoundingClientRect().top;if(r.bottom>top-12&&r.height<top-80)input.scrollIntoView({block:'center',behavior:'instant'});});
    }
    search.oninput=draw;close.onclick=hide;
    // Keep the title/search fixed; wheel gestures there scroll the token list.
    dock.addEventListener('wheel',event=>{
      if(event.ctrlKey||items.contains(event.target)||!event.deltaY||Math.abs(event.deltaX)>Math.abs(event.deltaY))return;
      const unit=event.deltaMode===1?parseFloat(getComputedStyle(items).lineHeight):event.deltaMode===2?items.clientHeight:1;
      items.scrollTop+=event.deltaY*unit;event.preventDefault();
    },{passive:false});
    order.watch(dock,()=>{if(!dock.hidden)draw();});
    document.addEventListener('selectionchange',remember);
    document.addEventListener('pointerdown',e=>{if(target&&e.target!==target.input&&!dock.contains(e.target)&&!e.target.closest('.help-popup'))hide();});
    document.addEventListener('focusin',e=>{if(target&&e.target!==target.input&&!dock.contains(e.target)&&!e.target.closest('.help-popup'))hide();});
    document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!dock.hidden){e.preventDefault();hide();}});
    document.addEventListener('active-message-dialog-open',hide);
    new ResizeObserver(measure).observe(dock);
    return {show,hide};
  };
})();
