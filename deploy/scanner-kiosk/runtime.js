/* Installed beside the local kiosk page, never in the conversation mockup. */
(() => {
  // Idle time lets the station agent update only when nobody is using the station.
  window.fabricLastActivity = Date.now();
  const touch = () => { window.fabricLastActivity = Date.now(); };
  for (const name of ['keydown', 'pointerdown', 'touchstart']) window.addEventListener(name, touch, true);
  // Animation frames stop when the screen stops updating, even while scripts and
  // network calls keep running. The watchdog restarts the browser when they stop.
  let lastFrame = performance.now();
  const frame = () => { lastFrame = performance.now(); requestAnimationFrame(frame); };
  requestAnimationFrame(frame);
  // The room picked on this screen is also saved on the Pi's disk by the watchdog, because a reboot or power
  // cut can lose the browser's storage. The first answer restores it; only then does the page report its room.
  const ROOMS = ['ppe-door', 'shared-door', 'footwear-door'];
  const STATION_KEY = 'fabric-tracker.station';
  let restored = false;
  // Screen orientation from Station settings: sent once, saved and applied by the watchdog.
  let rotation = null;
  window.fabricSetRotation = degrees => { rotation = degrees; send(); };
  function current() { try { const value = localStorage.getItem(STATION_KEY); return ROOMS.includes(value) ? value : null; } catch { return null; } }
  function restore(saved) {
    restored = true;
    if (!ROOMS.includes(saved) || saved === current()) return;
    try { localStorage.setItem(STATION_KEY, saved); } catch { return; }
    const url = new URL(window.location.href);
    url.searchParams.set('station', saved);
    window.location.replace(url.toString());   // reopen in the saved room
  }
  function send() {
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),1500);
    fetch('/station/heartbeat',{
      method:'POST',cache:'no-store',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        focused:document.hasFocus(),
        visible:document.visibilityState==='visible',
        capture_ready:window.location.hash==='#kiosk'&&window.fabricScannerCaptureReady===true,
        // A live socket alone does not prove that this page owns a usable reader.
        input_bridge:window.fabricInputBridgeReady===true,
        painting:performance.now()-lastFrame<5000,
        idle_seconds:Math.max(0,Math.floor((Date.now()-(window.fabricLastActivity||0))/1000)),
        station:restored?current():null,
        rotation
      }),signal:controller.signal
    }).then(response=>response.status===200?response.json():null)
      .then(value=>{
        if(!value) return;
        if(rotation!==null&&value.rotation===rotation) rotation=null;
        if(value.rotation!==window.fabricRotation){ window.fabricRotation=value.rotation; window.dispatchEvent(new Event('fabric-rotation')); }
        if(!restored) restore(value.station);
      })
      .catch(()=>{}).finally(()=>clearTimeout(timer));
  }
  setInterval(send,2000);
  window.addEventListener('focus',send);
  window.addEventListener('blur',send);
  document.addEventListener('visibilitychange',send);
  send();
})();
