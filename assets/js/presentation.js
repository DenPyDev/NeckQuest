(function(){
  var slides = Array.prototype.slice.call(document.querySelectorAll('.slide'));
  var n = slides.length;
  var dots = document.getElementById('dots');
  var counter = document.getElementById('counter');
  var progress = document.getElementById('progress');
  var i = 0;

  slides.forEach(function(_, k){
    var d = document.createElement('div');
    d.className = 'dot';
    d.addEventListener('click', function(){ go(k); });
    dots.appendChild(d);
  });
  var dotEls = Array.prototype.slice.call(dots.children);

  function pad(x){ return (x<10?'0':'')+x; }

  function go(k){
    i = Math.max(0, Math.min(n-1, k));
    slides.forEach(function(s, idx){ s.classList.toggle('active', idx===i); });
    dotEls.forEach(function(d, idx){ d.classList.toggle('on', idx===i); });
    counter.textContent = pad(i+1) + ' / ' + pad(n);
    progress.style.width = ((i)/(n-1)*100) + '%';
    if (location.hash !== '#'+(i+1)) history.replaceState(null,'','#'+(i+1));
  }
  function next(){ go(i+1); }
  function prev(){ go(i-1); }

  document.getElementById('next').addEventListener('click', next);
  document.getElementById('prev').addEventListener('click', prev);

  document.addEventListener('keydown', function(e){
    // don't hijack arrows while focused in a scrollable slide control
    if (e.key==='ArrowRight'||e.key===' '||e.key==='PageDown'||e.key==='l'||e.key==='j'){ next(); e.preventDefault(); }
    else if (e.key==='ArrowLeft'||e.key==='PageUp'||e.key==='h'||e.key==='k'){ prev(); e.preventDefault(); }
    else if (e.key==='Home'){ go(0); }
    else if (e.key==='End'){ go(n-1); }
  });

  // touch swipe
  var x0=null;
  document.addEventListener('touchstart', function(e){ x0=e.touches[0].clientX; }, {passive:true});
  document.addEventListener('touchend', function(e){
    if(x0===null) return;
    var dx=e.changedTouches[0].clientX-x0;
    if(Math.abs(dx)>50){ dx<0?next():prev(); }
    x0=null;
  }, {passive:true});

  var start = parseInt((location.hash||'').replace('#',''),10);
  go(isNaN(start)?0:start-1);
})();
